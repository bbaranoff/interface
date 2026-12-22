#!/bin/bash
# gprs-modem.sh N DSP_SOCK L2_SOCK VTY RUN INTERFACE - phone N as a GPRS modem (interface instance N gprs).
# Its DSP and its firmware are started when they do not run yet; what is started here stops with it.
# Logs: RUN/gprsN-{dsp,qosmocon,modem,socks}.log
#   GPRS_APN=internet  GPRS_FIRMWARE=...bin  DSPCON_ROM=directory  GPRS_NAT=0 (leave the NAT of the APN alone)
set -uo pipefail
n=$1 dsp=$2 l2=$3 vty=$4 RUN=$5 interface=$6
G="${GSM_ROOT:-/opt/GSM}"; ici="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ns="gprs$n"; tun="gprs$n"; apn="${GPRS_APN:-internet}"; journal="$RUN/gprs$n-modem.log"; pids=()
dire() { echo "gprs : telephone $n : $*"; }
ecoute() { ss -lxH 2>/dev/null | grep -qw -- "$1"; }
attendre() { local i; for i in $(seq 120); do ecoute "$1" && return 0; sleep 0.25; done; dire "$1 : rien n ecoute" >&2; return 1; }
# The SGSN forgets this phone. A phone that comes back without having detached (its modem was stopped) makes
# osmo-sgsn delete the old context AND the new one: « Unknown IMSI, discarding GSUP request », the attach
# fails. So the old one goes first, by its VTY.
oublier() {
    [ -n "${imsi:-}" ] || return 0
    python3 -I - "$imsi" 2>/dev/null <<'PY'
import socket, sys, time
s = socket.create_connection(("127.0.0.1", 4245), 2)
s.settimeout(1)
for c in ("enable", "update-subscriber imsi %s cancel subscription-withdraw" % sys.argv[1], "exit"):
    s.sendall(c.encode() + b"\r\n")
    time.sleep(0.2)
s.recv(4096)
PY
}
socks=""; modem=""
fin() {
    trap - EXIT INT TERM
    [ -n "$socks" ] && kill "$socks" 2>/dev/null
    [ -n "$modem" ] && kill "$modem" 2>/dev/null
    oublier
    local i; for ((i = ${#pids[@]} - 1; i >= 0; i--)); do kill "${pids[i]}" 2>/dev/null; sleep 0.5; done
    ip netns del "$ns" 2>/dev/null; dire "arrete"
}
command -v modem >/dev/null || { dire "commande modem absente (paquet osmocom-bb-host)" >&2; exit 1; }
fw="${GPRS_FIRMWARE:-}"
for f in "$fw" "$G/firmware/board/compal_e88/layer1-gprs.highram.bin" "$ici/../../firmware/board/compal_e88/layer1-gprs.highram.bin"; do
    [ -n "$f" ] && [ -r "$f" ] && { fw="$f"; break; }; done
[ -r "$fw" ] || { dire "firmware GPRS absent : $G/firmware/board/compal_e88/layer1-gprs.highram.bin (paquet calypso-firmware)" >&2; exit 1; }
rom=""; for d in "${DSPCON_ROM:-}" "$HOME/.cache/dspcon/rom" "$G/c54x_exe/rom-libre/images"; do
    [ -n "$d" ] && [ -s "$d/calypso_dsp.PROM0.bin" ] && { rom="$d"; break; }; done
mkdir -p "$RUN"
cfg="$("$interface" instance "$n" abonne)" || exit 1
trap fin EXIT; trap 'exit 0' INT TERM
if ecoute "$l2"; then dire "qosmocon tourne deja : il doit porter le firmware GPRS ($fw)"
else
    ecoute "$dsp" || { "$interface" instance "$n" dspcon ${rom:+-r "$rom"} >"$RUN/gprs$n-dsp.log" 2>&1 </dev/null & pids+=($!); }
    attendre "$dsp" || exit 1
    QOSMOCON_FIRMWARE="$fw" "$interface" instance "$n" qosmocon >"$RUN/gprs$n-qosmocon.log" 2>&1 </dev/null & pids+=($!)
    attendre "$l2" || exit 1
    sleep 2                             # the firmware must be up
fi
# the way of the phones to the Internet (NAT of the APN): the module gprs, when it is there
[ "${GPRS_NAT:-1}" = 1 ] && [ -r "$G/gprs/network/apn-nat.sh" ] && bash "$G/gprs/network/apn-nat.sh" >/dev/null
ip netns add "$ns" 2>/dev/null; ip -n "$ns" link set lo up
ip netns exec "$ns" sysctl -qw net.ipv6.conf.all.disable_ipv6=1 net.ipv6.conf.default.disable_ipv6=1 2>/dev/null
# A round trip takes 2 to 6 s and Linux repeats its SYN every second: the copies fill the uplink, and a server
# with SYN cookies answers them with other sequence numbers, then resets the connection (« Empty reply »).
# One SYN per connection every 9 s is enough.
ip netns exec "$ns" nft -f - 2>/dev/null <<'EOF' || dire "nft absent : les SYN repetes passeront"
table ip gprs
delete table ip gprs
table ip gprs {
    set vus { type inet_service . ipv4_addr . inet_service; flags dynamic,timeout; timeout 9s; }
    chain sortie {
        type filter hook output priority 0;
        tcp flags & (syn|ack) == syn tcp sport . ip daddr . tcp dport @vus drop
        tcp flags & (syn|ack) == syn add @vus { tcp sport . ip daddr . tcp dport }
    }
}
EOF
arfcn="$(awk '/^ bts 0/{f=1} f && $1 == "arfcn" {print $2; exit}' /etc/osmocom/osmo-bsc.cfg 2>/dev/null)"
val() { awk -v k="$1" '$1 == k {$1 = ""; sub(/^ +/, ""); print; exit}' "$cfg"; }
cat > "$RUN/gprs$n-modem.cfg" <<EOF
line vty
 no login
 bind 127.0.0.1 $vty
log stderr
 logging filter all 1
 logging color 0
 logging timestamp 1
 logging print category 1
 logging print level 1
 logging level all notice
 logging level l1c error
ms 1
 layer2-socket $l2
 sim test
 imei $(printf '35892500865%03d' "$n")0 0
 imei-fixed
 test-sim
  imsi $(val imsi)
  ki $(val ki)
  no barred-access
  rplmn $(val rplmn)
 apn $apn
  tun-device $tun
  tun-netns $ns
  type-support v4
  no shutdown
 no shutdown
EOF
imsi="$(val imsi)"
# Attached and with an address within ATTENTE seconds, or the modem starts again (4 times).
ATTENTE="${GPRS_ATTENTE:-30}"; essai=0; actuelle=""
lancer() {
    essai=$((essai + 1)); actuelle=""; debut=$SECONDS
    oublier; sleep 1
    : > "$journal"
    stdbuf -oL -eL modem -c "$RUN/gprs$n-modem.cfg" -s "$l2" -a "${arfcn:-1}" >>"$journal" 2>&1 </dev/null & modem=$!
    dire "attache en cours, essai $essai (journal $journal)"
}
# the network's side of the way out of the browser, on the address of the GGSN (apn0)
ggsn="$(ip -4 -o addr show dev "${GPRS_APN_IF:-apn0}" 2>/dev/null | awk '{sub("/.*", "", $4); print $4; exit}')"
[ -n "$ggsn" ] || { dire "interface de l APN absente (apn0) : osmo-ggsn tourne-t-il ?" >&2; exit 1; }
python3 -u "$ici/gprs-socks.py" passerelle "$n" "$ggsn" >>"$RUN/gprs$n-socks.log" 2>&1 </dev/null & pids+=($!)
lancer
while :; do
    ip="$(grep -aoE 'Adding address [0-9.]+' "$journal" | tail -1 | awk '{print $3}')"
    # the modem of a package without libmnl cannot set the address of its tun: it is done here
    if [ -n "$ip" ] && [ "$ip" != "$actuelle" ]; then
        ip -n "$ns" -4 addr flush dev "$tun"
        if ip -n "$ns" addr add "$ip/32" dev "$tun" && ip -n "$ns" link set "$tun" up mtu 1400 \
           && ip -n "$ns" route replace default dev "$tun" src "$ip"; then
            actuelle="$ip"; essai=0; dire "PDP actif, adresse $ip ; ip netns exec $ns ping 1.1.1.1"
            [ -n "$socks" ] && { kill "$socks" 2>/dev/null; wait "$socks" 2>/dev/null; }
            python3 -u "$ici/gprs-socks.py" "$n" "$ns" "$ip" "$ggsn" >>"$RUN/gprs$n-socks.log" 2>&1 </dev/null & socks=$!
        fi
    fi
    if ! kill -0 "$modem" 2>/dev/null || { [ -z "$actuelle" ] && [ $((SECONDS - debut)) -ge "$ATTENTE" ]; }; then
        kill "$modem" 2>/dev/null; wait "$modem" 2>/dev/null
        [ -n "$socks" ] && { kill "$socks" 2>/dev/null; wait "$socks" 2>/dev/null; socks=""; }
        [ "$essai" -lt 4 ] || { dire "pas d adresse apres $essai essais : $journal" >&2; exit 1; }
        lancer
    fi
    sleep 1
done
