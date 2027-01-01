#!/usr/bin/env python3
# Holds back the first git push to each of the owner's repos in a session once, asking Claude to confirm the rules and hooks.
# The same push again goes through. With --user it stays quiet in sessions whose project has the htpc hooks
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

OWNER = "jsphgei-dot"
PUSH = re.compile(r"\bgit\b(?:\s+-[Cc]\s+(\"[^\"]*\"|'[^']*'|\S+)|\s+-c\s+\S+)*\s+push\b")
CD = re.compile(r"(?:^|[;&|]\s*)(?:cd|Set-Location)\s+(\"[^\"]*\"|'[^']*'|\S+)\s*(?:&&|;)")


def git(repo, *args):
    try:
        run = subprocess.run(["git", "-C", str(repo), *args], check=False, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return run.stdout.strip() if run.returncode == 0 else ""


# A quoted word without its quotes, and a Git Bash path like /c/Users as C:/Users
def unquote(word):
    word = shlex.split(word)[0] if word[:1] in "\"'" else word
    return re.sub(r"^/([A-Za-z])(?=/|$)", r"\1:", word) if os.name == "nt" else word


def main():
    event = json.load(sys.stdin)
    command = (event.get("tool_input") or {}).get("command") or ""
    push = PUSH.search(command)
    if not push:
        return
    project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or ".")
    hooks_here = (project / ".claude" / "hooks" / "rules-review.py").exists()
    if "--user" in sys.argv and hooks_here:
        return
    cd = CD.search(command[: push.start()])
    where = unquote(push.group(1)) if push.group(1) else unquote(cd.group(1)) if cd else event.get("cwd") or "."
    top = git(Path(where).expanduser(), "rev-parse", "--show-toplevel")
    if not top or OWNER not in git(top, "remote", "get-url", "origin"):
        return
    state = Path(tempfile.gettempdir()) / "claude-push-reminder"
    state.mkdir(exist_ok=True)
    seen = state / re.sub(r"[^\w.-]", "_", f"{event.get('session_id', 'none')}-{top}")
    if seen.exists():
        return
    seen.touch()
    found = []
    if hooks_here:
        found.append(f"This session's project is {project}, which has the htpc Claude hooks, so they should be running.")
    else:
        found.append(
            f"This session started in {project}, not the htpc checkout, so the htpc Claude hooks (rules review, long command "
            "block, notes check) are likely not running. Run the rules review by hand before pushing, or tell the owner."
        )
    hooks_path = git(top, "config", "core.hooksPath")
    folder = Path(top, hooks_path) if hooks_path else Path(git(top, "rev-parse", "--absolute-git-dir") or top, "hooks")
    if not (folder / "commit-msg").exists() and not (folder / "pre-push").exists():
        found.append(f"{Path(top).name} has no commit-msg or pre-push hook in {folder}, so check the commit message by hand.")
    reason = (
        f"Before pushing {Path(top).name}, confirm to the owner that you read CLAUDE.md in the htpc checkout and in "
        "../htpc-notes this session (house rules, commit style, comment style) and that the project hooks ran on this "
        "work. " + " ".join(found) + " Then run the same push again; this reminder shows once per repo in a session."
    )
    print(
        json.dumps(
            {
                "hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason},
                "systemMessage": f"Push reminder: confirm CLAUDE.md and the hooks before pushing {Path(top).name}",
            }
        )
    )


try:
    main()
except Exception as error:
    print(json.dumps({"systemMessage": f"The push reminder didn't run: {type(error).__name__}: {str(error)[:200]}"}))
