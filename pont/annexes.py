# Code written with the support of Osmocom's work (osmocom-bb, libosmocore, trx_toolkit).
# Indirect author: Vadim Yanitskiy (fixeria), fake_trx. Not affiliated with or endorsed by Osmocom.
"""annexes.py - the TCH of the OTHER Calypso instances (2, 3...), coded by the bridge.

The bench mobile (instance 1) has its Tch, its Uplink and its TchScheduler. An annex instance had
nothing of the kind: the air (pont/air.py) relays its SDCCH, and at the ASSIGNMENT COMMAND nobody
coded its uplink TCH. The BTS never saw the SABM on the FACCH: "Assignment Failure", every call
of an annex instance fell there (2026-12-14, Magnetite as instance 2, TCH/F TS2).

Here, for ANY number of instances:
  - Downlink hands over every clear SDCCH block that is not on the bench mobile's own subchannel
    (sdcch_bloc). The instance holding that subchannel is the one whose calypso_dcch_cfg says so
    (/dev/shm/calypsoN/calypso_dcch_cfg, written by the air at its IMMEDIATE ASSIGNMENT);
  - an ASSIGNMENT COMMAND there arms the TCH of THAT instance (and no longer the bench mobile's);
  - its firmware then puts its FACCH and SACCH blocks in /dev/shm/calypsoN/calypso_tch_facch_ul
    and calypso_tch_sacch_ul (c54x_exe montant.c), its speech in calypsoN/calypso_tch_ul when the
    ROM vocodes. The first FACCH block (the SABM) proves the firmware is on the TCH: from there
    the bridge codes the whole uplink of that timeslot, as TchScheduler does for the bench mobile;
  - /dev/shm/calypsoN/pont_tch_hote holds the timeslot while it lasts: the air reads it, keeps the
    instance's channel (no ROM burst comes any more) and drops the ROM's own TCH bursts.
  - THE VOICE (PONT_VOIX_ANNEXES=0: none). Downlink hands over the bursts of that timeslot
    (tch_dl): each FR frame of the BTS is decoded (libgsm) and played on the host; the host's
    microphone is coded into the uplink TCH - pont/voix_hote.py, as for a Magnetite bench mobile.
    One loudspeaker and one microphone: every open annex TCH is heard, and hears the microphone.
    An instance whose ROM vocodes (frames in calypsoN/calypso_tch_ul) keeps its own uplink speech.
The TCH is given back on a CHANNEL RELEASE read on the SDCCH or on the FACCH, or after SILENCE_S
without a block from the firmware - unless its DSP still says it is on that TCH and still ticks.
UNDER A5 the ASSIGNMENT COMMAND is ciphered and is not read here. A Magnetite tells its TCH itself:
its DSP reads the message deciphered and writes the timeslot in calypsoN/calypso_tch_firmware
(c54x_exe montant.c, seq(4) tn(1) tsc(1), tn = 0 when it leaves the TCH), which arms and gives back
its TCH here. The bursts coded for an instance are ciphered, and its downlink deciphered, with the
key its DSP publishes (calypsoN/calypso_kc_l1, as pont/cipher.py reads the bench mobile's).
TCH/F only: a TCH/H is left alone, and so is the ciphered TCH of an instance whose firmware does
not tell it (OsmocomBB: its ROM codes and ciphers its own bursts)."""
import collections
import ctypes
import glob
import logging
import os
import re
import struct
import threading
import time

from . import gsm
from .uplink import BPLEN, TX_BURSTS, TCH_UL_SLOT, TCH_UL_FR_OFS, TCH_UL_FMT_OFS, TCH_UL_FMT_HR, Sideband

log = logging.getLogger("pont")

SHM = os.environ.get("PONT_ANNEXES_SHM", "/dev/shm/calypso%d")
OUVERTURE_S = 15.0      # armed, and no FACCH from the firmware: it never came to the TCH
SILENCE_S = 12.0        # open, and no block from the firmware any more
HORLOGE_MORTE_S = 3.0   # the DSP of the instance does not tick any more
DCCH_RELEASED = 0xFF


