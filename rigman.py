#!/usr/bin/env python3
"""
rigman - a supervisor daemon + CLI for Hamlib's rigctld.

What it does
------------
- Runs as a long-lived daemon (`rigman run`, the systemd ExecStart) that launches
  and babysits `rigctld`, restarting it if it dies or if its settings change.
- Resolves the rig's serial port from a USB descriptor (VID/PID/serial/etc.) so the
  daemon still finds your radio when /dev/ttyUSB* numbering shuffles between boots.
- Lets you manage every rigctld setting from the CLI (`rigman config set ...`),
  with changes applied live without restarting the service.
- Has an `enabled` switch (`rigman enable` / `rigman disable`) so you can tell it to
  *not run* the rig while keeping the manager (and the systemd unit) alive.
- Talks to the running daemon over a Unix control socket for status/reload/restart.

The config file is the source of truth. CLI edits write the file atomically and then
nudge a running daemon to reconcile. The daemon re-reads the file on every poll, so
it always converges on whatever the config says.

No third-party packages are required. pyserial is used for USB enumeration if present;
otherwise rigman falls back to reading /sys directly.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time

# ---------------------------------------------------------------------------
# Paths & context
# ---------------------------------------------------------------------------

DEFAULTS = {
    "enabled": True,            # master switch: run rigctld or not
    "model": 1,                 # Hamlib rig model id (1 = Dummy). `rigctl --list` to find yours
    "device": None,             # explicit serial path, e.g. "/dev/ttyUSB0" (overridden by usb match)
    "usb": {                    # USB descriptor matcher; any set field must match
        "vid": None,            # vendor id (int; CLI accepts 0x10c4 or 4292)
        "pid": None,            # product id
        "serial": None,         # USB serial string
        "manufacturer": None,
        "product": None,
        "location": None,       # USB topology location (stable per physical port)
    },
    "speed": 38400,             # serial baud
    "listen_addr": "127.0.0.1", # rigctld TCP bind address
    "port": 4532,               # rigctld TCP port
    "ptt_type": None,           # RIG | DTR | RTS | PARALLEL | CM108 | GPIO | GPION | NONE
    "ptt_device": None,         # PTT device path (if separate from CAT)
    "dcd_type": None,
    "dcd_device": None,
    "civaddr": None,            # Icom CI-V address
    "set_conf": {},             # arbitrary rigctld --set-conf PARM=VAL pairs
    "extra_args": [],           # raw passthrough args
    "rigctld_path": "rigctld",  # binary to exec
    "verbose": 0,               # number of -v flags
    "restart_delay": 3.0,       # seconds to wait before relaunching after a crash
    "poll_interval": 2.0,       # reconcile loop period
}

# keys that need type coercion when set from the CLI
TYPES = {
    "enabled": "bool",
    "model": "int",
    "speed": "int",
    "port": "int",
    "verbose": "int",
    "restart_delay": "float",
    "poll_interval": "float",
}


class Ctx:
    """Resolved runtime context (paths, mode)."""

    def __init__(self, system: bool, config_path: str | None, sock_path: str | None):
        self.system = system
        if config_path:
            self.config_path = config_path
        elif system:
            self.config_path = "/etc/rigman/config.json"
        else:
            base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
            self.config_path = os.path.join(base, "rigman", "config.json")

        if sock_path:
            self.sock_path = sock_path
        elif system:
            self.sock_path = "/run/rigman.sock"
        else:
            base = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/rigman-{os.getuid()}"
            self.sock_path = os.path.join(base, "rigman.sock")


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Config load / save / mutate
# ---------------------------------------------------------------------------

def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(ctx: Ctx) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))  # deep copy
    try:
        with open(ctx.config_path) as f:
            cfg = _deep_merge(cfg, json.load(f))
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, OSError) as e:
        log(f"warning: could not read config {ctx.config_path}: {e}")
    return cfg


def save_config(ctx: Ctx, cfg: dict) -> None:
    d = os.path.dirname(ctx.config_path)
    os.makedirs(d, exist_ok=True)
    tmp = ctx.config_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, ctx.config_path)  # atomic


def _parse_int_auto(v: str) -> int:
    return int(v, 0)  # supports 0x.., 0o.., decimal


def coerce_value(key: str, value: str):
    if key == "extra_args":
        return shlex.split(value)
    if key.startswith("usb."):
        sub = key[len("usb."):]
        if sub in ("vid", "pid"):
            return _parse_int_auto(value)
        return value
    if key.startswith("set_conf."):
        return value
    t = TYPES.get(key, "str")
    if t == "int":
        return _parse_int_auto(value)
    if t == "float":
        return float(value)
    if t == "bool":
        return value.strip().lower() in ("1", "true", "yes", "on", "y")
    return value


def set_key(cfg: dict, dotted: str, value) -> None:
    parts = dotted.split(".")
    node = cfg
    for p in parts[:-1]:
        node = node.setdefault(p, {})
    node[parts[-1]] = value


def get_key(cfg: dict, dotted: str):
    node = cfg
    for p in dotted.split("."):
        if not isinstance(node, dict) or p not in node:
            raise KeyError(dotted)
        node = node[p]
    return node


def unset_key(cfg: dict, dotted: str) -> None:
    parts = dotted.split(".")
    node = cfg
    for p in parts[:-1]:
        if not isinstance(node.get(p), dict):
            return
        node = node[p]
    node.pop(parts[-1], None)


# ---------------------------------------------------------------------------
# USB / serial device discovery and resolution
# ---------------------------------------------------------------------------

def list_serial_devices() -> list[dict]:
    """Enumerate serial ports with USB descriptors. pyserial preferred, sysfs fallback."""
    try:
        from serial.tools import list_ports  # type: ignore
        out = []
        for p in list_ports.comports():
            out.append({
                "device": p.device,
                "vid": p.vid,
                "pid": p.pid,
                "serial": p.serial_number,
                "manufacturer": p.manufacturer,
                "product": p.product,
                "location": p.location,
            })
        return sorted(out, key=lambda d: d["device"])
    except Exception:
        return _list_serial_sysfs()


def _read(path: str):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _list_serial_sysfs() -> list[dict]:
    out = []
    for tty in glob.glob("/sys/class/tty/*"):
        name = os.path.basename(tty)
        devlink = os.path.join(tty, "device")
        if not os.path.exists(devlink):
            continue
        dev_path = "/dev/" + name
        entry = {"device": dev_path, "vid": None, "pid": None, "serial": None,
                 "manufacturer": None, "product": None, "location": None}
        cur = os.path.realpath(devlink)
        # ascend the device tree until we find a USB device node (has idVendor)
        while cur and cur != "/":
            if os.path.exists(os.path.join(cur, "idVendor")):
                vid = _read(os.path.join(cur, "idVendor"))
                pid = _read(os.path.join(cur, "idProduct"))
                entry["vid"] = int(vid, 16) if vid else None
                entry["pid"] = int(pid, 16) if pid else None
                entry["serial"] = _read(os.path.join(cur, "serial"))
                entry["manufacturer"] = _read(os.path.join(cur, "manufacturer"))
                entry["product"] = _read(os.path.join(cur, "product"))
                entry["location"] = os.path.basename(cur)
                break
            cur = os.path.dirname(cur)
        # only surface real USB serial adapters / CDC-ACM, plus anything with a vid
        if name.startswith(("ttyUSB", "ttyACM")) or entry["vid"] is not None:
            out.append(entry)
    return sorted(out, key=lambda d: d["device"])


def _matches(usb: dict, entry: dict) -> bool:
    def eq(a, b):
        if isinstance(a, str) and isinstance(b, str):
            return a.strip().lower() == b.strip().lower()
        return a == b
    for field in ("vid", "pid", "serial", "manufacturer", "product", "location"):
        want = usb.get(field)
        if want in (None, ""):
            continue
        if not eq(want, entry.get(field)):
            return False
    return True


def usb_is_set(usb: dict) -> bool:
    return any(usb.get(f) not in (None, "") for f in
               ("vid", "pid", "serial", "manufacturer", "product", "location"))


def resolve_device(cfg: dict) -> tuple[str | None, str]:
    """Return (device_or_None, status).

    status: 'ok'      -> device path returned
            'none'    -> no device configured; run rigctld without -r
            'missing' -> a device/USB match is configured but not currently present
    """
    usb = cfg.get("usb", {})
    if usb_is_set(usb):
        for entry in list_serial_devices():
            if _matches(usb, entry):
                return entry["device"], "ok"
        return None, "missing"
    dev = cfg.get("device")
    if dev:
        return (dev, "ok") if os.path.exists(dev) else (None, "missing")
    return None, "none"


# ---------------------------------------------------------------------------
# rigctld command construction
# ---------------------------------------------------------------------------

def build_command(cfg: dict, device: str | None) -> list[str]:
    cmd = [cfg.get("rigctld_path", "rigctld"), "-m", str(cfg.get("model", 1))]
    if device:
        cmd += ["-r", device]
    if cfg.get("speed"):
        cmd += ["-s", str(cfg["speed"])]
    cmd += ["-t", str(cfg.get("port", 4532))]
    cmd += ["-T", str(cfg.get("listen_addr", "127.0.0.1"))]
    if cfg.get("ptt_type"):
        cmd += ["-P", str(cfg["ptt_type"])]
    if cfg.get("ptt_device"):
        cmd += ["-p", str(cfg["ptt_device"])]
    if cfg.get("dcd_type"):
        cmd += ["-D", str(cfg["dcd_type"])]
    if cfg.get("dcd_device"):
        cmd += ["-d", str(cfg["dcd_device"])]
    if cfg.get("civaddr") not in (None, ""):
        cmd += ["-c", str(cfg["civaddr"])]
    set_conf = cfg.get("set_conf") or {}
    if set_conf:
        pairs = ",".join(f"{k}={v}" for k, v in set_conf.items())
        cmd += ["-C", pairs]
    for _ in range(int(cfg.get("verbose", 0) or 0)):
        cmd.append("-v")
    cmd += list(cfg.get("extra_args") or [])
    return cmd


# ---------------------------------------------------------------------------
# Supervisor daemon
# ---------------------------------------------------------------------------

class Supervisor:
    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.stop_event = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.current_cmd: list[str] | None = None
        self.started_at: float | None = None
        self.last_status = "init"
        self.last_error: str | None = None
        self.restart_after = 0.0

    # ----- child process management -----
    def _start_rig(self, cmd: list[str]) -> None:
        try:
            # inherit stdout/stderr so rigctld output lands in journald
            self.proc = subprocess.Popen(cmd)
            self.current_cmd = cmd
            self.started_at = time.time()
            self.last_error = None
            log("started: " + " ".join(shlex.quote(c) for c in cmd))
        except FileNotFoundError:
            self.last_error = f"rigctld binary not found: {cmd[0]}"
            log("error: " + self.last_error)
            self.restart_after = time.time() + 10
        except Exception as e:  # pragma: no cover
            self.last_error = str(e)
            log("error starting rigctld: " + str(e))
            self.restart_after = time.time() + 10

    def _stop_rig(self) -> None:
        if self.proc and self.proc.poll() is None:
            log("stopping rigctld")
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                log("rigctld did not exit; killing")
                self.proc.kill()
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
        self.proc = None
        self.current_cmd = None
        self.started_at = None

    # ----- reconcile loop -----
    def reconcile_once(self) -> None:
        cfg = load_config(self.ctx)
        interval = float(cfg.get("poll_interval", 2.0) or 2.0)

        if not cfg.get("enabled", True):
            self._stop_rig()
            self.last_status = "disabled"
            return interval

        device, status = resolve_device(cfg)
        if status == "missing":
            self._stop_rig()
            self.last_status = "waiting-for-device"
            return interval

        desired = build_command(cfg, device)

        running = self.proc is not None and self.proc.poll() is None
        if running:
            if desired != self.current_cmd:
                log("config changed; restarting rigctld")
                self._stop_rig()
                self._start_rig(desired)
            self.last_status = "running"
        else:
            if self.proc is not None:  # it died
                rc = self.proc.poll()
                log(f"rigctld exited (code {rc})")
                self.proc = None
                self.restart_after = time.time() + float(cfg.get("restart_delay", 3.0))
                self.last_status = "crashed"
            if time.time() >= self.restart_after:
                self._start_rig(desired)
                self.last_status = "running" if self.proc else "error"
            else:
                self.last_status = "restarting"
        return interval

    def loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                interval = self.reconcile_once() or 2.0
            except Exception as e:  # keep the daemon alive no matter what
                self.last_error = str(e)
                log("reconcile error: " + str(e))
                interval = 5.0
            # sleep, but wake immediately if a CLI command nudges us
            self.wake.wait(timeout=interval)
            self.wake.clear()
        self._stop_rig()

    # ----- status snapshot -----
    def snapshot(self) -> dict:
        cfg = load_config(self.ctx)
        device, status = resolve_device(cfg)
        running = self.proc is not None and self.proc.poll() is None
        return {
            "ok": True,
            "supervisor": "running",
            "enabled": cfg.get("enabled", True),
            "rig_state": self.last_status,
            "rig_running": running,
            "rig_pid": self.proc.pid if running else None,
            "device": device,
            "device_status": status,
            "model": cfg.get("model"),
            "listen": f"{cfg.get('listen_addr')}:{cfg.get('port')}",
            "command": self.current_cmd,
            "uptime_sec": round(time.time() - self.started_at, 1) if self.started_at else None,
            "last_error": self.last_error,
        }

    # ----- control socket -----
    def serve(self) -> None:
        # refuse to run two supervisors on the same socket
        if _ping_daemon(self.ctx) is not None:
            log(f"another supervisor is already running on {self.ctx.sock_path}")
            sys.exit(1)
        try:
            os.unlink(self.ctx.sock_path)
        except FileNotFoundError:
            pass
        os.makedirs(os.path.dirname(self.ctx.sock_path), exist_ok=True)

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.ctx.sock_path)
        os.chmod(self.ctx.sock_path, 0o600)
        srv.listen(8)
        srv.settimeout(1.0)

        signal.signal(signal.SIGTERM, lambda *_: self.stop_event.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop_event.set())

        worker = threading.Thread(target=self.loop, daemon=True)
        worker.start()
        log(f"rigman supervisor up; control socket {self.ctx.sock_path}")

        try:
            while not self.stop_event.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                with conn:
                    self._handle_conn(conn)
        finally:
            self.stop_event.set()
            self.wake.set()
            worker.join(timeout=10)
            srv.close()
            try:
                os.unlink(self.ctx.sock_path)
            except FileNotFoundError:
                pass
            log("rigman supervisor stopped")

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            data = b""
            conn.settimeout(2.0)
            while b"\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            if not data:
                return
            req = json.loads(data.decode().strip())
            resp = self._dispatch(req)
        except Exception as e:
            resp = {"ok": False, "error": str(e)}
        try:
            conn.sendall((json.dumps(resp) + "\n").encode())
        except OSError:
            pass

    def _dispatch(self, req: dict) -> dict:
        cmd = req.get("cmd")
        if cmd == "ping":
            return {"ok": True, "pong": True}
        if cmd == "status":
            return self.snapshot()
        if cmd == "reload":
            self.wake.set()  # loop re-reads config and converges
            return {"ok": True, "reloaded": True}
        if cmd == "restart":
            with self.lock:
                self._stop_rig()
                self.restart_after = 0.0
            self.wake.set()
            return {"ok": True, "restarted": True}
        if cmd == "stop":
            self.stop_event.set()
            self.wake.set()
            return {"ok": True, "stopping": True}
        return {"ok": False, "error": f"unknown command: {cmd}"}


# ---------------------------------------------------------------------------
# CLI -> daemon client
# ---------------------------------------------------------------------------

def _ping_daemon(ctx: Ctx):
    return daemon_request(ctx, {"cmd": "ping"}, quiet=True)


def daemon_request(ctx: Ctx, obj: dict, timeout: float = 3.0, quiet: bool = False):
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(ctx.sock_path)
        s.sendall((json.dumps(obj) + "\n").encode())
        data = b""
        while b"\n" not in data:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        s.close()
        if not data:
            return None
        return json.loads(data.decode().strip())
    except (FileNotFoundError, ConnectionRefusedError, socket.timeout, OSError):
        return None


def nudge(ctx: Ctx) -> None:
    """Best-effort: tell a running daemon to re-read config."""
    daemon_request(ctx, {"cmd": "reload"}, quiet=True)


# ---------------------------------------------------------------------------
# CLI command handlers
# ---------------------------------------------------------------------------

def cmd_run(ctx: Ctx, args) -> int:
    Supervisor(ctx).serve()
    return 0


def cmd_status(ctx: Ctx, args) -> int:
    snap = daemon_request(ctx, {"cmd": "status"})
    if snap is None:
        cfg = load_config(ctx)
        device, status = resolve_device(cfg)
        print("supervisor: NOT running")
        print(f"config:     {ctx.config_path}")
        print(f"enabled:    {cfg.get('enabled', True)}")
        print(f"model:      {cfg.get('model')}")
        print(f"device:     {device or '(none)'}  [{status}]")
        print(f"listen:     {cfg.get('listen_addr')}:{cfg.get('port')}")
        print("\nStart it with:  rigman run   (or:  systemctl --user start rigman)")
        return 3
    if not snap.get("ok"):
        print("error:", snap.get("error"))
        return 1
    print(f"supervisor:    {snap['supervisor']}")
    print(f"enabled:       {snap['enabled']}")
    print(f"rig state:     {snap['rig_state']}")
    print(f"rigctld:       {'running pid ' + str(snap['rig_pid']) if snap['rig_running'] else 'stopped'}")
    print(f"device:        {snap['device'] or '(none)'}  [{snap['device_status']}]")
    print(f"model:         {snap['model']}")
    print(f"listen:        {snap['listen']}")
    if snap.get("uptime_sec") is not None:
        print(f"uptime:        {snap['uptime_sec']}s")
    if snap.get("command"):
        print("command:       " + " ".join(shlex.quote(c) for c in snap["command"]))
    if snap.get("last_error"):
        print(f"last error:    {snap['last_error']}")
    return 0


def cmd_enable(ctx: Ctx, args) -> int:
    cfg = load_config(ctx)
    cfg["enabled"] = True
    save_config(ctx, cfg)
    nudge(ctx)
    print("enabled")
    return 0


def cmd_disable(ctx: Ctx, args) -> int:
    cfg = load_config(ctx)
    cfg["enabled"] = False
    save_config(ctx, cfg)
    nudge(ctx)
    print("disabled (rigctld will be stopped; supervisor stays up)")
    return 0


def cmd_reload(ctx: Ctx, args) -> int:
    r = daemon_request(ctx, {"cmd": "reload"})
    print("reloaded" if r and r.get("ok") else "supervisor not running")
    return 0 if r else 3


def cmd_restart(ctx: Ctx, args) -> int:
    r = daemon_request(ctx, {"cmd": "restart"})
    print("rigctld restarted" if r and r.get("ok") else "supervisor not running")
    return 0 if r else 3


def cmd_stop(ctx: Ctx, args) -> int:
    r = daemon_request(ctx, {"cmd": "stop"})
    print("supervisor stopping" if r and r.get("ok") else "supervisor not running")
    return 0 if r else 3


def cmd_config(ctx: Ctx, args) -> int:
    cfg = load_config(ctx)
    if args.config_cmd == "path":
        print(ctx.config_path)
        return 0
    if args.config_cmd == "show":
        print(json.dumps(cfg, indent=2, sort_keys=True))
        return 0
    if args.config_cmd == "get":
        try:
            print(get_key(cfg, args.key))
        except KeyError:
            print(f"no such key: {args.key}", file=sys.stderr)
            return 1
        return 0
    if args.config_cmd == "set":
        try:
            value = coerce_value(args.key, args.value)
        except ValueError as e:
            print(f"bad value for {args.key}: {e}", file=sys.stderr)
            return 1
        set_key(cfg, args.key, value)
        save_config(ctx, cfg)
        nudge(ctx)
        print(f"{args.key} = {value!r}")
        return 0
    if args.config_cmd == "unset":
        unset_key(cfg, args.key)
        save_config(ctx, cfg)
        nudge(ctx)
        print(f"unset {args.key}")
        return 0
    return 1


def cmd_devices(ctx: Ctx, args) -> int:
    devs = list_serial_devices()
    if not devs:
        print("no serial devices found")
        return 0
    print(f"{'DEVICE':<16} {'VID:PID':<12} {'SERIAL':<18} PRODUCT")
    for d in devs:
        vidpid = ""
        if d["vid"] is not None and d["pid"] is not None:
            vidpid = f"{d['vid']:04x}:{d['pid']:04x}"
        prod = " / ".join(x for x in (d.get("manufacturer"), d.get("product")) if x)
        print(f"{d['device']:<16} {vidpid:<12} {str(d.get('serial') or ''):<18} {prod}")
    return 0


def cmd_resolve(ctx: Ctx, args) -> int:
    cfg = load_config(ctx)
    device, status = resolve_device(cfg)
    print(f"device: {device or '(none)'}")
    print(f"status: {status}")
    if status == "missing":
        print("  -> configured device/USB match is not currently present")
        return 4
    return 0


def cmd_bind(ctx: Ctx, args) -> int:
    """Capture a device's USB descriptor into config so it auto-resolves later."""
    target = args.device
    match = next((d for d in list_serial_devices() if d["device"] == target), None)
    if match is None:
        print(f"{target} not found among serial devices (run: rigman devices)", file=sys.stderr)
        return 1
    cfg = load_config(ctx)
    cfg["device"] = None  # prefer USB matching over a fixed path
    cfg["usb"] = {
        "vid": match["vid"],
        "pid": match["pid"],
        "serial": match["serial"],
        "manufacturer": None,
        "product": match["product"],
        "location": None,
    }
    save_config(ctx, cfg)
    nudge(ctx)
    vidpid = f"{match['vid']:04x}:{match['pid']:04x}" if match["vid"] is not None else "?"
    print(f"bound to USB {vidpid} serial={match['serial']} (will auto-resolve the port)")
    return 0


