"""install.sh on a machine that has never seen Quill, then again, then removed.

    python3 tests/test_install.py

The installer runs against a throwaway HOME with stand-ins for every command
that would touch the real system (sudo, systemctl, hyprctl, pacman, curl and
the shell restart). It checks that:

  * a first install works when there is no config.toml yet. The model lookup
    used to fail under `set -eo pipefail` and stop the script before it did
    anything, so a clean install did nothing and printed nothing;
  * a second run changes no file and makes no new backup;
  * the uninstall steps in the README give back the files that the user had
    before, byte for byte, apart from the one blank line the installer added.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FAILED = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}: {label}" + (f"  [{detail}]" if detail and not ok else ""))
    if not ok:
        FAILED.append(label)


BINDINGS = '-- user bindings\no.bind("SUPER + RETURN", "Terminal", "foot")\n'
HYPRLAND = '-- user config\nrequire("default.hypr.omarchy")\n'
SHELL_JSON = {
    "bar": {"layout": {
        "left": [{"id": "omarchy.workspaces"}],
        "center": [{"id": "omarchy.clock"}, {"id": "omarchy.indicators"},
                   {"id": "omarchy.tray"}],
        "right": [],
    }}
}


def readme_uninstall_block() -> str:
    text = (ROOT / "README.md").read_text()
    match = re.search(r"## Uninstall\n(.*?)\n## ", text, re.S)
    return match.group(1) if match else ""


def tree(home: Path) -> dict[str, bytes]:
    found = {}
    for path in sorted(home.rglob("*")):
        if path.is_symlink():
            found[str(path.relative_to(home))] = b"-> " + os.readlink(path).encode()
        elif path.is_file():
            found[str(path.relative_to(home))] = path.read_bytes()
    return found


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="quill-install-"))
    try:
        home, stubs, runtime = work / "home", work / "stubs", work / "run"
        for d in (home / ".config" / "hypr", home / ".config" / "omarchy" / "plugins",
                  home / ".local" / "bin", stubs, runtime):
            d.mkdir(parents=True)
        (home / ".config/hypr/bindings.lua").write_text(BINDINGS)
        (home / ".config/hypr/hyprland.lua").write_text(HYPRLAND)
        shell_json = home / ".config/omarchy/shell.json"
        shell_json.write_text(json.dumps(SHELL_JSON, indent=2, ensure_ascii=False) + "\n")
        calls = work / "calls.log"
        calls.write_text("")
        for name in ("sudo", "systemctl", "hyprctl", "omarchy-restart-shell",
                     "pacman", "curl"):
            stub = stubs / name
            stub.write_text(f'#!/usr/bin/env bash\necho "{name} $*" >> {calls}\nexit 0\n')
            stub.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith("XDG_")}
        env.update(HOME=str(home), XDG_RUNTIME_DIR=str(runtime),
                   PATH=f"{stubs}:{os.environ['PATH']}")

        def install():
            return subprocess.run(["bash", str(ROOT / "install.sh")], env=env,
                                  capture_output=True, text=True, timeout=120)

        before = tree(home)
        first = install()
        check("first install exits 0 with no config.toml", first.returncode == 0,
              first.stderr[-300:] or first.stdout[-300:])
        check("it wrote config.toml", (home / ".config/quill/config.toml").exists())
        check("it linked the command", (home / ".local/bin/quill").is_symlink()
              and Path(os.readlink(home / ".local/bin/quill")) == ROOT / "bin" / "quill")
        check("it linked the bar plugin",
              (home / ".config/omarchy/plugins/quill.writer").is_symlink())
        check("keybindings added once",
              (home / ".config/hypr/bindings.lua").read_text().count("-- >>> quill >>>") == 1)
        check("window rules added once",
              (home / ".config/hypr/hyprland.lua").read_text().count("-- >>> quill >>>") == 1)
        layout = json.loads(shell_json.read_text())["bar"]["layout"]
        ids = [w["id"] for w in layout["center"]]
        check("bar widget sits after the indicators",
              ids == ["omarchy.clock", "omarchy.indicators", "quill.writer", "omarchy.tray"], str(ids))
        text = calls.read_text()
        check("root commands went through the stubs only", "sudo systemctl enable --now ollama.service" in text)

        after_first = tree(home)
        second = install()
        check("second install exits 0", second.returncode == 0, second.stderr[-300:])
        check("second install changes no file and makes no backup", tree(home) == after_first,
              str(set(tree(home)) ^ set(after_first)))

        block = readme_uninstall_block()
        check("README has an Uninstall section with commands", "sed -i" in block and "quill.writer" in block)
        # Keep only what is inside the shell fences.
        fenced = re.findall(r"```bash\n(.*?)```", block, re.S)
        script = "set -euo pipefail\n" + "\n".join(fenced)
        # These talk to the running desktop and to the real keyring.
        script = "\n".join(l for l in script.splitlines()
                           if not l.lstrip().startswith(("hyprctl", "omarchy-restart-shell", "quill logout")))
        gone = subprocess.run(["bash", "-c", script], env=env, capture_output=True,
                              text=True, timeout=60)
        check("the uninstall commands run", gone.returncode == 0, gone.stderr[-300:])
        for rel, original in ((".config/hypr/bindings.lua", BINDINGS),
                              (".config/hypr/hyprland.lua", HYPRLAND)):
            now = (home / rel).read_text()
            check(f"{rel} has no Quill block left", "quill" not in now.lower())
            check(f"{rel} is as it was", now.rstrip("\n") == original.rstrip("\n"))
        check("bar layout is as it was",
              json.loads(shell_json.read_text()) == SHELL_JSON)
        check("command link removed", not (home / ".local/bin/quill").exists()
              and not (home / ".local/bin/quill").is_symlink())
        check("bar plugin link removed",
              not (home / ".config/omarchy/plugins/quill.writer").is_symlink())
        check("config directory removed", not (home / ".config/quill").exists())
        leftovers = {k for k in tree(home) if ".bak." not in k} - set(before)
        check("nothing but backups is left behind", not leftovers, str(leftovers))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("\nall good" if not FAILED else f"\n{len(FAILED)} failed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