class _Anneau:
    """calypsoN/calypso_tch_ul: the speech frames the ROM coded (TchUplinkRing, another path)."""

    def __init__(self, chemin):
        self.chemin, self.fd, self.last = chemin, None, 0

    def drain(self):
        try:
            if self.fd is None:
                self.fd = os.open(self.chemin, os.O_RDONLY)
            hdr = os.pread(self.fd, 8, 0)
        except OSError:
            return []
        if len(hdr) < 8:
            return []
        w, n = struct.unpack("<II", hdr)
        if not w or not n:
            return []
        if self.last == 0 or (w - self.last) > n:
            self.last = max(w - 2, 0)
        frames = []
        while self.last < w:
            self.last += 1
            sl = os.pread(self.fd, TCH_UL_SLOT, 8 + ((self.last - 1) % n) * TCH_UL_SLOT)
            if len(sl) >= TCH_UL_FR_OFS + gsm.FR_BYTES and sl[TCH_UL_FMT_OFS] != TCH_UL_FMT_HR:
                frames.append(sl[TCH_UL_FR_OFS:TCH_UL_FR_OFS + gsm.FR_BYTES])
        return frames


class _Bande(Sideband):
    """A side-band record of an annex instance. Sideband tells a new record by its seq alone; the
    files of /dev/shm/calypsoN outlive the instance, and a c54x_exe that restarts counts from 1
    again: the first FACCH of the first call after a restart had the seq of the stale record and
    was never seen ("aucune FACCH du firmware", 2026-12-14). Here: seq AND frame number."""

    def __init__(self, path, size):
        super().__init__(path, size)
        self.tete = b""

    def new_record(self):
        b = self.read()
        if len(b) < self.size or not struct.unpack_from("<I", b, 0)[0] or b[:12] == self.tete:
            return None
        self.tete = b[:12]
        return b

    def skip_pending(self):
        b = self.read()
        self.tete = b[:12] if len(b) >= 12 else b""


class Annexe:
    def __init__(self, n):
        self.n = n
        self.rep = SHM % n
        self.sb_facch = _Bande(os.path.join(self.rep, "calypso_tch_facch_ul"), 39)
        self.sb_sacch = _Bande(os.path.join(self.rep, "calypso_tch_sacch_ul"), 39)
        self.anneau = _Anneau(os.path.join(self.rep, "calypso_tch_ul"))
        self.tn = None
        self.tsc = 7
        self.ouvert = False
        self.buf = (gsm.ubit * (TX_BURSTS * BPLEN))()
        self.mask = 0
        self.q_facch = collections.deque(maxlen=8)
        self.q_voix = collections.deque(maxlen=4)
        self.sacch_l2 = None
        self.sacch_bloc = None
        self.attente = {}           # fn -> SACCH burst still to send
        self.dl_acc = []            # the last 8 downlink TCH bursts (fn, burst)
        self.dl_fn = None
        self.rom_vocode = False     # its ROM gives its own speech frames (calypso_tch_ul)
        self.dl_parole = self.dl_facch = self.dl_ko = 0
        self.arme_a = self.vu = 0.0
        self.bursts = self.facch = self.sacch = self.voix = 0
        self.cle_lue = (0.0, None)  # (time, (algo, kc) or None): calypsoN/calypso_kc_l1
        self.chiffres = 0

    def cle(self):
        """(algo, Kc) the DSP of this instance ciphers with (calypsoN/calypso_kc_l1: seq(4) algo(1)
        . kc(8) from byte 6), None in clear; read at most every 100 ms."""
        t, cle = self.cle_lue
        now = time.monotonic()
        if now - t >= 0.1:
            cle = None
            try:
                with open(os.path.join(self.rep, "calypso_kc_l1"), "rb") as f:
                    b = f.read(32)
                if len(b) >= 14 and 1 <= b[4] <= 3 and any(b[6:14]):
                    cle = (b[4], b[6:14])
            except OSError:
                pass
            self.cle_lue = (now, cle)
        return cle

    def drapeau(self, tn):
        """calypsoN/pont_tch_hote: the timeslot the bridge codes for this instance, empty when none."""
        try:
            with open(os.path.join(self.rep, "pont_tch_hote"), "w") as f:
                f.write("%d\n" % tn if tn else "")
        except OSError:
            pass


