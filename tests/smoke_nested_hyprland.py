"""Desktop smoke test: the real Quill, a real Hyprland, disposable text.

    python3 tests/smoke_nested_hyprland.py [--park] [--only NAME ...]

Starts a second Hyprland inside the running desktop (the same compositor the
Hyprland dispatch layer and key injection run on) with its own Wayland socket,
its own clipboard, its own D-Bus and its own runtime directory. Nothing in the
host session is read, focused or typed into, and the host clipboard is never
touched. Notifications are caught by a stub `notify-send`.

A local mock answers for the model, so the test makes no paid or network call.
It drives the real `bin/quill` with GTK text fields and a terminal as targets
and checks what landed in them, what the clipboard held afterwards and what was
left on disk.

What this does not cover: a real mouse drag-selection (the editor selects with
Ctrl+A, which does set PRIMARY; the terminal case plants PRIMARY with wl-copy),
and the host session's own bindings. Those stay manual acceptance.

--park moves the nested window to a hidden special workspace of the host so it
does not cover the screen. It needs the host's HYPRLAND_INSTANCE_SIGNATURE.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
QUILL = ROOT / "bin" / "quill"
MOCK = ROOT / "tests" / "mock_ollama.py"
HARNESS = ROOT / "tests" / "paste_harness.py"

# The mock model's reply, after Quill's sanitiser has stripped the reasoning
# block, the chat preamble and the wrapping quotes.
EXPECTED = (
    "I'm reviewing the subtitle translation workflow, but Manager shows a "
    "different status after I sign in. Do I need Manager access to help me "
    "get the rest? I want you to focus on the assignment. I will be back to "
    "you about subtitles in Chinese later, once quality in English is "
    "resolved."
)
SENTINEL = "SENTINEL clipboard text"
SOURCE = "I has a txet with erors"
PORT = 11499
COUNTING_PORT = 11498

# One-pixel PNG, so the image clipboard case has a real image/png offer.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415478da63fcffff3f0300050001a5f645400000000049454e44ae426082")

STUB_NOTIFY = """#!/usr/bin/env bash
echo "notify-send $*" >> "$QUILL_SMOKE_LOG"
for a in "$@"; do [[ "$a" == "-p" ]] && { echo 4242; break; }; done
exit 0
"""
STUB_GDBUS = """#!/usr/bin/env bash
echo "gdbus $*" >> "$QUILL_SMOKE_LOG"
"""

HYPR_CONF = """\
hl.monitor({ output = "", mode = "1280x800@60", position = "0x0", scale = 1 })
hl.config({
  general = { gaps_in = 0, gaps_out = 0, border_size = 1, layout = "dwindle" },
  misc = { disable_hyprland_logo = true, disable_splash_rendering = true },
})
-- The tag rule Omarchy ships in default/hypr/apps/terminals.lua.
hl.window_rule({
  match = { class = "(Alacritty|kitty|com.mitchellh.ghostty|foot|org\\\\.codeberg\\\\.dnkl\\\\.foot)" },
  tag = "+terminal",
})
"""

FOOT_INI = """\
[main]
term=xterm-256color
[key-bindings]
clipboard-copy=Control+Insert Control+Shift+c XF86Copy
primary-paste=none
clipboard-paste=Shift+Insert Control+Shift+v XF86Paste
"""

RAW_READER = """\
import os, sys, tty
tty.setraw(0)
out = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
while True:
    data = os.read(0, 4096)
    if not data:
        break
    os.write(out, data)
