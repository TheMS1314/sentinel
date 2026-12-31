"""Build a Python 3.10+ zipapp containing only the two reviewed source files."""

from pathlib import Path
import sys
from zipfile import ZipFile

root = Path(__file__).resolve().parents[1] / "backend"
if __name__ == "__main__":
    with ZipFile(sys.argv[1], "x") as bundle:
        for package in ("app", "app/core", "app/ops"):
            bundle.writestr(package + "/__init__.py", "")
        for name in ("app/core/capture_event.py", "app/ops/razorpay_sandbox.py"):
            bundle.write(root / name, name)
        bundle.writestr(
            "__main__.py", "from app.ops.razorpay_sandbox import main\nmain()\n"
        )
