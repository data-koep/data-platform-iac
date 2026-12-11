"""Lokale Checks mit einem Log pro Schritt und commitgebundener Evidenz."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True, stderr=subprocess.PIPE).strip()


def check_instance() -> None:
    # Die Fixture ändert auch clusterweite Rollen. Gleicher Login wie im Bronze-Test.
    from test_inkasso_pg_integration import _connect

    with _connect("inkasso_admin", "test_password_admin_ci_only") as connection:
        others = connection.execute(
            "SELECT datname FROM pg_database WHERE NOT datistemplate "
            "AND datname NOT IN ('postgres','inkasso_test')"
        ).fetchall()
        if others:
            sys.exit("Analytics benötigt eine isolierte Testinstanz")


def main() -> int:
    start = time.monotonic()
    target = Path(git("rev-parse", "--absolute-git-dir")) / "gate-evidence.json"
    target.unlink(missing_ok=True)
    parser = argparse.ArgumentParser()
    parser.add_argument("--full", action="store_true")
    parser.add_argument(
        "--analytics", action="store_true", help="Nur isoliertes Test-PG (TRUNCATE)"
    )
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--metrics-file", type=Path)
    args = parser.parse_args()
    metrics = json.loads(args.metrics_file.read_text()) if args.metrics_file else {}
    if not isinstance(metrics, dict):
        parser.error("Metriken müssen ein JSON-Objekt sein")
    json.dumps(metrics, allow_nan=False)
    os.chdir(git("rev-parse", "--show-toplevel"))

    def refs() -> tuple[str, str, str]:
        return (
            git("rev-parse", "HEAD"),
            git("merge-base", args.base, "HEAD"),
            git("branch", "--show-current"),
        )

    head, base, branch = refs()
    clean = not git("status", "--porcelain")
    steps: list[str] = []

    def run(name: str, *cmd: str) -> None:
        with tempfile.NamedTemporaryFile(prefix="gate-", suffix=".log", delete=False) as log:
            result = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT)
        path = Path(log.name)
        if result.returncode:
            print(f"✗ {name} – Log: {path}", file=sys.stderr)
            print("\n".join(path.read_text(errors="replace").splitlines()[-40:]), file=sys.stderr)
            raise SystemExit(result.returncode)
        path.unlink()
        if name not in steps:
            steps.append(name)

    uv = ("uv", "run", "--locked")
    run("ruff", *uv, "ruff", "check")
    run("ruff", *uv, "ruff", "format", "--check")
    run("mypy", *uv, "mypy", "scripts", "tests", "stacks")
    run("pytest", *uv, "pytest", "-m", "not pg_integration")
    tools = Path(os.getenv("ANALYTICS_VENV", ".venv/analytics")).resolve() / "bin"
    if args.analytics:
        if (
            os.getenv("PG_TEST_DB") != "inkasso_test"
            or os.getenv("PG_TEST_HOST", "127.0.0.1") != "127.0.0.1"
        ):
            parser.error("--analytics benötigt PG_TEST_DB=inkasso_test auf 127.0.0.1 (TRUNCATE)")
        analytics = (
            "env",
            "PGHOSTADDR=127.0.0.1",
            "PG_TEST_HOST=127.0.0.1",
            "INKASSO_PG_DB=inkasso_test",
            "PYTHONPATH=tests:scripts/ci",
            f"PATH={tools}:{os.environ['PATH']}",
            str(tools / "python"),
        )
        run("analytics-pg", *analytics, "-c", "from gate import check_instance; check_instance()")
        run("analytics", *analytics, "-m", "pytest", "stacks/analytics")
    if args.full:
        run("yamllint", *uv, "yamllint", "-c", ".yamllint.yml", ".")
        if shutil.which("shellcheck"):
            run("shellcheck", "shellcheck", *git("ls-files", "*.sh").splitlines())
        os.environ["ANSIBLE_CONFIG"] = str(Path.cwd() / "ansible/ansible.cfg")
        run("ansible-lint", *uv, "ansible-lint", "ansible/")
        if (tools / "sqlfluff").is_file():
            with tempfile.TemporaryDirectory() as root:
                run(
                    "sqlfluff",
                    "env",
                    f"INKASSO_ANALYTICS_ROOT={root}",
                    str(tools / "sqlfluff"),
                    "lint",
                    "dbt/models",
                    "dbt/tests",
                    "dbt/macros",
                )
    lines = sum(
        int(n)
        for row in git("diff", "--numstat", base, head).splitlines()
        for n in row.split("\t")[:2]
        if n.isdigit()
    )
    clean = clean and not git("status", "--porcelain")
    if refs() != (head, base, branch):
        parser.error("Git-Refs während Gate-Lauf geändert")
    duration = round(time.monotonic() - start, 1)
    target.write_text(
        json.dumps(
            dict(
                head_sha=head,
                merge_base_sha=base,
                branch=branch,
                clean_tree=clean,
                passed=True,
                duration_s=duration,
                steps=steps,
                diff_lines=lines,
                metrics=metrics,
                timestamp_utc=datetime.now(UTC).isoformat(),
            ),
            indent=2,
        )
    )
    print(f"✓ {' | '.join(steps)} ({duration:.1f}s)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"✗ Gate – {error}")