def _tch_firmware(rep):
    """(seq, tn, tsc) of rep/calypso_tch_firmware, None when absent: the TCH the TI firmware of that
    instance is on (tn = 0: it left it)."""
    try:
        with open(os.path.join(rep, "calypso_tch_firmware"), "rb") as f:
            b = f.read(8)
    except OSError:
        return None
    if len(b) < 6:
        return None
    return struct.unpack_from("<I", b, 0)[0], b[4] & 7, b[5] & 7


def _encore_sur_le_tch(rep, tn):
    """The firmware of rep says it is on the TCH of timeslot tn, and its DSP still ticks (calypso_horloge,
    written all the time). In a call the firmware can go more than SILENCE_S without a new FACCH or SACCH
    block: given back then, the TCH was gone when the user hung up, the DISCONNECT was never sent and
    the network kept the call (2026-12-30)."""
    r = _tch_firmware(rep)
    if r is None or r[1] != tn:
        return False
    try:
        return time.time() - os.stat(os.path.join(rep, "calypso_horloge")).st_mtime < HORLOGE_MORTE_S
    except OSError:
        return False


def _dcch(rep):
    """(kind, ss, tn) of the dedicated channel in rep/calypso_dcch_cfg, None when released or absent."""
    try:
        with open(os.path.join(rep, "calypso_dcch_cfg"), "rb") as f:
            b = f.read(8)
    except OSError:
        return None
    if len(b) < 8 or not struct.unpack_from("<I", b, 0)[0] or b[4] == DCCH_RELEASED:
        return None
    return b[4], b[5] & 7, b[6] & 7


