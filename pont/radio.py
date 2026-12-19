#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Code written with the support of Osmocom's work (osmocom-bb, libosmocore, trx_toolkit).
# Indirect author: Vadim Yanitskiy (fixeria), fake_trx. Not affiliated with or endorsed by Osmocom.
"""radio.py - the radio of the interface: the air of the bench as I/Q, for SDR tools (2026-12-06).

On real air one plugs a receiver and runs grgsm_capture, grgsm_livemon, a spectrum. Here the air
is bursts: this program subscribes to the seed of the bridge (pont/graine.py, like air.py - the
seed serves every subscriber through its matrix), keeps THE MATRIX OF THE AIR

    carrier (Hz)  x  frame number  x  timeslot  ->  the 148 bits of the burst

for the downlink carrier of the cell and for its uplink carrier (the echo the seed gives of every
uplink burst), and serves it as a radio would: an rtl_tcp server (the protocol of rtl_tcp, which
gr-osmosdr reads). A client tunes a frequency and a sample rate; it receives the carriers that
fall in its band, each at its place, GMSK modulated, eight timeslots per frame, frame after frame.

    grgsm_capture -a rtl_tcp=127.0.0.1:1234 -f 935.2M -s 1000000 -c air.cfile
    grgsm_livemon --args=rtl_tcp=127.0.0.1:1234 -f 935.2M
    grgsm_decode -c air.cfile -s 1000000 -a 1 -m BCCH -t 0 -v

The pace is the bench's: one frame leaves when the seed has moved on. A bench slower than real
time gives a slower stream, never a hole. Nothing is modulated while nobody listens.

    radio.py [--graine 6791] [--port 1234] [--bind 127.0.0.1] [--verbose]

Several seeds (several cells): --graine 6791,6792. Each brings its carriers into the same matrix.
"""
import argparse
import os
import logging
import select
import socket
import struct
import threading
import time
from collections import deque

import numpy as np

log = logging.getLogger("radio")

HYPERFRAME = 2715648
SYMBOLE_HZ = 1625000.0 / 6.0             # 270833.33 symbols per second
OSR = 4                                  # the modulator works at 4 samples per symbol
TRAME_SYM = 1250.0                       # 8 timeslots of 156.25 symbols
SLOT_SYM = 156.25
# frames kept back before a frame leaves: the uplink comes late. Measured on the bench (2026-12-10),
# behind the newest downlink frame: DSP bridge within 3, gr-gsm bridge (pont.py) 15 to 17. With 3,
# every uplink burst of the gr-gsm mode came after its frame had left: an empty uplink carrier.
# 20 frames = 92 ms of delay, nothing for grgsm_capture. RADIO_RETARD to change it.
RETARD = int(os.environ.get("RADIO_RETARD", "40"))
# a carrier late on the newest frame (the uplink of an instance) is given MARGE_TARD frames later still:
# its bursts come in clumps of a few tens of frames (RADIO_MARGE_TARD).
MARGE_TARD = int(os.environ.get("RADIO_MARGE_TARD", "8"))
TARD_S = 3.0                             # the delay of a carrier: the worst of its last 3 s


def frequences(arfcn):
    """(uplink Hz, downlink Hz) of an ARFCN: P/E/R-GSM 900, DCS 1800, GSM 850, GSM 450."""
    if 0 <= arfcn <= 124:
        ul = 890.0e6 + 0.2e6 * arfcn
        return ul, ul + 45e6
    if 955 <= arfcn <= 1023:
        ul = 890.0e6 + 0.2e6 * (arfcn - 1024)
        return ul, ul + 45e6
    if 512 <= arfcn <= 885:
        ul = 1710.2e6 + 0.2e6 * (arfcn - 512)
        return ul, ul + 95e6
    if 128 <= arfcn <= 251:
        ul = 824.2e6 + 0.2e6 * (arfcn - 128)
        return ul, ul + 45e6
    if 259 <= arfcn <= 293:
        ul = 450.6e6 + 0.2e6 * (arfcn - 259)
        return ul, ul + 10e6
    raise ValueError("ARFCN %d dans aucune bande" % arfcn)


