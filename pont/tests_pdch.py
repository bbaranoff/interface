"""pont/pdch.py alone: python3 -m pont.tests_pdch (from the repository)."""
import ctypes
from pont import gsm, pdch


def verifier(nom, ok):
    print("  %s  %s" % ("OK" if ok else "KO", nom))
    return ok


def main():
    r = []
    # the empty burst decodes to nothing, whatever the coding scheme (soft bits as osmo-bts makes them)
    for v in (0, 127, -127):
        sb = (ctypes.c_int8 * 456)(*([v] * 456))
        l2 = (ctypes.c_uint8 * 64)()
        usf, ne, nt = ctypes.c_uint8(), ctypes.c_int(), ctypes.c_int()
        rc = gsm._cod.gsm0503_pdtch_decode(l2, sb, ctypes.byref(usf), ctypes.byref(ne), ctypes.byref(nt))
        r.append(verifier("burst vide (%+d) : aucun bloc decode (rc %d)" % (v, rc), rc < 0))
    H = pdch.HYPERFRAME
    depart = H - 40
    env = []
    p = pdch.Remplisseur(lambda tn, fn, b: env.append((fn, tn, "v")), lambda tn: tn in (6, 7), marge=20)
    for k in range(200):                         # across the wrap of the hyperframe
        fn = (depart + k) % H
        for tn in (2, 6, 7):
            p.descendant(tn, fn)
        for tn, retard in ((6, 7), (7, 15)):     # two phones, not the same lag
            f = (fn - retard) % H
            if 40 <= k - retard < 44:
                p.reel(tn, f, lambda f=f, tn=tn: env.append((f, tn, "r")))
    fns = [f for f, _, _ in env]
    r.append(verifier("une seule horloge pour les deux voies", all(pdch.ecart(b, a) >= 0 for a, b in zip(fns, fns[1:]))))
    r.append(verifier("8 bursts reels, chacun une fois", sorted(x[:2] for x in env if x[2] == "r")
                      == sorted(((depart + k) % H, tn) for k in range(40, 44) for tn in (6, 7))))
    attendu = [(f, tn) for f in ((depart - 20 + k) % H for k in range(1, 200)) for tn in (6, 7)
               if f % 13 != 12 or (f, tn, "r") in env]
    r.append(verifier("aucun trou ni doublon (hors trames 12)", [x[:2] for x in env] == attendu))
    n, f = len(env), (depart + 199 - 25) % H
    p.reel(6, f, lambda: env.append((f, 6, "r")))
    r.append(verifier("burst trop tardif : perdu, l attente s allonge (%d)" % p.marge, len(env) == n and p.marge == 31))
    p.descendant(6, 500000)
    r.append(verifier("saut de la BTS : pas de rafale", len(env) == n))
    p.reel(2, 5, lambda: env.append((5, 2, "r")))
    r.append(verifier("voie TCH : sans attente", len(env) == n + 1))
    print("TOUT OK" if all(r) else "ECHECS")
    return 0 if all(r) else 1


if __name__ == "__main__":
    raise SystemExit(main())