"""


class CountingModel(ThreadingHTTPServer):
    """A model whose n-th answer says so, so a stale answer is visible.

    Each answer streams twelve words, 0.25 s apart.
    """

    daemon_threads = True

    def __init__(self, port: int):
        self.requests = 0
        self.lock = threading.Lock()
        super().__init__(("127.0.0.1", port), self.handler())

    def handler(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                body = json.dumps({"models": [{"name": "gemma4:12b-it-qat",
                                               "size": 1}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                with outer.lock:
                    outer.requests += 1
                    n = outer.requests
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                try:
                    words = [f"ANSWER-{n}"] + [f"word{i}" for i in range(11)]
                    for i, word in enumerate(words):
                        part = word + (" " if i < len(words) - 1 else "")
                        self.wfile.write((json.dumps(
                            {"message": {"role": "assistant", "content": part},
                             "done": False}) + "\n").encode())
                        self.wfile.flush()
                        time.sleep(0.25)
                    self.wfile.write((json.dumps(
                        {"message": {"content": ""}, "done": True}) + "\n").encode())
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass

        return Handler


def counting_answer(n: int) -> str:
    return f"ANSWER-{n} " + " ".join(f"word{i}" for i in range(11))


class Smoke:
    def __init__(self, work: Path, park: bool):
        self.work = work
        self.park = park
        self.run_dir = work / "run"
        self.cfg_dir = work / "cfg"
        self.stubs = work / "stubs"
        self.log = work / "notify.log"
        self.procs: list[subprocess.Popen] = []
        self.results: list[tuple[str, str, str]] = []
        self.host_env = dict(os.environ)
        self.compositor_pid: int | None = None
        # Whatever the user had focused before the nested window appeared.
        self.host_focus = self._host_active() if park else None

    def _host_active(self) -> str | None:
        try:
            out = subprocess.run(["hyprctl", "activewindow", "-j"],
                                 capture_output=True, text=True, timeout=5,
                                 env=self.host_env).stdout
            return json.loads(out or "{}").get("address")
        except (subprocess.SubprocessError, OSError, json.JSONDecodeError):
            return None

    def _return_host_focus(self) -> None:
        """Give the host window back its focus, if the nested one took it."""
        if not self.host_focus or self._host_active() == self.host_focus:
            return
        subprocess.run(["hyprctl", "dispatch",
                        f'hl.dsp.focus({{ window = "address:{self.host_focus}" }})'],
                       capture_output=True, env=self.host_env)

    # -- session ------------------------------------------------------------
    def start(self) -> None:
        for d in (self.run_dir, self.cfg_dir, self.stubs):
            d.mkdir(parents=True, exist_ok=True)
        self.run_dir.chmod(0o700)
        (self.stubs / "notify-send").write_text(STUB_NOTIFY)
        (self.stubs / "gdbus").write_text(STUB_GDBUS)
        for stub in self.stubs.iterdir():
            stub.chmod(0o755)
        (self.work / "hyprland.lua").write_text(HYPR_CONF)
        (self.cfg_dir / "foot").mkdir(exist_ok=True)
        (self.cfg_dir / "foot" / "foot.ini").write_text(FOOT_INI)
        (self.work / "rawcat.py").write_text(RAW_READER)
        self.log.write_text("")

        host = self.host_env.get("WAYLAND_DISPLAY", "wayland-0")
        if not host.startswith("/"):
            host = str(Path(self.host_env["XDG_RUNTIME_DIR"]) / host)
        env = {k: v for k, v in self.host_env.items()
               if k not in ("HYPRLAND_INSTANCE_SIGNATURE", "DISPLAY")}
        env.update(XDG_RUNTIME_DIR=str(self.run_dir), WAYLAND_DISPLAY=host,
                   XDG_CONFIG_HOME=str(self.cfg_dir))
        self.hypr = subprocess.Popen(
            ["dbus-run-session", "--", "Hyprland", "-c",
             str(self.work / "hyprland.lua")],
            env=env, stdout=(self.work / "hypr.log").open("w"),
            stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            sigs = list((self.run_dir / "hypr").glob("*")) \
                if (self.run_dir / "hypr").exists() else []
            if sigs and (self.run_dir / "wayland-1").exists():
                break
            time.sleep(0.2)
        else:
            raise SystemExit("nested Hyprland did not start; see hypr.log")
        self.sig = sigs[0].name
        time.sleep(1.5)
        bus = ""
        for _ in range(20):
            try:
                children = subprocess.run(
                    ["pgrep", "-f", f"^Hyprland -c {self.work}/hyprland.lua"],
                    capture_output=True, text=True).stdout.split()
                environ = Path(f"/proc/{children[0]}/environ").read_bytes()
                self.compositor_pid = int(children[0])
                for item in environ.split(b"\0"):
                    if item.startswith(b"DBUS_SESSION_BUS_ADDRESS="):
                        bus = item.split(b"=", 1)[1].decode()
                break
            except (IndexError, OSError):
                time.sleep(0.2)
        self.env = {k: v for k, v in self.host_env.items() if k != "DISPLAY"}
        self.env.update(
            XDG_RUNTIME_DIR=str(self.run_dir), WAYLAND_DISPLAY="wayland-1",
            HYPRLAND_INSTANCE_SIGNATURE=self.sig, XDG_CONFIG_HOME=str(self.cfg_dir),
            DBUS_SESSION_BUS_ADDRESS=bus, QUILL_SMOKE_LOG=str(self.log),
            PATH=f"{self.stubs}:{self.host_env.get('PATH', '')}")
        if self.park:
            self._park()
        self.mock = self.spawn([sys.executable, str(MOCK), str(PORT)])
        self.counting = CountingModel(COUNTING_PORT)
        threading.Thread(target=self.counting.serve_forever, daemon=True).start()
        time.sleep(0.8)

    def _park(self) -> None:
        clients = json.loads(subprocess.run(
            ["hyprctl", "clients", "-j"], capture_output=True, text=True,
            env=self.host_env).stdout or "[]")
        for client in clients:
            if (self.compositor_pid is not None
                    and client.get("class") == "aquamarine"
                    and client.get("pid") == self.compositor_pid):
                subprocess.run(["hyprctl", "dispatch",
                                'hl.dsp.window.move({ workspace = '
                                '"special:quillsmoke", follow = false, window = '
                                f'"address:{client["address"]}" }})'],
                               capture_output=True, env=self.host_env)
        self._return_host_focus()

    def stop(self) -> None:
        if getattr(self, "counting", None):
            self.counting.shutdown()
            self.counting.server_close()
        for proc in reversed(self.procs):
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
        try:
            os.killpg(self.hypr.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        time.sleep(0.5)
        self._return_host_focus()

    def spawn(self, cmd, **kw) -> subprocess.Popen:
        env = dict(kw.pop("env", None) or self.env)
        proc = subprocess.Popen(cmd, env=env, start_new_session=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, **kw)
        self.procs.append(proc)
        return proc

    # -- desktop helpers ----------------------------------------------------
    def hc(self, *args: str) -> str:
        return subprocess.run(["hyprctl", *args], capture_output=True, text=True,
                              env=self.env, timeout=10).stdout

    def clients(self) -> list[dict]:
        return json.loads(self.hc("clients", "-j") or "[]")

    def active(self) -> str:
        try:
            return json.loads(self.hc("activewindow", "-j")).get("address", "")
        except json.JSONDecodeError:
            return ""

    def focus(self, addr: str) -> None:
        self.hc("dispatch", f'hl.dsp.focus({{ window = "address:{addr}" }})')
        for _ in range(20):
            if self.active() == addr:
                return
            time.sleep(0.1)
        raise AssertionError(f"could not focus {addr}")

    def close(self, addr: str) -> None:
        self.hc("dispatch", f'hl.dsp.window.close({{ window = "address:{addr}" }})')

    def chord(self, mods: str, key: str) -> None:
        for state in ("down", "up"):
            self.hc("dispatch", 'hl.dsp.send_key_state({ mods = "%s", key = "%s", '
                    'state = "%s" })' % (mods, key, state))
            time.sleep(0.05)

    def layers(self) -> list[dict]:
        found = []
        data = json.loads(self.hc("layers", "-j") or "{}")
        for mon in data.values():
            for level in mon.get("levels", {}).values():
                found.extend(level)
        return found

    def wait_layer(self, present: bool, timeout: float = 8.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            # Hyprland can retain destroyed layers in IPC output. getPID() is
            # -1 once the Wayland surface/client is gone; that is not an open
            # Quill popup.
            if any(l.get("namespace") == "quill" and l.get("pid", -1) > 0
                   for l in self.layers()) == present:
                if present:
                    # The surface maps before it owns the keyboard. A person
                    # cannot type that fast; a key injected now would reach
                    # the window underneath.
                    time.sleep(0.8)
                return True
            time.sleep(0.1)
        return False

    # -- clipboard ----------------------------------------------------------
    def wl(self, *args: str, data: bytes | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(args, input=data, capture_output=True,
                              env=self.env, timeout=10)

    def copy(self, *args: str, data: bytes | None = None) -> None:
        """wl-copy forks to serve the offer; do not wait on its pipes."""
        subprocess.run(["wl-copy", *args], input=data, env=self.env, timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.15)

    def clip_set(self, text: str) -> None:
        self.copy("--", text)

    def clip_clear(self) -> None:
        self.copy("--clear")

    def clip_image(self) -> None:
        self.copy("--type", "image/png", data=PNG)

    def clip_types(self) -> list[str]:
        res = self.wl("wl-paste", "--list-types")
        return res.stdout.decode().split() if res.returncode == 0 else []

    def clip_text(self) -> str | None:
        if not any(t.startswith("text/") for t in self.clip_types()):
            return None
        return self.wl("wl-paste", "--no-newline").stdout.decode()

    def primary_set(self, text: str) -> None:
        self.copy("--primary", "--", text)

    def primary_clear(self) -> None:
        self.copy("--primary", "--clear")

    # -- targets ------------------------------------------------------------
    def harness(self, ident: str, text: str = SOURCE) -> tuple[str, Path]:
        env = dict(self.env, QUILL_HARNESS_ID=ident,
                   QUILL_HARNESS_DIR=str(self.work))
        addr_file = self.work / f"quill_harness{ident}.addr"
        # A leftover from an earlier scenario would name a closed window.
        for stale in (addr_file, self.work / f"quill_harness{ident}.txt"):
            stale.unlink(missing_ok=True)
        self.spawn([sys.executable, str(HARNESS), text], env=env)
        for _ in range(60):
            if addr_file.exists() and addr_file.read_text().strip():
                break
            time.sleep(0.2)
        else:
            raise AssertionError("harness did not appear")
        out = self.work / f"quill_harness{ident}.txt"
        for _ in range(30):
            if out.exists() and out.read_text() == text:
                break
            time.sleep(0.2)
        return addr_file.read_text().strip(), out

    def terminal(self) -> tuple[str, Path]:
        out = self.work / "terminal.out"
        before = {c["address"] for c in self.clients()}
        self.spawn(["foot", "-e", sys.executable, str(self.work / "rawcat.py"),
                    str(out)])
        for _ in range(60):
            new = [c for c in self.clients() if c["address"] not in before]
            if new:
                return new[0]["address"], out
            time.sleep(0.2)
        raise AssertionError("terminal did not appear")

    def reset_targets(self) -> None:
        for client in self.clients():
            self.close(client["address"])
        time.sleep(0.5)
        for proc in self.procs:
            if proc.poll() is None and proc is not self.mock:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
        self.procs = [self.mock]
        for item in (self.run_dir / "quill").glob("draft-*.txt"):
            item.unlink()
        self.log.write_text("")

    def select_all(self, addr: str) -> None:
        self.focus(addr)
        time.sleep(0.2)
        self.chord("CTRL", "A")
        time.sleep(0.4)

    # -- quill --------------------------------------------------------------
    def config(self, **over) -> Path:
        port = over.pop("port", PORT)
        cfg = {"provider": '"ollama"', "model": '"gemma4:12b-it-qat"',
               "host": f'"http://127.0.0.1:{port}"', "restore_clipboard": "true",
               "auto_replace": "true", "request_timeout": "30.0"}
        cfg.update({k: str(v).lower() if isinstance(v, bool) else v
                    for k, v in over.items()})
        path = self.work / "quill.toml"
        path.write_text("\n".join(f"{k} = {v}" for k, v in cfg.items()) + "\n")
        return path

    def quill(self, *args: str, **cfg) -> subprocess.Popen:
        return self.spawn([str(QUILL), "--config", str(self.config(**cfg)), *args])

    def drafts(self) -> list[Path]:
        return sorted((self.run_dir / "quill").glob("draft-*.txt"))

    def notes(self) -> str:
        return self.log.read_text()

    def state(self) -> str:
        try:
            return json.loads((self.run_dir / "quill" / "state.json").read_text())["state"]
        except (OSError, ValueError, KeyError):
            return "missing"

    @staticmethod
    def text(path: Path) -> str:
        try:
            return path.read_text()
        except OSError:
            return ""

    # -- reporting ----------------------------------------------------------
    def check(self, scenario: str, label: str, ok: bool, detail: str = "") -> None:
        self.results.append((scenario, "PASS" if ok else "FAIL", f"{label} {detail}".strip()))
        print(f"  {'PASS' if ok else 'FAIL'}: {label}"
              f"{'  [' + detail + ']' if detail and not ok else ''}", flush=True)


def finish(proc: subprocess.Popen, timeout: float = 25.0) -> int | None:
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return None


# -- scenarios -----------------------------------------------------------------

def editor_replaces(s: Smoke) -> None:
    """Normal editor, auto-replace through the invisible-mode command."""
    addr, out = s.harness("A")
    s.clip_set(SENTINEL)
    s.select_all(addr)
    rc = finish(s.quill("run", "fix"))
    time.sleep(0.8)
    s.check("editor", "exit code 0", rc == 0, f"rc={rc}")
    s.check("editor", "selection replaced with the result", s.text(out) == EXPECTED, repr(s.text(out)))
    s.check("editor", "clipboard restored", s.clip_text() == SENTINEL, repr(s.clip_text()))
    s.check("editor", "no draft left behind", not s.drafts())
    s.check("editor", "bar state back to idle", s.state() == "idle", s.state())


def terminal_replaces(s: Smoke) -> None:
    """A tagged terminal gets Shift+Insert, not Ctrl+V."""
    addr, out = s.terminal()
    s.focus(addr)
    tags = [c["tags"] for c in s.clients() if c["address"] == addr][0]
    s.check("terminal", "window carries the terminal tag", any(t.rstrip("*") == "terminal" for t in tags), str(tags))
    s.clip_set(SENTINEL)
    s.primary_set("some txet in a terminal")
    rc = finish(s.quill("run", "fix"))
    time.sleep(0.8)
    s.check("terminal", "exit code 0", rc == 0, f"rc={rc}")
    s.check("terminal", "result reached the terminal", s.text(out) == EXPECTED, repr(s.text(out)))
    s.check("terminal", "clipboard restored", s.clip_text() == SENTINEL, repr(s.clip_text()))


def target_unfocused(s: Smoke) -> None:
    """Another window takes focus while the model works."""
    a, out_a = s.harness("A")
    b, out_b = s.harness("B", "bystander text")
    s.clip_set(SENTINEL)
    s.select_all(a)
    proc = s.quill("run", "fix")
    time.sleep(0.8)
    s.focus(b)
    rc = finish(proc)
    time.sleep(0.8)
    s.check("target-unfocused", "exit code 0", rc == 0, f"rc={rc}")
    s.check("target-unfocused", "result went to the original window", s.text(out_a) == EXPECTED, repr(s.text(out_a)))
    s.check("target-unfocused", "the other window is untouched", s.text(out_b) == "bystander text", repr(s.text(out_b)))
    s.check("target-unfocused", "clipboard restored", s.clip_text() == SENTINEL, repr(s.clip_text()))


def target_closed(s: Smoke) -> None:
    """The window is closed while the model works: nothing may be pasted."""
    a, out_a = s.harness("A")
    b, out_b = s.harness("B", "bystander text")
    s.clip_set(SENTINEL)
    s.select_all(a)
    proc = s.quill("run", "fix")
    time.sleep(0.8)
    s.close(a)
    time.sleep(0.4)
    s.focus(b)
    rc = finish(proc)
    time.sleep(0.8)
    s.check("target-closed", "exit code 1", rc == 1, f"rc={rc}")
    s.check("target-closed", "the other window is untouched", s.text(out_b) == "bystander text", repr(s.text(out_b)))
    s.check("target-closed", "clipboard untouched", s.clip_text() == SENTINEL, repr(s.clip_text()))
    drafts = s.drafts()
    s.check("target-closed", "result kept in a draft", len(drafts) == 1 and drafts[0].read_text() == EXPECTED)
    s.check("target-closed", "user told it was not replaced", "not replaced" in s.notes())


def clipboard_empty(s: Smoke) -> None:
    """Nothing is copied: there is nothing to lose, so the edit must work."""
    addr, out = s.harness("A")
    s.clip_clear()
    s.select_all(addr)
    s.check("clipboard-empty", "clipboard is empty", s.clip_types() == [])
    rc = finish(s.quill("run", "fix"))
    time.sleep(0.8)
    s.check("clipboard-empty", "exit code 0", rc == 0, f"rc={rc}")
    s.check("clipboard-empty", "selection replaced", s.text(out) == EXPECTED, repr(s.text(out)))
    s.check("clipboard-empty", "clipboard left empty again", s.clip_types() == [], str(s.clip_types()))


def clipboard_image(s: Smoke) -> None:
    """An image cannot be restored, so Quill must refuse and keep the image."""
    addr, out = s.harness("A")
    s.clip_image()
    s.select_all(addr)
    s.check("clipboard-image", "clipboard holds an image", "image/png" in s.clip_types(), str(s.clip_types()))
    rc = finish(s.quill("run", "fix"))
    time.sleep(0.8)
    s.check("clipboard-image", "exit code 1", rc == 1, f"rc={rc}")
    s.check("clipboard-image", "text field untouched", s.text(out) == SOURCE, repr(s.text(out)))
    s.check("clipboard-image", "image still on the clipboard", "image/png" in s.clip_types(), str(s.clip_types()))
    drafts = s.drafts()
    s.check("clipboard-image", "result kept in a draft", len(drafts) == 1 and drafts[0].read_text() == EXPECTED)


def popup_review(s: Smoke) -> None:
    """Popup with auto-replace off: stream, review, Return replaces."""
    addr, out = s.harness("A")
    s.clip_set(SENTINEL)
    s.select_all(addr)
    proc = s.quill("menu", auto_replace=False)
    s.check("popup-review", "popup opened as a layer surface", s.wait_layer(True))
    s.chord("", "1")
    time.sleep(4.0)
    s.check("popup-review", "waits for review, nothing pasted yet", proc.poll() is None and s.text(out) == SOURCE, repr(s.text(out)))
    s.chord("", "Return")
    rc = finish(proc)
    time.sleep(0.8)
    s.check("popup-review", "exit code 0", rc == 0, f"rc={rc}")
    s.check("popup-review", "selection replaced", s.text(out) == EXPECTED, repr(s.text(out)))
    s.check("popup-review", "clipboard restored", s.clip_text() == SENTINEL, repr(s.clip_text()))
    s.check("popup-review", "popup closed", s.wait_layer(False, 2))


def popup_auto_replace(s: Smoke) -> None:
    """Popup with auto-replace on: choosing the edit is the last step."""
    addr, out = s.harness("A")
    s.clip_set(SENTINEL)
    s.select_all(addr)
    proc = s.quill("menu", auto_replace=True)
    s.check("popup-auto-replace", "popup opened as a layer surface", s.wait_layer(True))
    s.chord("", "1")
    rc = finish(proc)
    time.sleep(0.8)
    s.check("popup-auto-replace", "exit code 0", rc == 0, f"rc={rc}")
    s.check("popup-auto-replace", "selection replaced", s.text(out) == EXPECTED, repr(s.text(out)))
    s.check("popup-auto-replace", "clipboard restored", s.clip_text() == SENTINEL, repr(s.clip_text()))


def popup_escape_mid_stream(s: Smoke) -> None:
    """Escape while the model streams: back to the menu, then close. No paste."""
    addr, out = s.harness("A")
    s.clip_set(SENTINEL)
    s.select_all(addr)
    proc = s.quill("menu", auto_replace=True)
    s.check("popup-escape", "popup opened", s.wait_layer(True))
    s.chord("", "1")
    time.sleep(0.8)
    s.check("popup-escape", "bar shows working", s.state() == "working", s.state())
    s.chord("", "Escape")
    time.sleep(3.2)  # long enough for the cancelled request to finish
    s.check("popup-escape", "still open on the menu, nothing pasted", proc.poll() is None and s.text(out) == SOURCE, repr(s.text(out)))
    s.check("popup-escape", "bar back to idle", s.state() == "idle", s.state())
    s.chord("", "Escape")
    rc = finish(proc, 8)
    time.sleep(0.5)
    s.check("popup-escape", "exit code 0", rc == 0, f"rc={rc}")
    s.check("popup-escape", "text field untouched", s.text(out) == SOURCE, repr(s.text(out)))
    s.check("popup-escape", "clipboard untouched", s.clip_text() == SENTINEL, repr(s.clip_text()))


def popup_return_mid_stream(s: Smoke) -> None:
    """Return before the answer is complete must not paste a partial answer."""
    addr, out = s.harness("A")
    s.clip_set(SENTINEL)
    s.select_all(addr)
    proc = s.quill("menu", auto_replace=False)
    s.check("popup-return-early", "popup opened", s.wait_layer(True))
    s.chord("", "1")
    time.sleep(0.9)
    s.chord("", "Return")
    time.sleep(3.5)
    s.check("popup-return-early", "no partial text pasted", s.text(out) == SOURCE, repr(s.text(out)))
    if proc.poll() is None:
        s.chord("", "Escape")
        s.chord("", "Escape")
        finish(proc, 8)


def popup_retry_mid_stream(s: Smoke) -> None:
    """Retry twice, the second time mid-stream: only the last answer lands."""
    s.counting.requests = 0
    addr, out = s.harness("A")
    s.clip_set(SENTINEL)
    s.select_all(addr)
    proc = s.quill("menu", auto_replace=False, port=COUNTING_PORT)
    s.check("popup-retry", "popup opened", s.wait_layer(True))
    s.chord("", "1")
    time.sleep(4.5)  # answer 1 completes, focus moves to Replace
    s.check("popup-retry", "first answer completed", s.counting.requests == 1 and s.state() == "idle", f"requests={s.counting.requests} state={s.state()}")
    s.chord("SHIFT", "Tab")
    s.chord("SHIFT", "Tab")  # Replace -> Copy -> Retry
    s.chord("", "Return")
    time.sleep(1.0)
    s.check("popup-retry", "retry started a second request", s.counting.requests == 2, f"requests={s.counting.requests}")
    s.chord("", "Return")  # Retry again, while answer 2 is streaming
    time.sleep(1.0)
    s.check("popup-retry", "mid-stream retry started a third request", s.counting.requests == 3, f"requests={s.counting.requests}")
    time.sleep(4.5)  # answer 3 completes
    s.check("popup-retry", "nothing pasted before review", s.text(out) == SOURCE, repr(s.text(out)))
    s.chord("", "Return")  # focus is back on Replace
    rc = finish(proc, 10)
    time.sleep(0.8)
    s.check("popup-retry", "exit code 0", rc == 0, f"rc={rc}")
    s.check("popup-retry", "only the last answer landed", s.text(out) == counting_answer(3), repr(s.text(out)))
    s.check("popup-retry", "clipboard restored", s.clip_text() == SENTINEL, repr(s.clip_text()))
    s.check("popup-retry", "bar back to idle", s.state() == "idle", s.state())


SCENARIOS = [editor_replaces, terminal_replaces,
             target_unfocused, target_closed, clipboard_empty, clipboard_image,
             popup_review, popup_auto_replace, popup_escape_mid_stream,
             popup_return_mid_stream, popup_retry_mid_stream]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--park", action="store_true",
                        help="hide the nested compositor window on the host")
    parser.add_argument("--only", nargs="*", help="scenario function names")
    parser.add_argument("--keep", action="store_true", help="keep the work dir")
    parser.add_argument("--json", help="write results to this file")
    args = parser.parse_args()

    if not (os.environ.get("WAYLAND_DISPLAY") and os.environ.get("XDG_RUNTIME_DIR")):
        print("needs a running Wayland session to nest in", file=sys.stderr)
        return 2
    work = Path(tempfile.mkdtemp(prefix="quill-smoke-"))
    smoke = Smoke(work, args.park)
    try:
        smoke.start()
        for scenario in SCENARIOS:
            if args.only and scenario.__name__ not in args.only:
                continue
            print(f"{scenario.__name__}: {scenario.__doc__.strip().splitlines()[0]}", flush=True)
            smoke.reset_targets()
            try:
                scenario(smoke)
            except AssertionError as exc:
                smoke.check(scenario.__name__, "scenario ran", False, str(exc))
    finally:
        smoke.stop()
        if args.json:
            Path(args.json).write_text(json.dumps(smoke.results, indent=2))
        if args.keep:
            print(f"work dir kept: {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)
    failed = [r for r in smoke.results if r[1] == "FAIL"]
    print(f"\n{len(smoke.results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
