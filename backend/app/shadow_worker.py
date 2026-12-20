"""One-shot child. Run with isolated interpreter flags and an empty environment."""

import base64
import json
from pathlib import Path
import sys


def deny_io(event, args):
    if event == "open" or event.startswith(
        ("socket.", "subprocess.", "sqlite3.", "os.", "ctypes.")
    ):
        raise PermissionError("unexpected replay IO")


def main():
    if not (sys.flags.isolated and sys.flags.no_site):
        raise SystemExit(1)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.shadow import Rejected, replay

    # Install after trusted imports, before decoding any request.
    sys.addaudithook(deny_io)
    data, baseline, candidate, mode, minutes = json.load(sys.stdin.buffer)
    try:
        report = replay(
            base64.b64decode(data, validate=True),
            json.dumps(baseline).encode(),
            json.dumps(candidate).encode(),
            mode=mode,
            minutes=minutes,
        )
    except Rejected as exc:
        print(str(exc))
        return 2
    print(json.dumps(report, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
