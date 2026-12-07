"""The version is written in two places. They must not drift.

    python3 tests/test_version.py

src/quill/__init__.py is the source. The Omarchy bar plugin manifest repeats
it, and the settings header reads it through branding.VERSION. The newest
CHANGELOG.md heading must name the same version.
"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import quill  # noqa: E402
from quill import branding  # noqa: E402

failed = []


def check(label, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}: {label}" + (f"  [{detail}]" if detail and not ok else ""))
    if not ok:
        failed.append(label)


manifest = json.loads((ROOT / "shell-plugin" / "manifest.json").read_text())
check("version looks like x.y.z", re.fullmatch(r"\d+\.\d+\.\d+", quill.__version__) is not None,
      quill.__version__)
check("plugin manifest matches the package", manifest["version"] == quill.__version__,
      f"{manifest['version']} != {quill.__version__}")
check("settings header reads the package version", branding.VERSION == quill.__version__)

changelog = (ROOT / "CHANGELOG.md").read_text()
heading = re.search(r"^## (\d+\.\d+\.\d+)", changelog, re.M)
check("newest CHANGELOG heading names this version",
      heading is not None and heading.group(1) == quill.__version__,
      heading.group(1) if heading else "no heading")

print("\nall good" if not failed else f"\n{len(failed)} failed")
sys.exit(1 if failed else 0)
