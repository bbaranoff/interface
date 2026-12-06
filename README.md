# interface

The interface between the Osmocom network and the emulated phone: one place for the settings
that the bridge (`no_rf`), the DSP (`dspcon`, c54x_exe) and the ARM (`qosmocon`, QEMU) must
share. Osmocom itself (`operator`, `/etc/default/osmo-banc`) does not read it: the network and
this interface are separate.

    interface                   # the effective values and where each comes from
    interface set KEY VALUE     # your value, in /etc/default/osmo-interface (root)
    interface unset KEY         # back to the default
    interface get KEY
    interface env               # export lines: eval "$(interface env)" (what no_rf does)
    interface run CMD [ARGS]    # CMD with the interface in its environment

Order, the first one wins: the environment, `/etc/default/osmo-interface`, then `interface.env`
of this repository. The defaults are the profile of the call that went through end to end
(mask-ROM vocoder): pacing `CALYPSO_PONT_LOCKSTEP=1`, `CALYPSO_BSP_STREAM=1`; the FR codec flags
of the C54x; `PONT_UL_RAW_TCH=1` (without it the FACCH of the TCH never reaches osmo-bts-trx:
ASSIGNMENT FAILURE, the call drops).

Restart `no_rf`, `dspcon` and `qosmocon` after a change: each reads the interface at start.

## Install

    make install      # interface in /usr/local/bin
    make deb          # dist/osmo-banc-interface_*.deb (Ubuntu 24.04)

Expected at `/opt/GSM/interface` (`GSM_ROOT`); dspcon and qosmocon read
`$GSM_ROOT/interface/interface.env` directly (`OSMO_INTERFACE_DEFAULTS` to point elsewhere).
