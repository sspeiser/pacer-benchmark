"""
scripts/telemetry.py
=====================
Harness-agnostic measurement helpers, used by runner.py around every
harness invocation:

- wall-clock timing (start/end timestamps, not just duration)
- host/environment info, for reproducibility across machines
- harness tool version, captured at run time (never assumed)
- git diff stat of what the agent actually touched — a cheap, harness-
  agnostic signal distinct from the static codebase-size metrics in
  measure.py (which measure the whole implementation, not what changed)

These are the "anything else you can think of" metrics beyond raw token
counts: knowing an agent used 50k tokens to touch one file is a very
different result from 50k tokens across twelve files.
"""

from __future__ import annotations

import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from harnesses.base import Harness, RunStats


def host_info() -> dict:
    return {
        "hostname": platform.node(),
        "platform": platform.platform(),
        "python_version": sys.version.split()[0],
        "arch": platform.machine(),
    }


def tool_version(cmd: list[str]) -> str | None:
    """Best-effort `<tool> --version` capture. Returns the first line of
    whichever stream had output, or None if the tool isn't on PATH."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        out = (result.stdout or result.stderr).strip()
        return out.splitlines()[0] if out else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def git_diff_stat(worktree: Path, impl: str, start_point: str) -> dict:
    """
    Files changed / lines added / removed within impl_dir, relative to the
    commit the worktree started from. `start_point` should be whatever
    `runner.py` actually created the worktree from (`baseline` for change 1,
    or the previous change's tag/branch tip for later changes in the same
    run) — diffing against a fixed `baseline` would double-count earlier
    changes' edits for change 2+.
    """
    try:
        result = subprocess.run(
            ["git", "diff", "--shortstat", start_point, "--", impl],
            cwd=worktree, capture_output=True, text=True, timeout=15,
        )
        line = result.stdout.strip()
        files = insertions = deletions = 0
        for part in line.split(","):
            part = part.strip()
            if "file" in part:
                files = int(part.split()[0])
            elif "insertion" in part:
                insertions = int(part.split()[0])
            elif "deletion" in part:
                deletions = int(part.split()[0])
        return {"files_changed": files, "lines_added": insertions, "lines_removed": deletions}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {"files_changed": None, "lines_added": None, "lines_removed": None}


def timed_run(
    harness: Harness,
    impl_dir: Path,
    model: str,
    prompt: str,
    dry_run: bool,
    max_turns: int,
    timeout_s: int | None = None,
    stall_event=None,
    blocked_seconds=None,
) -> RunStats:
    """Wraps harness.run() with wall-clock start/end timestamps. Harnesses
    may report their own duration_s (e.g. from an API-side duration_ms
    field); that's left as-is if present since it's more accurate than our
    wrapper's wall clock (which also includes process spawn overhead) —
    we only fill in what's missing."""
    start = datetime.now(timezone.utc)
    run_kwargs = dict(
        impl_dir=impl_dir, model=model, prompt=prompt,
        dry_run=dry_run, max_turns=max_turns,
    )
    if timeout_s is not None:
        run_kwargs["timeout_s"] = timeout_s
    if stall_event is not None:
        run_kwargs["stall_event"] = stall_event
    if blocked_seconds is not None:
        run_kwargs["blocked_seconds"] = blocked_seconds
    stats = dict(harness.run(**run_kwargs))
    end = datetime.now(timezone.utc)
    stats.setdefault("duration_s", (end - start).total_seconds())
    stats["start_time"] = start.isoformat()
    stats["end_time"] = end.isoformat()
    return stats  # type: ignore[return-value]
