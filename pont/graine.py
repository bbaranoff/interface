# Code written with the support of Osmocom's work (osmocom-bb, libosmocore, trx_toolkit).
# Indirect author: Vadim Yanitskiy (fixeria), fake_trx. Not affiliated with or endorsed by Osmocom.
# pont/graine.py - THE SEED: the one socket through which the bridge gives the air away.
#
# The bridge holds the BTS (TRXC, clock, TRXD) and the bench mobile. Every other Calypso
# instance is the business of the multiplexer, pont/air.py --graine: it subscribes here, gets
# every burst the BTS emits (and the echo of every uplink burst), and hands back the uplink
# bursts of its instances. The bridge keeps no state about those instances.
#
# THEY ANSWER EACH OTHER. The air calls (AIR1?, once a second), the seed answers (PNT1!). Either
# side may restart: the air keeps calling while the seed is silent, the seed forgets a subscriber
# silent for ABONNE_S seconds. One datagram per message, udp 127.0.0.1:PONT_GRAINE_PORT (6791):
#
#   air -> pont  AIR1? [mask(1)]                            call / keep-alive ; mask: the lanes
#                                                           (timeslots, bit tn) wanted, all without it
#   pont -> air  PNT1! boot(4) arfcn(2) bsic(1) fn(4)       answer (big-endian)
#   pont -> air  PNT1B <BSP packet>                         tn fn(4) att flag 0 + 148 bits 0/1:
#                                                           downlink, or uplink echo (flag 0xA5)
#   pont -> air  PNT1I fn(4) <L2 block>                     IMMEDIATE ASSIGNMENT read on the CCCH
#   air -> pont  AIR1N inst(1) tn(1) fn(4) <148 bits 0/1>   uplink burst of instance inst -> BTS
#   air -> pont  AIR1M tn(1) fn(4) <148 bits 0/1>           the same from an air that does not name
#                                                           the instance (before the demultiplexer)
#
# [2026-12-06] SEVERAL SUBSCRIBERS: THE MATRIX. The seed no longer serves one air but every
# program that calls it, each with its own lane mask: the multiplexer of the Calypsos (air.py),
# the radio of the interface (radio.py: the same bursts as I/Q, for SDR tools), a tap. Who gets
# which timeslot is a matrix subscribers x timeslots, rebuilt at every call and logged when it
# changes; every burst goes to the subscribers whose mask holds its lane. Any of them may hand
# uplink bursts back. A subscriber silent for ABONNE_S seconds leaves the matrix.
#
# THE UPLINK ENTERS THROUGH THE DEMULTIPLEXER of the bridge (pont/demux.py, in Trx.send_ul): one
# lane per timeslot, one burst per frame and per lane, the instance as the source.
#
# doc/TODO-air-pont.md follows the rewrite.
import logging
import os
import socket
import struct
import threading
import time

log = logging.getLogger("pont")

PORT = int(os.environ.get("PONT_GRAINE_PORT", "6791") or 0)
ABONNE_S = 3.0
HYPERFRAME = 2715648

AIR = b"AIR1"
PONT = b"PNT1"
APPEL = AIR + b"?"
MONTANT = AIR + b"M"
MONTANT_N = AIR + b"N"
REPONSE = PONT + b"!"
BURST = PONT + b"B"
IMM_ASS = PONT + b"I"
REPONSE_FMT = ">IHBI"

_active = None      # the seed of this process (downlink.py reaches it through imm_ass())


def imm_ass(l2, fn):
    """Called by Downlink for every IMMEDIATE ASSIGNMENT; nothing without a seed."""
    if _active is not None:
        _active.imm_ass(l2, fn)