class Annexes(threading.Thread):
    def __init__(self, cfg, clock, trx, stats):
        super().__init__(name="tch-annexes", daemon=True)
        self.cfg, self.clock, self.trx, self.stats = cfg, clock, trx, stats
        self.verrou = threading.Lock()
        self.annexes = {}           # n -> Annexe
        self.blocs = {}             # (tn, fn0) -> [(fn, burst)], SDCCH blocks of the annex instances
        self._reps = (0.0, [])
        self._tenus = (0.0, {})
        self.par_tn = {}            # tn -> Annexe, the armed TCHs (read by Downlink for every burst)
        self.fw_vus = None          # n -> last seq of its calypso_tch_firmware (None: not read yet)
        self.fw_lu = 0.0
        self.voix = None            # VoixHote, started at the first TCH (False: no voice)
        self.file_dl = collections.deque(maxlen=512)    # (annexe, fn, burst), downlink TCH bursts to decode

    def _descendant(self):
        """The thread "annexes-dl": the downlink TCH bursts queued by tient(), decoded aside."""
        while True:
            try:
                a, fn, burst = self.file_dl.popleft()
            except IndexError:
                time.sleep(0.004)
                continue
            try:
                self.tch_dl(a, fn, burst)
            except Exception as e:
                log.warning("instance %d : TCH descendant : %s", a.n, e)

    # -- the voice of the host -----------------------------------------------------------------
    class _File:
        """What VoixHote takes for Uplink.q_voice: each coded microphone frame goes to every open
        annex TCH whose ROM does not vocode."""
        maxlen = 4

        def __init__(self, annexes):
            self.annexes = annexes

        def __len__(self):
            return 0

        def append(self, fr):
            for a in list(self.annexes.par_tn.values()):
                if a.ouvert and not a.rom_vocode:
                    a.q_voix.append(fr)

    def is_open(self):                          # what VoixHote takes for Tch.is_open
        return any(a.ouvert for a in list(self.par_tn.values()))

    def _lancer_voix(self):
        if self.voix is not None:
            return
        self.voix = False
        if os.environ.get("PONT_VOIX_ANNEXES", "1") == "0":
            log.info("annexes : pas de voix (PONT_VOIX_ANNEXES=0)")
            return
        try:
            import shutil
            import subprocess
            from . import voix_hote, vsp_audio
            if not (shutil.which("pacat") and shutil.which("parec") and shutil.which("pactl")):
                raise RuntimeError("pacat/parec/pactl absents (apt install pulseaudio-utils)")
            ok = lambda: subprocess.run(["pactl", "info"], capture_output=True).returncode == 0
            if not os.environ.get("PULSE_SERVER") and not ok():
                # under sudo root has no sound server: the one of the desktop session (as interface does)
                for s in sorted(glob.glob("/run/user/*/pulse/native")):
                    os.environ["PULSE_SERVER"] = "unix:" + s
                    if ok():
                        break
                    del os.environ["PULSE_SERVER"]
            if not ok():
                raise RuntimeError("aucun serveur de son joignable (PulseAudio/PipeWire ; PULSE_SERVER=...)")
            puits = subprocess.run(["pactl", "list", "short", "sinks"], capture_output=True, text=True).stdout
            if "gsm_audio" not in puits and "VSP_SINK" not in os.environ:   # a plain host: default devices
                vsp_audio.SINK, vsp_audio.SOURCE = "@DEFAULT_SINK@", "@DEFAULT_SOURCE@"
                os.environ.setdefault("VSP_MICRO_REEL", "0")
            self.q_lock = threading.Lock()
            self.q_voice = self._File(self)
            v = voix_hote.VoixHote(self, self, self.stats)
            v.ul = vsp_audio.anneau("/dev/shm/pont_voix_annexes_ul")
            v.dl = vsp_audio.anneau("/dev/shm/pont_voix_annexes_dl")
            v.start()
            threading.Thread(target=self._descendant, name="annexes-dl", daemon=True).start()
            self.voix = v
            log.info("annexes : voix de l'hote pour les TCH des autres instances (%s, %s)", vsp_audio.SINK, vsp_audio.SOURCE)
        except Exception as e:
            log.warning("annexes : pas de voix : %s - les appels s'etablissent sans son", e)

    def tch_dl(self, a, fn, burst):
        """A downlink burst of the timeslot of annex a (called by Downlink): its speech is played,
        a CHANNEL RELEASE on the FACCH gives the TCH back."""
        tn = a.tn
        if tn is None or gsm.is_dummy(burst) or not gsm.is_tch_carrier(fn):
            return
        cle = a.cle()
        if cle is not None:
            burst = gsm.a5_xor(burst, gsm.a5_keystream(cle[0], cle[1], fn)[0])
        if a.dl_fn is not None and fn != gsm.next_tch_carrier(a.dl_fn):
            a.dl_acc = []
        a.dl_fn = fn
        a.dl_acc.append((fn, burst))
        if len(a.dl_acc) > 8:
            del a.dl_acc[0]
        if len(a.dl_acc) < 8 or gsm.tch_burst_index(fn) % 4 != 3:
            return
        rc, fr = gsm.tch_fr_decode([gsm.coded_from_burst(b) for _, b in a.dl_acc])
        if rc == gsm.FR_BYTES:
            a.dl_parole += 1
            if self.voix and a.ouvert:
                self.voix.publish(fr, fn)
        elif rc == gsm.MACBLOCK_LEN:
            a.dl_facch += 1
            if gsm.rr_message_type(fr[:gsm.MACBLOCK_LEN])[1] == gsm.RR_CHANNEL_RELEASE:
                self.liberer(a.n, "CHANNEL RELEASE sur la FACCH")
        else:
            a.dl_ko += 1

    # -- which instance holds a subchannel ---------------------------------------------------
    def _instances(self):
        t, reps = self._reps
        now = time.monotonic()
        if now - t > 1.0:
            motif = re.compile(re.escape(SHM).replace("%d", r"(\d+)") + "$")
            reps = []
            for rep in glob.glob(SHM.replace("%d", "[0-9]*")):
                m = motif.match(rep)
                if m and int(m.group(1)) >= 2:
                    reps.append((int(m.group(1)), rep))
            self._reps = (now, reps)
        return reps

    def instance_sur(self, tn, ss, sdcch8):
        """The annex instance whose dedicated channel is subchannel ss of timeslot tn, or None.
        Asked for every SDCCH burst: the files are read again at most every 50 ms."""
        t, tenus = self._tenus
        now = time.monotonic()
        if now - t > 0.05:
            tenus = {}
            for n, rep in self._instances():
                d = _dcch(rep)
                if d is not None:
                    tenus[(d[0] & 1, d[1], d[2])] = n
            self._tenus = (now, tenus)
        return tenus.get((1 if sdcch8 else 0, ss, tn))

    # -- the downlink SDCCH of the annex instances (called by Downlink._signalling) -----------
    def sdcch_bloc(self, tn, fn0, fn, burst, ss, sdcch8):
        """One burst of the SDCCH block (tn, fn0) of subchannel ss, which is not the bench mobile's.
        The fourth one decodes the block: an ASSIGNMENT COMMAND arms the TCH of its instance."""
        if len(self.blocs) > 64:
            self.blocs.clear()
        acc = self.blocs.setdefault((tn, fn0), [])
        acc.append((fn, burst))
        if len(acc) < 4:
            return
        del self.blocs[(tn, fn0)]
        n = self.instance_sur(tn, ss, sdcch8)
        if n is None:
            return
        try:
            l2 = gsm.xcch_decode([gsm.coded_from_burst(b) for _, b in acc])
        except Exception:
            return
        if l2 is None:
            return                                  # ciphered, or lost
        off, mt = gsm.rr_message_type(l2)
        if mt == gsm.RR_ASSIGNMENT_COMMAND and len(l2) > off + 4:
            b0, b1, b2 = l2[off + 2], l2[off + 3], l2[off + 4]
            ct = gsm.chan_nr_tch(b0)
            if (b1 >> 4) & 1:
                log.warning("instance %d : ASSIGNMENT COMMAND avec saut de frequence (fn=%u) : TCH non code", n, fn0)
            elif ct and ct[0]:
                log.warning("instance %d : ASSIGNMENT COMMAND TCH/H (fn=%u) : seul le TCH/F d'une instance annexe est code par le pont", n, fn0)
            else:
                self.armer(n, b0 & 0x07, (b1 >> 5) & 0x07, ((b1 & 0x03) << 8) | b2)
        elif mt == gsm.RR_CHANNEL_RELEASE:
            self.liberer(n, "CHANNEL RELEASE sur le SDCCH")

    def armer(self, n, tn, tsc, arfcn):
        with self.verrou:
            a = self.annexes.get(n)
            if a is None:
                a = self.annexes[n] = Annexe(n)
            a.tn, a.tsc, a.ouvert = tn, tsc, False
            ctypes.memset(a.buf, 0, TX_BURSTS * BPLEN)
            a.mask = 0
            a.q_facch.clear(); a.q_voix.clear(); a.attente.clear()
            a.sacch_l2 = a.sacch_bloc = None
            a.arme_a = a.vu = time.monotonic()
            a.bursts = a.facch = a.sacch = a.voix = 0
            a.chiffres = 0
            a.cle_lue = (0.0, None)
            a.sb_facch.skip_pending(); a.sb_sacch.skip_pending(); a.anneau.last = 0
            a.dl_acc, a.dl_fn, a.rom_vocode = [], None, False
            a.dl_parole = a.dl_facch = a.dl_ko = 0
            a.drapeau(0 if os.environ.get("PONT_ANNEXES_DRAPEAU_TOT", "1") == "0" else tn)
            self.par_tn = {x.tn: x for x in self.annexes.values() if x.tn is not None}
        log.info("instance %d : ASSIGNMENT COMMAND : TCH/F TN=%d TSC=%d ARFCN=%d ; le pont code son montant "
                 "des la premiere FACCH de son firmware", n, tn, tsc, arfcn)

    def liberer(self, n, raison):
        with self.verrou:
            a = self.annexes.get(n)
            if a is None or a.tn is None:
                return
            tn, a.tn, a.ouvert = a.tn, None, False
            a.drapeau(0)
            self.par_tn = {x.tn: x for x in self.annexes.values() if x.tn is not None}
        log.info("instance %d : TCH TN=%d rendu (%s) : montant %d bursts codes (FACCH %d, SACCH %d, parole %d) ; "
                 "descendant parole %d, FACCH %d, illisibles %d%s",
                 n, tn, raison, a.bursts, a.facch, a.sacch, a.voix, a.dl_parole, a.dl_facch, a.dl_ko,
                 " ; chiffre A5 (%d bursts)" % a.chiffres if a.chiffres else "")

    # -- the TCH a TI firmware tells itself (ciphered ASSIGNMENT COMMAND) -----------------------
    def _firmwares(self, now):
        """calypsoN/calypso_tch_firmware of every instance, at most every 20 ms: a new record arms
        the TCH of that instance when the SDCCH did not (ciphered), or gives it back. The records
        found at the first reading are old ones: they only set the mark."""
        if now - self.fw_lu < 0.02:
            return
        self.fw_lu = now
        premier = self.fw_vus is None
        if premier:
            self.fw_vus = {}
        for n, rep in self._instances():
            r = _tch_firmware(rep)
            if r is None or self.fw_vus.get(n) == r[0]:
                continue
            self.fw_vus[n] = r[0]
            if premier:
                continue
            seq, tn, tsc = r
            a = self.annexes.get(n)
            arme = a is not None and a.tn is not None
            if tn and not arme:
                log.info("instance %d : son firmware annonce son TCH (TN=%d TSC=%d) : ASSIGNMENT COMMAND non lue ici (chiffree)", n, tn, tsc)
                self.armer(n, tn, tsc, 0)
            elif not tn and arme:
                self.liberer(n, "son firmware a quitte le TCH")

    # -- the uplink, frame by frame ------------------------------------------------------------
    def _scruter(self, a, now):
        b = a.sb_facch.new_record()
        if b is not None:
            l2 = bytes(b[16:39])
            a.vu = now
            if l2[0] in (0x01, 0x03):               # a LAPDm address, SAPI 0 (as Uplink._queue_facch)
                if not a.ouvert:
                    a.ouvert = True
                    # only now for the air: until its firmware is on the TCH the instance still
                    # answers on its SDCCH, with the bursts of its ROM
                    a.drapeau(a.tn)
                    log.info("instance %d : TCH TN=%d ouvert (FACCH montante %s)", a.n, a.tn, l2[:8].hex(" "))
                a.q_facch.append(l2[:gsm.MACBLOCK_LEN])
                a.facch += 1
        b = a.sb_sacch.new_record()
        if b is not None:
            a.sacch_l2 = bytes(b[16:39])
            a.vu = now
        for fr in a.anneau.drain():
            if not a.rom_vocode:
                a.rom_vocode = True
                a.q_voix.clear()
                log.info("instance %d : sa ROM vocode (calypso_tch_ul) : sa parole montante, pas le micro de l'hote", a.n)
            a.q_voix.append(fr)
            a.vu = now

    def _trame(self, a, fn_air):
        tn = a.tn
        b = a.attente.pop(fn_air, None)
        if b is not None:
            self._emettre(a, tn, fn_air, b)
        if fn_air % 104 == gsm.sacch_t_block_base(tn) and a.sacch_l2 is not None:
            bloc = fn_air - (fn_air % 104)
            if a.sacch_bloc != bloc:
                a.sacch_bloc = bloc
                a.sacch += 1
                bursts = gsm.xcch_encode(a.sacch_l2)
                self._emettre(a, tn, fn_air, bursts[0])
                for j in (1, 2, 3):
                    a.attente[(fn_air + 26 * j) % gsm.HYPERFRAME] = bursts[j]
        if not gsm.is_tch_carrier(fn_air):
            return
        bid = gsm.tch_burst_index(fn_air) % 4
        if bid == 0:
            ctypes.memmove(a.buf, ctypes.byref(a.buf, 4 * BPLEN), 20 * BPLEN)
            ctypes.memset(ctypes.byref(a.buf, 20 * BPLEN), 0, 4 * BPLEN)
            a.mask = (a.mask << 4) & 0xFFFFFFFF
            facch = a.q_facch.popleft() if a.q_facch else None
            voix = a.q_voix.popleft() if a.q_voix else None
            if voix is not None and facch is None:
                a.voix += 1
            gsm.tch_fr_encode_into(a.buf, facch if facch is not None else voix)
        elif not (a.mask & 0x01):
            return
        a.mask |= 1 << bid
        self._emettre(a, tn, fn_air, gsm.burst_from_coded(bytes(a.buf)[bid * BPLEN:(bid + 1) * BPLEN]))

    def _emettre(self, a, tn, fn_air, burst):
        cle = a.cle()
        if cle is not None:                         # the BTS expects this instance's A5, not the bench mobile's
            burst = gsm.a5_xor(burst, gsm.a5_keystream(cle[0], cle[1], fn_air)[1])
            a.chiffres += 1
        self.trx.send_ul(tn, fn_air, burst, False, a.n)
        a.bursts += 1

    def run(self):
        fn_air = None
        while True:
            try:
                self._firmwares(time.monotonic())
            except Exception as e:
                log.warning("annexes : annonce des firmwares : %s", e)
            with self.verrou:
                actives = [a for a in self.annexes.values() if a.tn is not None]
            if not actives:
                fn_air = None
                time.sleep(0.02)
                continue
            if fn_air is None:
                fn_air = (self.clock.fn() + self.cfg.ul_fn_advance + 1) % gsm.HYPERFRAME
            else:
                fn_air = (fn_air + 1) % gsm.HYPERFRAME
            self.clock.sleep_until_fn((fn_air - self.cfg.ul_fn_advance) % gsm.HYPERFRAME)
            now = time.monotonic()
            for a in actives:
                try:
                    if a.tn is None:
                        continue
                    self._scruter(a, now)
                    if not a.ouvert:
                        if now - a.arme_a > OUVERTURE_S:
                            self.liberer(a.n, "aucune FACCH du firmware en %d s" % OUVERTURE_S)
                        continue
                    if now - a.vu > SILENCE_S and _encore_sur_le_tch(a.rep, a.tn):
                        a.vu = now
                    if now - a.vu > SILENCE_S:
                        self.liberer(a.n, "plus de bloc du firmware depuis %d s" % SILENCE_S)
                        continue
                    self._trame(a, fn_air)
                except Exception as e:                  # one instance never stops the others
                    log.warning("instance %d : TCH : %s", a.n, e)
                    self.liberer(a.n, "erreur")


