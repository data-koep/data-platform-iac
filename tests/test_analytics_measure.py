import json
import sys
from pathlib import Path
from unittest.mock import patch

import measure
import pytest


def test_spill_file_disappears(tmp_path: Path) -> None:
    spill = tmp_path / "spill"
    spill.mkdir()
    (spill / "gone").symlink_to(tmp_path / "absent")
    kept = spill / "remaining"
    kept.write_bytes(b"x" * 8192)
    assert measure.spill_bytes(tmp_path) == kept.stat().st_blocks * 512


def test_runner_reports_child_failure_without_cgroup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("INKASSO_ANALYTICS_ROOT", str(tmp_path))
    monkeypatch.setenv("INKASSO_DUCKDB_MEMORY_LIMIT", "768MB")
    monkeypatch.setattr(sys, "argv", ["measure.py", "dbt"])
    with (
        patch("measure.subprocess.Popen") as start,
        patch.object(Path, "exists", return_value=False),
    ):
        child = start.return_value.__enter__.return_value
        child.poll.return_value = 17
        child.wait.return_value = 17
        assert measure.main() == 17
    result = json.loads(capsys.readouterr().out)
    assert result["exit"] == 17 and result["cgroup_peak_bytes"] is None
