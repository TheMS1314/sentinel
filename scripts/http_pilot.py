"""Spawn-safe launcher. Child clocks must never run the acceptance workload."""

import os
from pathlib import Path
import runpy
import sys


def main():
    if len(sys.argv) != 1:
        raise SystemExit("Usage: python scripts/http_pilot.py")
    if os.getenv("SENTINEL_PILOT_PAIRED") == "1":
        cores = sorted(getattr(os, "sched_getaffinity", lambda _: set())(0))
        if len(cores) < 2:
            raise SystemExit("The paired pilot requires two allowed Linux CPUs")
        # Prefer CPUs outside the actual replica masks.
        replicas = {
            int(os.getenv("SENTINEL_PILOT_CPU_1", "0")),
            int(os.getenv("SENTINEL_PILOT_CPU_2", "2")),
        }
        order = sorted(cores, key=lambda c: (c in replicas, -c))
        os.environ["SENTINEL_LOAD_CLOCK_CPU"] = str(order[0])
        os.environ["SENTINEL_LOAD_BACKUP_CPU"] = str(order[1])
    sys.argv.append("--http-pilot")
    runpy.run_path(str(Path(__file__).with_name("container_acceptance.py")))


if __name__ == "__main__":
    main()