class Graine(threading.Thread):
    def __init__(self, cfg, clock, trx, port=None):
        super().__init__(name="graine", daemon=True)
        global _active
        self.cfg, self.clock, self.trx = cfg, clock, trx
        self.port = PORT if port is None else port
        self.sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sk.bind(("127.0.0.1", self.port))
        self.boot = int(time.time()) & 0xFFFFFFFF      # tells the air this is another bridge
        self.abonnes = {}                              # THE MATRIX: address -> [last call, lane mask]
        self.voies = [()] * 8                          # per timeslot, the addresses that take it
        self.decal = int(os.environ.get("PONT_UL_RAW_DECAL", "0") or 0)
        self.dl = self.ul = self.imm = 0
        _active = self
        trx.graine = self

    def ecoute(self):
        """True while somebody is subscribed (asked on every burst: no lock, one read)."""
        return bool(self.abonnes)

    def _matrice(self):
        """Rebuilds the lanes from the subscribers, drops the silent ones; True if it changed."""
        t = time.monotonic()
        partis = [a for a, (vu, _) in self.abonnes.items() if t - vu >= ABONNE_S]
        for a in partis:
            del self.abonnes[a]
            log.info("graine : %s:%d ne repond plus (%d bursts donnes, %d montants recus)", a[0], a[1], self.dl, self.ul)
        voies = [tuple(a for a, (_, m) in self.abonnes.items() if (m >> tn) & 1) for tn in range(8)]
        change = voies != self.voies
        self.voies = voies
        return change

    def matrice(self):
        """The matrix as text: one line per subscriber, one column per timeslot."""
        return ["%s:%-5d %s" % (a[0], a[1], " ".join("TS%d" % tn if (m >> tn) & 1 else " . " for tn in range(8)))
                for a, (_, m) in self.abonnes.items()]

    def _vers(self, adresses, paquet):
        n = 0
        for a in adresses:
            try:
                self.sk.sendto(paquet, a)
                n += 1
            except OSError:
                pass
        return n

    def burst(self, paquet):
        """A BSP packet (Trx.run_data, Trx.send_ul): to every subscriber of its lane."""
        if self._vers(self.voies[paquet[0] & 7], BURST + paquet):
            self.dl += 1

    def imm_ass(self, l2, fn):
        if self._vers(tuple(self.abonnes), IMM_ASS + struct.pack(">I", fn % HYPERFRAME) + bytes(l2)):
            self.imm += 1

    def _fn(self):
        try:
            return int(self.clock.fn()) % HYPERFRAME
        except Exception:
            return 0

    def run(self):
        log.info("graine : udp 127.0.0.1:%d, en attente d'abonnes (pont/air.py --graine %d, pont/radio.py)", self.port, self.port)
        self.sk.settimeout(1.0)
        while True:
            try:
                data, addr = self.sk.recvfrom(2048)
            except socket.timeout:
                if self.abonnes and self._matrice():
                    for l in self.matrice() or ["(plus personne)"]:
                        log.info("graine : matrice  %s", l)
                continue
            except OSError:
                time.sleep(0.1)
                continue
            if data[:5] == MONTANT_N and len(data) >= 5 + 6 + 148:
                tn = data[6] & 7
                fn = struct.unpack_from(">I", data, 7)[0]
                self.trx.send_ul(tn, (fn + self.decal) % HYPERFRAME, list(data[11:159]), False, data[5])
                self.ul += 1
            elif data[:5] == MONTANT and len(data) >= 5 + 5 + 148:
                tn = data[5] & 7
                fn = struct.unpack_from(">I", data, 6)[0]
                self.trx.send_ul(tn, (fn + self.decal) % HYPERFRAME, list(data[10:158]), False, 0)
                self.ul += 1
            elif data[:5] == APPEL:
                masque = data[5] if len(data) > 5 else 0xFF
                nouveau = addr not in self.abonnes or self.abonnes[addr][1] != masque
                self.abonnes[addr] = [time.monotonic(), masque]
                if self._matrice() or nouveau:
                    log.info("graine : abonne %s:%d, voies %s", addr[0], addr[1],
                             " ".join("TS%d" % tn for tn in range(8) if (masque >> tn) & 1) or "aucune")
                    for l in self.matrice():
                        log.info("graine : matrice  %s", l)
                try:
                    self.sk.sendto(REPONSE + struct.pack(REPONSE_FMT, self.boot, self.cfg.arfcn & 0xFFFF,
                                                         self.cfg.bsic & 0xFF, self._fn()), addr)
                except OSError:
                    pass


def demarrer(cfg, clock, trx):
    """The seed of this bridge, started; None (and a line in the log) when PONT_GRAINE_PORT=0 or
    when the port is taken: the bridge then runs without the other instances."""
    if not PORT:
        log.info("graine : coupee (PONT_GRAINE_PORT=0), les autres instances n'ont pas d'air")
        return None
    try:
        g = Graine(cfg, clock, trx)
    except OSError as e:
        log.warning("graine : udp 127.0.0.1:%d indisponible (%s) : les autres instances n'ont pas d'air", PORT, e)
        return None
    g.start()
    return g


def lancer_air(instances=None):
    """The air multiplexer as a child of the bridge (PONT_AIR=0: launched by hand). It dies with the
    bridge (PR_SET_PDEATHSIG) and is relaunched if it falls: its lines ("air : ...") go to the
    bridge's log."""
    import subprocess
    import sys
    if os.environ.get("PONT_AIR", "1") == "0" or not PORT:
        log.info("air : non lance par le pont (PONT_AIR=0) : norf air --graine %d", PORT)
        return None
    # through norf (pont/norf.py, /usr/local/bin/norf): the launcher of the air and the bridge
    norf = os.path.join(os.path.dirname(os.path.abspath(__file__)), "norf.py")
    cmd = [sys.executable, norf, "air", "--graine", str(PORT)]
    if instances:
        cmd += ["--instances", " ".join(str(n) for n in instances)]

    def avec_le_pont():
        try:
            import ctypes
            import signal
            ctypes.CDLL(None).prctl(1, signal.SIGTERM)      # PR_SET_PDEATHSIG
        except Exception:
            pass

    def garder():
        while True:
            t0 = time.monotonic()
            try:
                code = subprocess.Popen(cmd, preexec_fn=avec_le_pont).wait()
            except OSError as e:
                log.warning("air : lancement impossible (%s)", e)
                return
            log.warning("air : arrete (code %s), relance dans %d s", code, 1 if time.monotonic() - t0 > 10 else 5)
            time.sleep(1 if time.monotonic() - t0 > 10 else 5)

    t = threading.Thread(target=garder, name="air", daemon=True)
    t.start()
    return t
