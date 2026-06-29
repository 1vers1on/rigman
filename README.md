# rigman — rigctld supervisor + CLI

A single-file Python daemon that launches and babysits Hamlib's `rigctld`, resolves
your radio's serial port from its **USB descriptor** (so it survives `/dev/ttyUSB*`
renumbering), and lets you manage every rigctld setting from a CLI — with changes
applied **live**, no service restart needed.

No third-party packages required. `python-pyserial` is used for USB enumeration if
installed; otherwise rigman reads `/sys` directly.

## Install

```bash
# from a clone:
python -m pip install .

# or editable for development:
# python -m pip install -e .

# optional, nicer device enumeration:
python -m pip install .[serial]

# if you prefer a local script without packaging:
sudo install -m 755 rigman.py /usr/local/bin/rigman

# optional, nicer device enumeration:
sudo pacman -S --needed python-pyserial hamlib
```

## Point it at your radio

```bash
rigman devices                 # list serial ports + their VID:PID / serial
rigman bind /dev/ttyUSB0       # capture that port's USB descriptor into config
rigman config set model 3073   # your Hamlib model id (rigctl --list to find it)
rigman config set speed 38400
rigman config set port 4532
rigman config set ptt_type RIG # PTT over CAT; or DTR/RTS/CM108/GPIO/NONE
rigman resolve                 # confirm it finds the device
```

`bind` is the key trick: it stores VID/PID/serial, not the path, so the daemon
re-finds the radio on the next boot even if it comes up as `ttyUSB1`.

## Run it

```bash
rigman install-service         # writes ~/.config/systemd/user/rigman.service
systemctl --user daemon-reload
systemctl --user enable --now rigman
systemctl --user status rigman
```

(For a system-wide service: `sudo rigman --system install-service --user youruser`,
then `sudo systemctl enable --now rigman`.)

## Day-to-day

```bash
rigman status                  # supervisor + rigctld state, resolved device, command
rigman disable                 # stop rigctld but keep the supervisor (and unit) alive
rigman enable                  # start it again
rigman restart                 # bounce rigctld now
rigman config set port 4600    # any config change auto-applies within ~2s
rigman config show             # full current config
```

## Every rigctld setting is exposed

`model`, `device`/`usb.*`, `speed`, `listen_addr`, `port`, `ptt_type`, `ptt_device`,
`dcd_type`, `dcd_device`, `civaddr`, plus:

```bash
rigman config set set_conf.dtr_state OFF      # arbitrary --set-conf PARM=VAL
rigman config set extra_args "--vfo"          # raw passthrough flags
rigman config set verbose 2                   # -v -v for debugging
```

## How sharing works with WSJT-X / fldigi / GridTracker

rigman owns the serial port; everything else connects to `rigctld` over TCP as
**Hamlib NET rigctl** at `localhost:<port>` (default 4532). That's what lets multiple
programs use one radio at once. See the station guide for the full app config.

## Notes

- Config file: `~/.config/rigman/config.json` (user) or `/etc/rigman/config.json`
  (system / run as root). Override with `--config PATH`.
- Control socket: `$XDG_RUNTIME_DIR/rigman.sock` (user) or `/run/rigman.sock` (system).
- The config file is the source of truth; CLI edits write it atomically and nudge a
  running daemon to reconcile. The daemon also re-reads it every poll, so it always
  converges on what the file says.
- rigctld's own output goes to stdout/stderr, so `journalctl --user -u rigman` shows it.