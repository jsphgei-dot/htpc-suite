#!/usr/bin/env python3
# Session start hook: fetches ../htpc-notes and warns Claude when this PC's copy is behind GitHub's
import os
import subprocess
import sys
from pathlib import Path

NOTES = Path(__file__).resolve().parents[3] / "htpc-notes"
FETCH_SECONDS = 15


def git(*args, seconds=10):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    command = ["git", "-C", str(NOTES), *args]
    try:
        run = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=seconds, env=env
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return run.stdout.strip() if run.returncode == 0 else None


def main():
    if not (NOTES / ".git").exists():
        return
    fetched = git("fetch", "--quiet", "origin", seconds=FETCH_SECONDS) is not None
    if not fetched:
        print("The notes in ../htpc-notes couldn't be fetched, so newer rules may exist. Tell the user.")
    behind = git("rev-list", "--count", "HEAD..origin/main")
    if behind is None:
        print("Couldn't tell whether ../htpc-notes is behind origin/main. Check it before beginning work, and tell the user.")
    elif behind != "0":
        changed = git("diff", "--name-only", "HEAD...origin/main") or ""
        print(
            f"../htpc-notes is behind origin/main (commits: {behind}, files: {', '.join(changed.splitlines())}). The rules loaded "
            "in this session may be old. Before beginning work, follow the house rule on checking for newer notes: "
            "pull them, read what changed, and tell the user if the pull is blocked."
        )


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