def cmd_install_service(ctx: Ctx, args) -> int:
    script = os.path.abspath(sys.argv[0])
    py = sys.executable or "/usr/bin/python3"
    extra = " --system" if ctx.system else ""
    if ctx.system:
        unit_dir = "/etc/systemd/system"
        wanted_by = "multi-user.target"
        user_line = f"User={args.user}\n" if args.user else ""
        reload_after = "systemctl daemon-reload && systemctl enable --now rigman"
    else:
        unit_dir = os.path.join(os.path.expanduser("~/.config/systemd/user"))
        wanted_by = "default.target"
        user_line = ""
        reload_after = "systemctl --user daemon-reload && systemctl --user enable --now rigman"

    unit = f"""[Unit]
Description=rigman - Hamlib rigctld supervisor
After=network.target

[Service]
Type=simple
{user_line}ExecStart={py} {script}{extra} run
ExecReload={py} {script}{extra} reload
Restart=on-failure
RestartSec=3

[Install]
WantedBy={wanted_by}
"""
    os.makedirs(unit_dir, exist_ok=True)
    path = os.path.join(unit_dir, "rigman.service")
    with open(path, "w") as f:
        f.write(unit)
    print(f"wrote {path}")
    print("next:")
    print(f"  {reload_after}")
    return 0


