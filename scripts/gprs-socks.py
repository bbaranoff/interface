#!/usr/bin/env python3
# gprs-socks.py - the way out of the browser of osmo-gtk by the GPRS of a phone. Two halves, one on each side
# of the radio, started by gprs-modem.sh:
#
#   gprs-socks.py N NETNS IP GATEWAY    the phone's side: a SOCKS5 proxy (CONNECT) that LISTENS on the host,
#       127.0.0.1:10800+N, and CONNECTS from the network namespace NETNS, where the only road is the tun of
#       the phone's PDP context: everything is SNDCP / LLC / RLC blocks on the PDCH, from the address IP the
#       GGSN gave. No fallback on the host: no PDP context, no connection. /run/osmo-gprs/N holds IP.
#   gprs-socks.py passerelle N GATEWAY  the network's side, on the address of the GGSN: opens the connection to
#       the site and resolves its name, as the TCP gateways of the GPRS operators did. A round trip on the
#       radio takes 2 to 6 s and the web servers of today drop a handshake after some 3 s: end to end, one
#       page out of two came back empty. It answers the phones only and reaches public addresses only.
#
# Between the two, on GATEWAY:10700+N, one line « host port » and then the bytes of the connection: no round
# trip before the first byte of the browser. Root (setns).
import ipaddress
import os
import signal
import socket
import struct
import sys
import threading

ETAT = "/run/osmo-gprs"


def lire(s, n):
    b = b""
    while len(b) < n:
        d = s.recv(n - len(b))
        if not d:
            raise OSError("ferme")
        b += d
    return b


def copier(a, b):
    try:
        while True:
            d = a.recv(4096)
            if not d:
                break
            b.sendall(d)
    except OSError:
        pass
    for s, sens in ((b, socket.SHUT_WR), (a, socket.SHUT_RD)):
        try:
            s.shutdown(sens)
        except OSError:
            pass


def relier(a, b):
    a.settimeout(None)
    b.settimeout(None)
    t = threading.Thread(target=copier, args=(a, b), daemon=True)
    t.start()
    copier(b, a)
    t.join()


def telephone(c, ip, passerelle):
    """One connection of the browser: SOCKS5 answered here, the rest through the radio."""
    loin = None
    try:
        c.settimeout(20)
        lire(c, lire(c, 2)[1])
        c.sendall(b"\5\0")
        _v, cmd, _r, typ = lire(c, 4)
        if typ == 1:
            hote = socket.inet_ntoa(lire(c, 4))
        elif typ == 3:
            hote = lire(c, lire(c, 1)[0]).decode("ascii")
        else:
            c.sendall(b"\5\x08\0\1" + bytes(6))
            return
        port = struct.unpack(">H", lire(c, 2))[0]
        if cmd != 1 or not hote or not hote.isprintable() or " " in hote:
            c.sendall(b"\5\7\0\1" + bytes(6))
            return
        try:
            loin = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            loin.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            loin.bind((ip, 0))
            loin.settimeout(60)
            loin.connect(passerelle)
            loin.sendall(b"%s %d\n" % (hote.encode(), port))
        except OSError as e:
            print("gprs-socks : %s:%d : %s" % (hote, port, e), flush=True)
            c.sendall(b"\5\4\0\1" + bytes(6))
            return
        c.sendall(b"\5\0\0\1" + socket.inet_aton(ip) + bytes(2))
        relier(c, loin)
    except (OSError, UnicodeError):
        pass
    finally:
        c.close()
        if loin:
            loin.close()


def reseau(c, _pair):
    """One connection of a phone: the site is reached from here."""
    loin = None
    try:
        c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        c.settimeout(60)
        ligne = b""
        while not ligne.endswith(b"\n") and len(ligne) < 300:
            ligne += lire(c, 1)
        hote, port = ligne.decode("ascii").split()
        try:
            adresses = [a[4][0] for a in socket.getaddrinfo(hote, int(port), socket.AF_INET, socket.SOCK_STREAM)]
            publiques = [a for a in adresses if ipaddress.ip_address(a).is_global]
            if not publiques:
                raise OSError("adresse non publique, refusee")
            loin = socket.create_connection((publiques[0], int(port)), 20)
        except OSError as e:
            print("passerelle : %s:%s : %s" % (hote, port, e), flush=True)
            return
        relier(c, loin)
    except (OSError, UnicodeError, ValueError):
        pass
    finally:
        c.close()
        if loin:
            loin.close()


def ecouter(adresse):
    l = socket.socket()
    l.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    l.bind(adresse)
    l.listen(32)
    return l


def main():
    a = sys.argv[1:]
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if len(a) == 3 and a[0] == "passerelle":
        l = ecouter((a[2], 10700 + int(a[1])))
        phones = ipaddress.ip_network(a[2] + "/24", strict=False)
        print("passerelle : %s:%d" % l.getsockname(), flush=True)
        while True:
            c, pair = l.accept()
            if ipaddress.ip_address(pair[0]) not in phones:
                c.close()
                continue
            threading.Thread(target=reseau, args=(c, pair), daemon=True).start()
    if len(a) != 4:
        sys.exit("gprs-socks.py N NETNS IP GATEWAY | gprs-socks.py passerelle N GATEWAY")
    n, ns, ip, gw = int(a[0]), a[1], a[2], a[3]
    l = ecouter(("127.0.0.1", 10800 + n))       # in the namespace of the host...
    fd = os.open("/run/netns/" + ns, os.O_RDONLY)
    os.setns(fd, os.CLONE_NEWNET)               # ...everything opened from here on is the phone's
    os.close(fd)
    os.makedirs(ETAT, mode=0o755, exist_ok=True)
    f = os.path.join(ETAT, str(n))
    with open(f, "w") as h:
        h.write(ip + "\n")
    print("gprs-socks : telephone %d : 127.0.0.1:%d -> %s (netns %s)" % (n, 10800 + n, ip, ns), flush=True)
    try:
        while True:
            c, _ = l.accept()
            threading.Thread(target=telephone, args=(c, ip, (gw, 10700 + n)), daemon=True).start()
    finally:
        os.unlink(f)


if __name__ == "__main__":
    main()
