# interface

The air of the bench, between the Osmocom network and the emulated phone. The bench is typed
command by command:

    interface   osmocom   dspcon   qosmocon   mobile   [grgsm] [pbx] [configs]

`interface` starts three things (the former `no_rf` repository is here, in `pont/`):

- **the bridge** (`pont/`): osmo-bts-trx (TRXD) on one side, the Calypso DSP on the other;
- **the seed** (`pont/graine.py`, udp 6791): every burst of the bridge, both directions, given
  to whoever subscribes. Each subscriber asks for its timeslots; the seed keeps the matrix
  subscribers x timeslots and logs it when it changes. A subscriber may hand uplink bursts back.
  The multiplexer of the other Calypsos (`interface air`), the radio, a tap: all subscribers;
- **the radio** (`pont/radio.py`, rtl_tcp on 127.0.0.1:1234): a subscriber that keeps the
  matrix of the air (carrier x frame x timeslot -> burst, downlink and uplink carriers of
  the cell) and serves it as I/Q, GMSK modulated, at the frequency and rate the client tunes.
  SDR tools run on it as on real air.

    interface                   # starts the bridge and the radio (restarts them if a value changed)
    interface air               # the air between several Calypsos, instead of the bridge
    interface stop | status | restart
    no_rf                       # the former name: calls interface (no_rf air, --stop, --status)
    interface show              # the effective values and where each comes from
    interface set KEY VALUE     # your value, in /etc/default/osmo-interface (root)
    interface unset KEY         # back to the default
    interface get KEY | env | run CMD [ARGS] | files

## gr-gsm on the bench

    grgsm                            # the radio, the cell, the tools found
    grgsm capture -T 5 air.cfile     # grgsm_capture --args=rtl_tcp=127.0.0.1:1234 -f <downlink> -s 1000000
    grgsm decode air.cfile           # grgsm_decode -c air.cfile -a <ARFCN> -m BCCH -t 0 -v
    grgsm livemon                    # grgsm_livemon_headless on the radio (GSMTAP, udp 4729)
    grgsm uplink capture up.cfile    # the same on the uplink carrier

Checked on the bench (2026-12-06, one cell, ARFCN 1): `grgsm capture` then `grgsm decode` give
the SCH (BSIC, frame numbers) and the System Information of the BCCH. The stream follows the
bench's clock: about 0.8 x real time on this machine, without holes. Not tried: livemon,
scanner, the uplink carrier, a TCH.

## The settings

Order, the first one wins: the environment, `/etc/default/osmo-interface`, then `interface.env`
of this repository. `dspcon` and `qosmocon` read the same. The defaults are the profile of the
call that went through end to end (mask-ROM vocoder): pacing `CALYPSO_PONT_LOCKSTEP=1`,
`CALYPSO_BSP_STREAM=1`; the FR codec flags of the C54x; `PONT_UL_RAW_TCH=1` (without it the
FACCH of the TCH never reaches osmo-bts-trx: ASSIGNMENT FAILURE, the call drops).
`RADIO=0`: no radio; `RADIO_PORT`; `INTERFACE_RUN` (logs and pids, default `/tmp/interface`).

Restart `dspcon` and `qosmocon` after a change: each reads the interface at start.

`scripts/build_gnuradio.sh`: GNU Radio, gr-osmosdr and gr-gsm in a Python environment.

## Install

    make install      # interface, grgsm, norf in /usr/local/bin
    make deb          # dist/osmo-banc-interface_*.deb (Ubuntu 24.04)

Expected at `/opt/GSM/interface` (`GSM_ROOT`); dspcon and qosmocon read
`$GSM_ROOT/interface/interface.env` directly (`OSMO_INTERFACE_DEFAULTS` to point elsewhere).

## Several phones: `interface instance N`

The bridge serves the bench phone (instance 1); its air multiplexer (`pont/air.py --graine`)
serves the others (2..6, `PONT_INSTANCES`), **hot**: start or stop them while the bench runs.

    sudo interface instance 2 dspcon
    sudo interface instance 2 qosmocon
    sudo interface instance 2 mobile      # telnet 127.0.0.1 4347, IMSI of mobile.cfg + 1
    interface instance 2                  # its state

Or, instead of the three, the phone as a GPRS modem:

    sudo interface instance 2 gprs        # attach, PDP context, address in the netns gprs2; Ctrl-C stops it
    sudo ip netns exec gprs2 ping 1.1.1.1

Everything sent from that namespace is SNDCP/LLC/RLC blocks on the PDCH (CS-1: about 1 kB/s, a round trip of
2 s). `scripts/gprs-socks.py` opens it to the browser of osmo-gtk (SOCKS5, 127.0.0.1:10800+N), whose
connections go by the phone only; the same script on the address of the GGSN opens them to the sites (a TCP
gateway: a server drops a handshake that takes the 3 to 6 s of the radio). `pont/pdch.py` gives the PCU the empty uplink frames of the PDCH.

Each instance has its own `/dev/shm` (the host's `/dev/shm/calypsoN`, private mount namespace),
DSP socket (`/tmp/calypso_dspN.sock`), BSP port, L1CTL socket (`/tmp/osmocom_l2_N`) and mobile
config (`/tmp/interface/mobile_instanceN.cfg`). `/tmp/osmocom_l2_1` is NOT a second phone: it is
the second L1CTL socket of the bench phone (`qosmocon -N`).

The TCH of these phones (`pont/annexes.py`). An OsmocomBB phone on the free ROM codes and ciphers
its own bursts, speech and data (TCH/F9.6, mobile to mobile). A Magnetite (TI's firmware on TI's
ROM) has its uplink TCH/F coded by the bridge, from the FACCH and SACCH blocks its DSP hands over
and the microphone of the host; its downlink speech is played on the host. In clear the bridge arms
that TCH on the ASSIGNMENT COMMAND it reads on the SDCCH. Under A5 the message is ciphered: the DSP
of the instance, which reads it deciphered, tells the timeslot
(`/dev/shm/calypsoN/calypso_tch_firmware`), and the bridge ciphers and deciphers that TCH with the
key the same DSP publishes (`calypsoN/calypso_kc_l1`). TCH/F only.

The bridge is not restarted alone under a running network: its clock starts again from 0, the BTS
restarts and every phone loses the cell. Restart the whole bench.

## Authors

- bbaranoff (author)
- Indirect author: Vadim Yanitskiy (fixeria). The bridge (`pont/`) takes its idea from his
  fake_trx (osmocom-bb, `src/target/trx_toolkit`).

Code written with the support of Osmocom's work (osmocom-bb, libosmocore, trx_toolkit). Not
affiliated with or endorsed by Osmocom.