_actives = None


def demarrer(cfg, clock, trx, stats):
    """The annex TCHs of this bridge (PONT_TCH_ANNEXES=0: none, as before)."""
    global _actives
    if os.environ.get("PONT_TCH_ANNEXES", "1") == "0":
        log.info("annexes : TCH des autres instances non code (PONT_TCH_ANNEXES=0)")
        return None
    _actives = Annexes(cfg, clock, trx, stats)
    # a flag left by a bridge that was stopped during a call: the air would drop every burst of that
    # instance, which then never registers again (seen 2026-12-14)
    for _n, rep in _actives._instances():
        try:
            open(os.path.join(rep, "pont_tch_hote"), "w").close()
        except OSError:
            pass
    _actives.start()
    # the voice, now and aside: looking for the sound server takes a second, and done at the
    # ASSIGNMENT COMMAND, in the downlink thread, it made the assignment fail (2026-12-14)
    threading.Thread(target=_actives._lancer_voix, name="annexes-voix", daemon=True).start()
    log.info("annexes : le TCH/F des autres instances (%s) est code par le pont a leur ASSIGNMENT COMMAND", SHM % 0 + "..N")
    return _actives


def actives():
    return _actives


def tient(tn, fn, burst):
    """True when timeslot tn is the TCH of an annex instance: the burst is its downlink."""
    ann = _actives
    if ann is None or not ann.voix:              # without the voice nothing is decoded here
        return False
    a = ann.par_tn.get(tn)
    if a is None:
        return False
    # NOTHING IS DECODED HERE. Decoded in this thread (the bridge's downlink), the firmware of the
    # instance fell 20 frames after its switch to the TCH, every time (2026-12-14). The burst is
    # queued, the thread "annexes-dl" decodes it.
    ann.file_dl.append((a, fn, bytes(burst)))
    return True
