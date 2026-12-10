# Code written with the support of Osmocom's work (osmocom-bb, libosmocore, trx_toolkit).
# Indirect author: Vadim Yanitskiy (fixeria), fake_trx. Not affiliated with or endorsed by Osmocom.
# pont/tests_horloge.py - offline check of the slaved bench clock (pont/trx.py, Clock).
#
#   cd interface && python3 -m pont.tests_horloge
#
# The DSP is not aligned (calypso_horloge: cale = 0) and ticks at real time; the clock starts
# frozen at x0.53 (the 115.7 frames/s measured on the bench after a c54x_exe restart). It must
# come back to the tick rate, with fn() never stepping back. Then the DSP stops (tick frozen):
# once the last running periods are measured, the clock keeps its speed. Simulated time, no wall clock, nothing random.
import os
import struct
import sys
import tempfile

from . import gsm, trx


class Temps:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def ecrire(path, seq, cale, fn_bts, tick):
    with open(path, "r+b") as f:
        f.write(struct.pack("<IIII", seq, cale, fn_bts, tick))


def main():
    fd, path = tempfile.mkstemp(prefix="calypso_horloge_")
    os.write(fd, bytes(16))
    os.close(fd)
    temps = Temps()
    vrai = trx.time.monotonic
    trx.HORLOGE, trx.time.monotonic = path, temps
    echecs = 0
    try:
        os.environ["PONT_HORLOGE"] = "1"
        c = trx.Clock()
        c.dur = gsm.FRAME_DUR / 0.534                   # frozen slow, as measured
        c.t0 = temps.t
        pas = gsm.FRAME_DUR / 4
        tick, seq, fn_prec = 77000, 0, c.fn()
        for k in range(4 * 216 * 4):                    # 4 s of real time, DSP not aligned
            temps.t += pas
            if k % 4 == 3:
                tick += 1
                seq += 1
                ecrire(path, seq, 0, 0, tick)
            fn = c.fn()
            if (fn - fn_prec) % gsm.HYPERFRAME > gsm.HYPERFRAME // 2:
                print("ECHEC : fn() recule de %d a %d" % (fn_prec, fn))
                echecs += 1
                break
            fn_prec = fn
        ecart = abs(c.dur / gsm.FRAME_DUR - 1.0)
        print("DSP non cale, TICK au temps reel : duree de trame %.3f ms (%.4f x reelle)"
              % (c.dur * 1e3, c.dur / gsm.FRAME_DUR))
        if ecart > 0.01:
            print("ECHEC : la duree ne revient pas au rythme des TICK (ecart %.2f %%)" % (100 * ecart))
            echecs += 1
        for _ in range(4 * 43):                         # 0.2 s: the last running periods get measured
            temps.t += pas
            c.fn()
        dur = c.dur
        for _ in range(4 * 216):                        # 1 s more with the DSP stopped
            temps.t += pas
            c.fn()
        print("DSP arrete : duree %.6f ms (0,2 s apres l'arret : %.6f)" % (c.dur * 1e3, dur * 1e3))
        if c.dur != dur:
            print("ECHEC : la vitesse change alors que le DSP est arrete")
            echecs += 1
    finally:
        trx.time.monotonic = vrai
        os.unlink(path)
    print("tests_horloge : %s" % ("OK" if not echecs else "%d ECHEC(S)" % echecs))
    return 1 if echecs else 0


if __name__ == "__main__":
    sys.exit(main())
