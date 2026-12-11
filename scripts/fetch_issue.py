"""Vollständiges öffentliches GitHub-Issue ohne Login laden."""

import argparse
import json
import re
import subprocess
import sys
from urllib.request import urlopen


def repository() -> str:
    remote = subprocess.run(  # noqa: S603 -- festes Git-Kommando ohne Shell
        ["git", "remote", "get-url", "origin"],  # noqa: S607 -- git aus lokalem PATH
        capture_output=True,
        text=True,
    )
    match = re.fullmatch(
        r"(?:git@github\.com:|https://github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?",
        remote.stdout.strip(),
    )
    return match[1] if match else "data-koep/data-platform-iac"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("number", type=int)
    args = parser.parse_args()
    url = f"https://api.github.com/repos/{repository()}/issues/{args.number}"
    try:
        with urlopen(url, timeout=20) as response:  # noqa: S310 -- fester GitHub-HTTPS-Host
            issue = json.load(response)
        if "pull_request" in issue or not (issue["body"] or "").strip():
            raise ValueError("Pull Request oder leerer Issue-Body")
        labels = ", ".join(label["name"] for label in issue["labels"])
        print(f"#{args.number} {issue['title']} [{issue['state']}]\n{labels}\n{issue['html_url']}")
        print(issue["body"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"Issue-Abruf fehlgeschlagen: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