def cmd_service(ctx: Ctx, args) -> int:
    """Thin wrapper over systemctl for the rigman unit."""
    base = ["systemctl"] + ([] if ctx.system else ["--user"])
    rc = subprocess.call(base + [args.action, "rigman"])
    return rc


# ---------------------------------------------------------------------------
# argument parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="rigman",
        description="Supervisor daemon + CLI for Hamlib rigctld.",
    )
    p.add_argument("--system", action="store_true",
                   help="use system paths (/etc/rigman, /run/rigman.sock)")
    p.add_argument("--config", help="override config file path")
    p.add_argument("--socket", help="override control socket path")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("run", help="run the supervisor (systemd ExecStart)")
    sub.add_parser("status", help="show supervisor + rigctld status")
    sub.add_parser("enable", help="enable rigctld (config switch)")
    sub.add_parser("disable", help="stop rigctld but keep the supervisor alive")
    sub.add_parser("reload", help="tell the daemon to re-read config and converge")
    sub.add_parser("restart", help="restart rigctld now")
    sub.add_parser("stop", help="stop the supervisor itself")
    sub.add_parser("devices", help="list serial ports and USB descriptors")
    sub.add_parser("resolve", help="show which device the current config resolves to")

    b = sub.add_parser("bind", help="capture a device's USB descriptor into config")
    b.add_argument("device", help="serial device path, e.g. /dev/ttyUSB0")

    c = sub.add_parser("config", help="manage configuration")
    csub = c.add_subparsers(dest="config_cmd", required=True)
    csub.add_parser("show", help="print full config")
    csub.add_parser("path", help="print config file path")
    g = csub.add_parser("get", help="get one key (dotted, e.g. usb.vid)")
    g.add_argument("key")
    s = csub.add_parser("set", help="set one key (dotted)")
    s.add_argument("key")
    s.add_argument("value")
    u = csub.add_parser("unset", help="remove one key")
    u.add_argument("key")

    isvc = sub.add_parser("install-service", help="write a systemd unit file")
    isvc.add_argument("--user", help="(system mode) run the service as this user")

    svc = sub.add_parser("service", help="systemctl wrapper for the rigman unit")
    svc.add_argument("action", choices=["start", "stop", "restart", "enable",
                                         "disable", "status"])
    return p


HANDLERS = {
    "run": cmd_run,
    "status": cmd_status,
    "enable": cmd_enable,
    "disable": cmd_disable,
    "reload": cmd_reload,
    "restart": cmd_restart,
    "stop": cmd_stop,
    "devices": cmd_devices,
    "resolve": cmd_resolve,
    "bind": cmd_bind,
    "config": cmd_config,
    "install-service": cmd_install_service,
    "service": cmd_service,
}


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    system = args.system or (os.geteuid() == 0 and not args.config)
    ctx = Ctx(system=system, config_path=args.config, sock_path=args.socket)
    return HANDLERS[args.cmd](ctx, args)


if __name__ == "__main__":
    sys.exit(main())