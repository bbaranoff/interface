# pont/pdch.py - THE EMPTY UPLINK FRAMES OF THE PDCH (GPRS).
#
# On a PDCH the PCU counts the uplink block by block: every block it granted (USF, poll) must come
# back, received or EMPTY. A real transceiver says so for each frame where nobody transmits (the
# NOPE.ind of osmo-trx); with this bridge the BTS got nothing at all: osmo-pcu saw its uplink frame
# number stand still, then jump (« Detected FN jump! ... delta 3133 ») at the first burst of a phone,
# expired hundreds of grants at once and dropped the TBF (« N3101 exceeded MAX »): attached at best,
# never a packet through.
#
# So every frame of a PDCH that no phone used gets one burst that says nothing: 148 undecided soft bits at
# the floor level (no coding scheme takes it, tests_pdch.py). It is FOR THE BTS ALONE (Trx.send_vide):
# nobody transmitted, so neither the air, the radio nor the spectrum gets it (constant bits there are a
# pure GMSK tone at +67.7 kHz, a quarter of the symbol rate).
#
# The PCU has ONE uplink clock for all the PDCH of the BTS. A phone on TS7 54 frames late and the empty
# frames of TS6 80 frames late make it jump forth and back at every block, and expire its polls. So the
# lanes go together: the real bursts wait here, and frame by frame, MARGE frames behind the downlink,
# each PDCH gives its real burst or an empty one. A phone later than that raises the wait (up to
# MARGE_MAX) and loses that burst only.
#   PONT_PDCH_VIDE=0          none of this: the bursts pass as they come
#   PONT_PDCH_VIDE_MARGE=70   the wait, in frames (a phone of the bench: 50 to 62)
import os
import threading

HYPERFRAME = 2715648
ACTIF = os.environ.get("PONT_PDCH_VIDE", "1") != "0"
MARGE = int(os.environ.get("PONT_PDCH_VIDE_MARGE", "70"))
MARGE_MAX = 160
VIDE = bytes([127]) * 148       # TRXD soft bits: 0 and 255 are sure, 127 is « I do not know »
SAUT = 260                      # further than that: the clock restarts (BTS restarted, long gap)


def ecart(a, b):
    """a - b in frames, across the wrap of the hyperframe."""
    d = (a - b) % HYPERFRAME
    return d - HYPERFRAME if d > HYPERFRAME // 2 else d


class Remplisseur:
    """emettre(tn, fn, soft) sends one empty burst to the BTS; est_pdch(tn): is the lane a PDCH?"""

    def __init__(self, emettre, est_pdch, marge=MARGE):
        self.emettre, self.est_pdch, self.marge = emettre, est_pdch, marge
        self.rendu = None       # last frame given to the BTS, all lanes
        self.attente = {}       # (fn, tn) -> envoyer() of a real burst
        self.verrou = threading.RLock()
        self.vides = self.retard = 0

    def descendant(self, tn, fn):
        """A downlink burst of the BTS on lane tn, frame fn: the clock."""
        if not self.est_pdch(tn):
            return
        with self.verrou:
            but = (fn - self.marge) % HYPERFRAME
            avance = SAUT + 1 if self.rendu is None else ecart(but, self.rendu)
            if avance > SAUT or avance < -SAUT:
                self.rendu = but
                self.attente.clear()
            elif avance > 0:
                voies = [v for v in range(8) if self.est_pdch(v)]
                for _ in range(avance):
                    f = self.rendu = (self.rendu + 1) % HYPERFRAME
                    for v in voies:
                        reel = self.attente.pop((f, v), None)
                        if reel is not None:
                            reel()
                        elif f % 13 != 12:      # PTCCH and idle frames: no block there
                            self.emettre(v, f, VIDE)
                            self.vides += 1

    def reel(self, tn, fn, envoyer):
        """A real burst: envoyer() is called at its turn (at once on a lane that is no PDCH)."""
        if not self.est_pdch(tn):
            envoyer()
            return
        with self.verrou:
            if self.rendu is None:
                envoyer()
                return
            e = ecart(fn, self.rendu)
            if 0 < e <= SAUT:
                self.attente[(fn, tn & 7)] = envoyer
            else:
                self.retard += 1        # its frame already left as empty
                if -MARGE_MAX < e <= 0:
                    self.marge = min(MARGE_MAX, max(self.marge, self.marge - e + 6))