class Matrice:
    """THE MATRIX OF THE AIR: carrier -> frame -> timeslot -> bits. Dynamic: a carrier appears with
    its first burst, a frame is dropped once given to the radio (or too old)."""

    def __init__(self):
        self.verrou = threading.Lock()
        self.porteuses = {}              # Hz -> {fn: {tn: bits}}
        self.fn = None                   # the most recent frame number seen
        self.bursts = 0
        self.vues = {}                   # Hz -> [bursts per timeslot] (for the summary)
        self.rendus = {}                 # Hz -> bursts given to the radio since the last summary
        self.tard = {}                   # Hz -> deque[(time, frames behind the newest frame)] of its recent bursts
        # [2026-12-19] the max of that window, a monotonic deque: the window was rebuilt as a list at
        # EACH burst (~1700/s, ~5000 entries) and its max taken at each frame - half a core of Python
        self.tard_max = {}               # Hz -> deque[(time, delay)], delays decreasing

    def poser(self, hz, fn, tn, bits):
        with self.verrou:
            self.porteuses.setdefault(hz, {}).setdefault(fn, {})[tn] = bits
            self.vues.setdefault(hz, [0] * 8)[tn] += 1
            self.bursts += 1
            if self.fn is None or 0 < (fn - self.fn) % HYPERFRAME < HYPERFRAME // 2:
                self.fn = fn
            d = (self.fn - fn) % HYPERFRAME
            if d < HYPERFRAME // 2:
                t = time.monotonic()
                q = self.tard.get(hz)
                if q is None:
                    q = self.tard[hz] = deque()
                    self.tard_max[hz] = deque()
                m = self.tard_max[hz]
                while q and t - q[0][0] >= TARD_S:
                    q.popleft()
                while m and t - m[0][0] >= TARD_S:
                    m.popleft()
                q.append((t, d))
                while m and m[-1][1] <= d:
                    m.pop()
                m.append((t, d))

    def prendre(self, fn):
        """{carrier: {tn: bits}} of frame fn, removed from the matrix; older frames are dropped."""
        with self.verrou:
            trame = {}
            for hz, trames in self.porteuses.items():
                # [2026-12-17] EACH CARRIER ITS OWN CLOCK: the uplink of an instance of the air comes
                # ~100 frames behind the downlink (its DSP runs behind the bench); taken at the frame of
                # the downlink, every one of its bursts was already gone: an empty uplink carrier in the
                # FFT during a call. A carrier late by more than 3 frames is given at its own pace.
                f = fn
                l = self.tard_max.get(hz)
                if l:
                    d = l[0][1]                       # the latest of its bursts of the last TARD_S seconds
                    if d > 3:
                        f = (fn - d - MARGE_TARD) % HYPERFRAME
                slots = trames.pop(f, None)
                if slots:
                    trame[hz] = slots
                    self.rendus[hz] = self.rendus.get(hz, 0) + len(slots)
                if len(trames) > 256:
                    for vieux in [g for g in trames if (f - g) % HYPERFRAME < HYPERFRAME // 2]:
                        del trames[vieux]
            return trame

    def resume(self):
        with self.verrou:
            t = time.monotonic()
            def tard(hz):
                x = [d for (u, d) in self.tard.get(hz, ()) if t - u < TARD_S]
                return "  retard %d..%d rendus %d" % (min(x), max(x), self.rendus.get(hz, 0)) if x else "  rendus %d" % self.rendus.get(hz, 0)
            l = ["%.1f MHz %s%s" % (hz / 1e6, " ".join("TS%d:%d" % (tn, n) for tn, n in enumerate(v) if n), tard(hz))
                 for hz, v in sorted(self.vues.items())]
            self.vues = {hz: [0] * 8 for hz in self.vues}
            self.rendus = {}
            return l


def _taps():
    n = 4 * OSR
    t = np.arange(-n, n + 1) / float(OSR)
    g = np.exp(-2.0 * (np.pi ** 2) * (0.3 ** 2) * t ** 2 / np.log(2.0))
    return g / g.sum()


TAPS = _taps()


def phase_gmsk(bits):
    """Phase of the burst at OSR samples per symbol (the modulator of pont/record.py)."""
    nrz = 2.0 * np.frombuffer(bytes(bits), dtype=np.uint8).astype(np.float64) - 1.0
    prev = np.concatenate(([nrz[0]], nrz[:-1]))
    up = np.zeros(len(nrz) * OSR)
    up[::OSR] = nrz * prev
    return np.cumsum(np.convolve(up, TAPS, mode="same")) * (np.pi / 2.0)


class Client(threading.Thread):
    """One rtl_tcp client: its tuning, its rate, its place in time."""

    def __init__(self, sk, addr, radio):
        super().__init__(name="client", daemon=True)
        self.sk, self.addr, self.radio = sk, addr, radio
        self.hz = 935.2e6
        self.debit = 1000000.0
        self.avance = 0.0                # offset of the first sample of the next frame (samples)
        self.n = 0                       # samples sent (the time base of the mixers)
        self.vivant = True
        self.envoyes = 0
        self.verrou = threading.Lock()

    def run(self):
        try:
            self.sk.sendall(b"RTL0" + struct.pack(">II", 5, 29))      # R820T, 29 gains
            buf = b""
            while self.vivant:
                d = self.sk.recv(4096)
                if not d:
                    break
                buf += d
                while len(buf) >= 5:
                    cmd, val = struct.unpack(">BI", buf[:5])
                    buf = buf[5:]
                    if cmd == 0x01:
                        self.hz = float(val)
                        log.info("%s:%d accorde sur %.4f MHz", self.addr[0], self.addr[1], val / 1e6)
                    elif cmd == 0x02 and val >= 100000:
                        self.debit = float(val)
                        log.info("%s:%d debit %d echantillons/s", self.addr[0], self.addr[1], val)
        except OSError:
            pass
        self.vivant = False
        try:
            self.sk.close()
        except OSError:
            pass
        log.info("%s:%d parti (%d echantillons)", self.addr[0], self.addr[1], self.envoyes)

    def trame(self, porteuses):
        """One TDMA frame of the carriers in band, at this client's rate, sent as 8-bit I/Q."""
        fs, fc = self.debit, self.hz
        # a frame lasts L samples (not an integer): `avance` is how far after the start of this
        # frame its first sample falls, carried from frame to frame so that time never slips
        L = TRAME_SYM / SYMBOLE_HZ * fs
        n = int(np.ceil(L - self.avance))
        iq = np.zeros(n, dtype=np.complex64)
        pos = (np.arange(n) + self.avance) * (SYMBOLE_HZ / fs)       # symbol time of each sample
        self.avance = self.avance + n - L
        for hz, slots in porteuses.items():
            df = hz - fc
            if abs(df) > fs / 2.0 + 150e3:
                continue
            voie = np.zeros(n, dtype=np.complex64)
            for tn, bits in slots.items():
                debut = tn * SLOT_SYM
                k0 = int(np.searchsorted(pos, debut, "left"))
                k1 = int(np.searchsorted(pos, debut + 148.0, "left"))
                if k1 <= k0:
                    continue
                ph = phase_gmsk(bits)
                voie[k0:k1] = np.exp(1j * np.interp((pos[k0:k1] - debut) * OSR, np.arange(len(ph)), ph))
            if df:
                voie *= np.exp(2j * np.pi * df / fs * (self.n + np.arange(n))).astype(np.complex64)
            iq += voie
        self.n += n
        iq = iq * 0.45 + (np.random.randn(n) + 1j * np.random.randn(n)).astype(np.complex64) * 0.004
        out = np.empty(2 * n, dtype=np.uint8)
        out[0::2] = np.clip(iq.real * 127.0 + 127.5, 0, 255)
        out[1::2] = np.clip(iq.imag * 127.0 + 127.5, 0, 255)
        try:
            self.sk.sendall(out.tobytes())
            self.envoyes += n
        except OSError:
            self.vivant = False


class Radio:
    def __init__(self, graines, port, bind):
        self.matrice = Matrice()
        self.clients = []
        self.graines = [("127.0.0.1", g) for g in graines]
        self.cellules = {}               # seed address -> (arfcn, uplink Hz, downlink Hz, boot)
        self.sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sk.bind(("127.0.0.1", 0))
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind((bind, port))
        self.srv.listen(8)
        self.port = port
        self.sortie = None               # the next frame to give

    def appeler(self):
        for g in self.graines:
            try:
                self.sk.sendto(b"AIR1?" + bytes([0xFF]), g)
            except OSError:
                pass

    def recevoir(self, data, addr):
        if data[:5] == b"PNT1!" and len(data) >= 5 + 11:
            boot, arfcn, bsic, fn = struct.unpack(">IHBI", data[5:16])
            c = self.cellules.get(addr)
            if c is None or c[0] != arfcn or c[3] != boot:
                try:
                    ul, dl = frequences(arfcn)
                except ValueError as e:
                    log.warning("%s", e)
                    return
                self.cellules[addr] = (arfcn, ul, dl, boot)
                self.sortie = None       # another bridge: its frame numbers start again
                log.info("cellule ARFCN %d (BSIC %d) : descendant %.1f MHz, montant %.1f MHz (graine %s:%d)",
                         arfcn, bsic, dl / 1e6, ul / 1e6, addr[0], addr[1])
        elif data[:5] == b"PNT1B" and len(data) >= 5 + 8 + 148:
            c = self.cellules.get(addr)
            if c is None:
                return
            p = data[5:]
            tn = p[0] & 7
            fn = struct.unpack_from(">I", p, 1)[0] % HYPERFRAME
            montant = p[6] == 0xA5
            self.matrice.poser(c[1] if montant else c[2], fn, tn, p[8:156])

    def donner(self):
        """Gives the clients every frame older than the newest one by RETARD."""
        fn = self.matrice.fn
        if fn is None:
            return
        cible = (fn - RETARD) % HYPERFRAME
        # far from the target in either direction: start again there. NOT when the output is just
        # ahead of it (frame `cible` already given, the usual state between two frames): resetting
        # there gave every frame twice, the second time empty - an air at half speed, on which
        # gr-gsm decoded nothing.
        if self.sortie is None or 2000 < (cible - self.sortie) % HYPERFRAME < HYPERFRAME - 2000:
            self.sortie = cible
        self.clients = [c for c in self.clients if c.vivant]
        while (cible - self.sortie) % HYPERFRAME < HYPERFRAME // 2 and self.sortie != (cible + 1) % HYPERFRAME:
            porteuses = self.matrice.prendre(self.sortie)
            for c in self.clients:
                c.trame(porteuses)
            self.sortie = (self.sortie + 1) % HYPERFRAME

    def run(self):
        log.info("radio : rtl_tcp sur %s:%d, graine(s) %s", self.srv.getsockname()[0], self.port,
                 " ".join(str(g[1]) for g in self.graines))
        log.info("radio : grgsm_capture -a rtl_tcp=127.0.0.1:%d -f <MHz du descendant>M -s 1000000 -c air.cfile", self.port)
        appel = bilan = 0.0
        while True:
            t = time.monotonic()
            if t - appel >= 1.0:
                appel = t
                self.appeler()
            if t - bilan >= 10.0:
                bilan = t
                for l in self.matrice.resume():
                    log.info("matrice : %s | %d client(s)", l, len(self.clients))
            r, _, _ = select.select([self.sk, self.srv], [], [], 0.2)
            if self.srv in r:
                sk, addr = self.srv.accept()
                sk.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                c = Client(sk, addr, self)
                c.start()
                self.clients.append(c)
                log.info("%s:%d branche", addr[0], addr[1])
            if self.sk in r:
                for _ in range(256):
                    try:
                        data, addr = self.sk.recvfrom(2048, socket.MSG_DONTWAIT)
                    except (BlockingIOError, OSError):
                        break
                    self.recevoir(data, addr)
                self.donner()


def main():
    ap = argparse.ArgumentParser(description="The radio of the interface: the air of the bench as I/Q (rtl_tcp).")
    ap.add_argument("--graine", default="6791", help="seed port(s) of the bridge(s), comma separated (default 6791)")
    ap.add_argument("--port", type=int, default=1234, help="rtl_tcp port (default 1234)")
    ap.add_argument("--bind", default="127.0.0.1", help="listening address (default 127.0.0.1)")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s [radio] %(message)s", datefmt="%H:%M:%S")
    Radio([int(g) for g in a.graine.split(",") if g], a.port, a.bind).run()


if __name__ == "__main__":
    main()
