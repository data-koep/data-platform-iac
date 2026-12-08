# MANAGED BY ANSIBLE
"""Misst je Analytics-Prozess Container-Speicher, Laufzeit und beobachteten DuckDB-Spill."""

import json
import os
import resource
import subprocess
import sys
import time
from pathlib import Path


def spill_bytes(root: Path) -> int:
    total = 0
    for pattern in ("spill/*", "export-staging/*/spill/*"):
        for path in root.glob(pattern):
            try:
                total += path.stat().st_blocks * 512
            except FileNotFoundError:
                continue  # DuckDB hat die temporäre Datei zwischen glob und stat freigegeben.
    return total


def main() -> int:
    commands = {
        "export": [sys.executable, "/opt/analytics/bronze.py"],
        "dbt": [
            "/usr/local/bin/dbt",
            "build",
            "--project-dir",
            "/opt/analytics/dbt",
            "--profiles-dir",
            "/opt/analytics/dbt",
        ],
    }
    phase = sys.argv[1]
    root = Path(os.environ["INKASSO_ANALYTICS_ROOT"])
    started = time.monotonic()
    peak_spill = 0
    with subprocess.Popen(commands[phase]) as child:  # noqa: S603 -- feste interne Befehle
        while child.poll() is None:
            peak_spill = max(peak_spill, spill_bytes(root))
            time.sleep(0.25)
        status = child.wait()
    memory_peak = Path("/sys/fs/cgroup/memory.peak")
    print(
        json.dumps(
            {
                "phase": phase,
                "exit": status,
                "sekunden": round(time.monotonic() - started, 2),
                "memory_limit": os.environ["INKASSO_DUCKDB_MEMORY_LIMIT"],
                "peak_rss_kib": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
                "cgroup_peak_bytes": int(memory_peak.read_text()) if memory_peak.exists() else None,
                "beobachteter_spill_bytes": peak_spill,
            }
        ),
        flush=True,
    )
    return status


if __name__ == "__main__":
    sys.exit(main())
