"""Produce a standalone build context, never upload the operator's checkout."""

import subprocess
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


if __name__ == "__main__":
    requirements = subprocess.check_output(
        ["uv", "export", "--locked", "--only-group", "relay", "--no-header"], cwd=ROOT)
    with ZipFile(sys.argv[1], "x", compression=ZIP_DEFLATED) as bundle:
        bundle.writestr("requirements.txt", requirements)
        bundle.write(ROOT / "LICENSE", "LICENSE")
        for name in ("Dockerfile", "hosted.py"):
            bundle.write(HERE / name, name)
        for name in ("__init__.py", "openclaw/__init__.py", "openclaw/relay.py",
                     "sync/__init__.py", "sync/authorization.py"):
            path = "stock_copilot/" + name
            bundle.write(ROOT / "src" / path, path)
