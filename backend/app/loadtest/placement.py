"""Pick distinct reported cores for the two pinned pilot API processes."""

import os
from pathlib import Path


def topology():
    root = Path("/sys/devices/system/cpu")
    result = {}
    for cpu in sorted(os.sched_getaffinity(0)):
        folder = root / f"cpu{cpu}" / "topology"
        result[str(cpu)] = [
            int((folder / field).read_text())
            for field in ("physical_package_id", "core_id")
        ]
    return result


def replicas(mapping):
    if (
        not isinstance(mapping, dict)
        or len(mapping) < 4
        or any(
            not isinstance(k, str)
            or not k.isdecimal()
            or str(int(k)) != k
            or not isinstance(v, list)
            or len(v) != 2
            or any(type(n) is not int or n < 0 for n in v)
            for k, v in mapping.items()
        )
    ):
        raise ValueError("Expected four or more CPUs with known package and core IDs")
    cpus = sorted(map(int, mapping))
    first = cpus[0]
    # Preserve the original mask unless those threads share a core.
    for other in sorted(cpus, key=lambda cpu: cpu != 2):
        if mapping[str(other)] != mapping[str(first)]:
            return first, other
    raise ValueError("Two distinct physical cores are required")


if __name__ == "__main__":
    first, second = replicas(topology())
    print(f"SENTINEL_PILOT_CPU_1={first}")
    print(f"SENTINEL_PILOT_CPU_2={second}")
    print("SENTINEL_PILOT_DISTINCT_CORES=1")
