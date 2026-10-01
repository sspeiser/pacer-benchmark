#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "pyyaml",
# ]
# ///
"""
scripts/runner.py
==================
Automates one experiment run: isolate -> seed -> run agent -> test -> measure -> archive.

The harness adapters live in scripts/harnesses/ (claude-code and pi are the
ones the campaign used; opencode is kept for the rows it produced). Each
module's docstring states how its token accounting was verified. Everything
else (worktree creation and chaining, seeding, e2e invocation, metrics,
telemetry, git archival) runs against the sibling-repository layout below.

Usage
-----
  python3 scripts/runner.py \\
    --impl pacer-go \\
    --harness claude-code \\
    --model claude-opus \\
    --mode spec \\
    --spec 001 \\
    --param reasoning_effort=high \\
    --dry-run          # print plan without executing

A run is identified by the SPEC it implements (see scripts/specs.yaml), not by
an integer change id — the spec directory in pacer-specifications is the identity of a
change. Parameters a git ref can't carry (quantization, reasoning effort,
temperature, ...) are recorded per-run via --param rather than encoded in the
branch/tag name; see run_experiment()'s `run_id` comment.

Layout assumed (override with --arch-root / --specs-root)
-----------------------------------------------------------
  some-parent-dir/
  ├── pacer-architectures/   # implementations + `baseline` tag live here
  ├── pacer-specifications/                # specs/ + playwright/ live here
  └── pacer-experiments/      # this repo (scripts/, logs/, results/)

Dependencies
------------
  git (with worktree support), python3, npx (playwright), the chosen harness's CLI on PATH

Environment
-----------
  ANTHROPIC_API_KEY / OPENROUTER_API_KEY / PACER_PI_*   harness-dependent; the
      per-routing recipes are in scripts/replicate.py and release/REPLICATION-SETUP.md
  BASE_URL                                          override if the implementation runs on a non-default port
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import threading
import shutil
import signal
import subprocess
import sys
import contextlib
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import yaml

import telemetry
from harnesses import HARNESSES, get_harness
from harnesses._util import (DEFAULT_TIMEOUT_S, assert_tests_hidden, discover_sensitive_roots, oom_kill_count,
                             volunteer_as_oom_victim, kernel_uptime, oom_victims, model_server_log_offset,
                             model_server_hangs)

SCRIPT_DIR = Path(__file__).resolve().parent
EXPERIMENTS_ROOT = SCRIPT_DIR.parent
DEFAULT_ARCH_ROOT = EXPERIMENTS_ROOT.parent / "pacer-architectures"
DEFAULT_SPECS_ROOT = EXPERIMENTS_ROOT.parent / "pacer-specifications"
RESULTS_FILE = EXPERIMENTS_ROOT / "results" / "results.jsonl"
INVALID_RUNS_FILE = EXPERIMENTS_ROOT / "results" / "invalid_runs.jsonl"
# A proxied run in which at least this share of upstream calls errored is an
# infrastructure failure, not a result (see the check after the agent finishes).
# On 2026-09-23 the clean DeepInfra runs had <=11% errors, the hit ones >=61%.
UPSTREAM_ERROR_SHARE_INVALID = 0.5
# A campaign (--campaign NAME) is a self-contained namespace: rows go to
# results/<NAME>.jsonl (invalid ones to results/<NAME>-invalid.jsonl), and every
# git ref (arm branch, milestone tag, run tag) is prefixed "<NAME>/". Frozen refs
# and results.jsonl are never touched. Cumulative start-point resolution works
# within the campaign (its own rungs, then the shared reference arm).
# --replicate-of implies the campaign "replication" (scripts/replicate.py).
ACTIVE_RESULTS_FILE = RESULTS_FILE  # rung_status reads the file of the campaign being run
ACTIVE_CAMPAIGN: str | None = None  # prefix of the branch being run, if any


def campaign_files(name: str | None) -> tuple[Path, Path]:
    if not name:
        return RESULTS_FILE, INVALID_RUNS_FILE
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}", name) or name in ("results", "invalid_runs", "runs"):
        sys.exit(f"invalid campaign name {name!r}: letters, digits, '_', '-', '.', not a reserved name")
    return (EXPERIMENTS_ROOT / "results" / f"{name}.jsonl",
            EXPERIMENTS_ROOT / "results" / f"{name}-invalid.jsonl")
LOGS_ROOT = EXPERIMENTS_ROOT / "logs"


def portable_path(p) -> str:
    """A log path as recorded on a row: relative to this repository when it lies
    inside it (`logs/e2e-runs/...`), so a row written on one machine names the same
    file on any checkout of the same tree. Paths outside the tree stay absolute."""
    try:
        return Path(p).resolve().relative_to(EXPERIMENTS_ROOT).as_posix()
    except ValueError:
        return str(p)


def portable_paths(obj) -> None:
    """Apply portable_path() in place to every `*_path` string field of a record."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and k.endswith("_path"):
                obj[k] = portable_path(v)
            else:
                portable_paths(v)
    elif isinstance(obj, list):
        for v in obj:
            portable_paths(v)
SPECS_FILE = SCRIPT_DIR / "specs.yaml"
IMPLS_FILE = SCRIPT_DIR / "impls.yaml"
# Per-implementation knowledge lives in impls.yaml (the only place a stack is
# named); the tables below are views of it so the rest of this file reads as
# before. A new stack is a new entry there, not a new branch here.
IMPLS: dict[str, dict] = yaml.safe_load(IMPLS_FILE.read_text())
DEFAULT_MAX_TURNS = 150
# Raised 50 -> 150 on 2026-07-13. The old number was fitted to a task that no
# longer exists, and it was starting to measure itself rather than the agent.
#
# 50 came from transcript analysis of ONE run against the previous version of
# spec 001 — a version whose entire executable definition was a single
# assertion. That spec now has eight, covering both divisors, out-of-range
# handling, ungraded results, display, exports, input validation, and a
# rejection that must preserve the previously stored value. The task grew by a
# large factor; the budget did not move at all. The first run under the new spec
# was killed at the cap mid-edit, leaving an unclosed parenthesis and
# `SyntaxError` — which is not a finding about the model, it is a finding about
# the ceiling.
#
# There is also a deeper problem with bounding a run by turns, which the number
# being wrong merely exposed: a turn count measures how an agent chooses to
# decompose its work. An agent that takes many small, careful, individually
# verifiable steps burns turns faster than one that makes few sweeping edits,
# and the careful one is not the worse agent. Wall-clock time (DEFAULT_TIMEOUT_S,
# harnesses/_util.py, now 45 min) measures the thing actually worth bounding —
# failure to converge — and is now the primary limit. This ceiling is the
# secondary backstop, deliberately set high enough that it should almost never
# be what stops a run.
#
# When it *does* stop one, that is recorded: `termination_reason: max_turns`
# distinguishes "ran out of budget" from "finished and got it wrong", and those
# must never be pooled in analysis.

# Default ports, SQLite paths, and the password-hash algorithm each login flow
# verifies (the one parameter pacer-specifications' fixture loader takes about
# the thing it is seeding: `seed.py --password-hash`). From impls.yaml.
DEFAULT_PORTS: dict[str, int] = {k: v["port"] for k, v in IMPLS.items()}
DB_PATHS: dict[str, str] = {k: v["db_path"] for k, v in IMPLS.items()}
SEED_PASSWORD_HASH: dict[str, str] = {k: v["seed_password_hash"] for k, v in IMPLS.items()}

# `claude`/`opencode`/`pi` — used both to invoke the CLI and to look up its version
HARNESS_VERSION_CMD: dict[str, list[str]] = {
    "pi": ["pi", "--version"],
    "opencode": ["opencode", "--version"],
    "claude-code": ["claude", "--version"],
}


# ---------------------------------------------------------------------------
# One pipeline at a time.
#
# The pipeline binds fixed ports (8000/8080/3000) for the app under test. Two of
# them running at once fight over those ports, and the damage is not a clean
# crash: one run's server answers another run's test suite, and the results look
# like real failures. It happened — a baseline verification and a batch overlapped,
# and the verification reported a "disturbed" baseline test that was nothing of the
# kind, plus a port-already-occupied crash three implementations later.
#
# A lock is the honest fix. Two pipelines cannot share a machine, so make that
# impossible to do by accident rather than something to remember.
# ---------------------------------------------------------------------------

PIPELINE_LOCK = EXPERIMENTS_ROOT / ".pipeline.lock"


@contextlib.contextmanager
def pipeline_lock():
    PIPELINE_LOCK.touch(exist_ok=True)
    with open(PIPELINE_LOCK, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(
                "Another pipeline is already running on this machine (batch, single "
                "run, or baseline verification). They bind the same ports and would "
                "corrupt each other's results. Wait for it, or kill it.\n"
                f"Lock: {PIPELINE_LOCK}"
            )
        f.write(f"{os.getpid()}\n")
        f.flush()
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# Spec catalogue (specs.yaml)
#
# A run is identified by the SPEC it implements, not by an integer change id.
# The spec directory in pacer-specifications is the identity of a change; there is no
# separate catalogue in this repo that could drift out of sync with it (there
# used to be — CHANGES.md plus changes.yaml, whose ids had come apart from the
# spec numbering they were supposed to mirror). specs.yaml holds only what the
# pipeline needs and the spec deliberately doesn't say.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# The logging proxy (scripts/llm_proxy.py)
# ---------------------------------------------------------------------------
#
# The proxy is what makes the model a known quantity: it pins OpenRouter's
# provider/quantisation routing and records every API call. It was previously
# started by hand with a --run-id typed in from memory, which is exactly the kind
# of manual join that silently rots — one forgotten flag and the calls belong to
# nobody.
#
# So the runner owns it: it starts the proxy with the run's REAL run_id, and reads
# the calls back out afterwards. The port is fixed rather than allocated, because
# the harnesses are pointed at a baseUrl by environment before the run starts and
# cannot learn a random port; pipeline_lock already guarantees only one pipeline
# runs at a time, so there is nothing to collide with.
PROXY_SCRIPT = Path(__file__).resolve().parent / "llm_proxy.py"
PROXY_LOG = Path(__file__).resolve().parent.parent / "logs" / "proxy" / "calls.jsonl"
DEFAULT_PROXY_PORT = 8787


def start_proxy(run_id: str, port: int, upstream: str, order: str | None, quants: str | None,
                only_model: str | None = None):
    cmd = [
        sys.executable, "-u", str(PROXY_SCRIPT),
        "--port", str(port), "--upstream", upstream,
        "--log", str(PROXY_LOG), "--run-id", run_id,
    ]
    if order:
        cmd += ["--provider-order", order]
    if quants:
        cmd += ["--quantizations", quants]
    if only_model:
        cmd += ["--only-model", only_model]

    # Free the port FIRST. A proxy leaked by an earlier run — e.g. a cell that
    # errored out (a port-8080 guard trip) before its own cleanup ran — stays
    # listening on this fixed port. The readiness check below connects to WHATEVER
    # is there, so without this it would connect to the stale proxy, declare success,
    # and the harness would send every call to the old proxy, which logs them under
    # the OLD run_id. The join then finds nothing and the run's token accounting is
    # silently lost. That is exactly what happened to two cells before this line
    # existed. Kill any stale listener so the new proxy owns the port cleanly.
    kill_process_on_port(port)

    log_dir = PROXY_LOG.parent
    log_dir.mkdir(parents=True, exist_ok=True)
    stderr = open(log_dir / f"proxy-{run_id}.log", "wb")
    proc = subprocess.Popen(cmd, stdout=stderr, stderr=subprocess.STDOUT, start_new_session=True)

    # Wait for it to actually accept connections. A harness pointed at a proxy that
    # is not yet listening does not fail — it hangs, and then gets recorded as a
    # timeout. We have paid for that lesson twice already. Confirm it is OUR proxy by
    # requiring the process to still be alive AND the port to answer — and since we
    # just freed the port, whatever answers now is the process we just started.
    import socket
    for _ in range(50):
        if proc.poll() is not None:
            sys.exit(f"The logging proxy exited immediately. See {log_dir / f'proxy-{run_id}.log'}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                print(f"Logging proxy up on :{port} -> {upstream} (run_id {run_id})")
                return proc
        except OSError:
            time.sleep(0.2)
    proc.kill()
    sys.exit(f"The logging proxy never came up on port {port}.")


def proxy_calls_for(run_id: str) -> dict:
    """
    What the upstream ACTUALLY served for this run, straight from the wire.

    This is independent of anything the harness chose to tell us, which makes it
    the cross-check: `pi` and `opencode` each report their own token counts, and
    until now nothing could confirm them. It also catches the calls a harness makes
    but does not attribute to the task at all — `opencode` spends a whole extra LLM
    call per run just naming the session (measured at 1,000 completion tokens
    against a local thinking model), which lands in the cost comparison whether or
    not the harness mentions it.
    """
    if not PROXY_LOG.exists():
        return {}
    calls = []
    for line in PROXY_LOG.read_text().splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("run_id") == run_id:
            calls.append(rec)
    if not calls:
        return {}

    def total(key: str) -> int:
        return sum(c.get(key) or 0 for c in calls)

    providers = sorted({c["provider"] for c in calls if c.get("provider")})
    models = sorted({c["model_resolved"] for c in calls if c.get("model_resolved")})
    return {
        "api_calls": len(calls),
        "providers": providers,
        "models_resolved": models,
        "prompt_tokens": total("prompt_tokens"),
        "completion_tokens": total("completion_tokens"),
        "total_tokens": total("total_tokens"),
        "cost_usd": round(sum(c.get("cost_usd") or 0 for c in calls), 6) or None,
        "errors": [c["error"] for c in calls if c.get("error")],
        "sampling": next((c["sampling"] for c in calls if c.get("sampling")), None),
    }


def load_specs() -> list[dict]:
    return yaml.safe_load(SPECS_FILE.read_text())


def load_spec(spec_id: str) -> dict:
    for entry in load_specs():
        if str(entry["id"]) == spec_id:
            return entry
    known = ", ".join(str(e["id"]) for e in load_specs())
    sys.exit(f"No entry for spec {spec_id!r} in {SPECS_FILE}. Known: {known}")


# ---------------------------------------------------------------------------
# Meta-experiment leak guard
# ---------------------------------------------------------------------------
#
# spec.md / Playwright test files are fed to the agent-under-test verbatim as
# its own task prompt (see load_prompt below) — whatever text is in these
# files, the agent reads as instructions. This is a separate leak surface
# from working-directory isolation (create_isolated_impl_dir(),
# METHODOLOGY.md incident 18): isolation controls what's reachable on disk,
# not what's typed directly into the prompt string, so it does nothing to
# stop a spec author from writing e.g. "pacer-go has been implemented both
# ways by different agent attempts" straight into a Functional Requirement
# (a real example, since fixed, from 001-v0.3.0-test-results-percentage) —
# an explicit tell to the agent that this is a multi-implementation,
# multi-agent comparative experiment. This check exists so the next
# spec/test written under time pressure can't silently reintroduce that.
#
# It is a backstop, not a substitute for reading the spec: that leak was found
# by a human reading the text, not by anything automated. As of 2026-07-13
# pacer-specifications also no longer names any implementation anywhere (its fixture
# loader takes a password-hash algorithm, not an implementation name), so the
# most likely source of a hit is now a newly-written spec, not the repo's
# existing content.

_LEAK_DENYLIST_PATTERNS: list[tuple[str, str]] = [
    (r"pacer-architectures", "orchestration meta-repo name"),
    (r"pacer-experiments", "orchestration meta-repo name"),
    ("|".join(re.escape(k) + r"\b" for k in sorted(IMPLS, key=len, reverse=True)),
     "sibling implementation name"),
    (r"\bagent attempts?\b|\bcoding agents?\b|\bLLM agents?\b", "reveals agent-comparison framing"),
    (r"\bAGENTS\.md\b", "reference to a repo's agent-navigation doc"),
    (r"\b(OPEN_QUESTIONS|METHODOLOGY)\.md\b", "reference to orchestration process doc"),
    (r"\b(opencode|claude-code)\b", "harness name"),
    (r"(?<![\w-])pi(?:/| harness|[- ]?deepseek)", "harness name ('pi')"),
    (r"\bdeepseek[-\w]*|qwen[-\w]*", "model name"),
    (r"\b[0-9a-f]{12,40}\b", "commit-sha-shaped token"),
    (r"playwright/tests|playwright/helpers|\.spec\.ts\b",
     "pointer to the hidden acceptance tests"),
]


def strip_test_scaffolding(text: str) -> str:
    """
    Remove the sections that name the acceptance tests and their fixtures before
    the spec is shown to the agent. The spec.md documents, for human readers,
    which Playwright file covers which requirement and which fixture users a spec
    adds — useful in the repo, but handed to the agent it is a map straight to the
    hidden tests (naming `playwright/tests/…` is what pointed an agent there in the
    first place). The behaviour those tests check is already stated in Functional
    Requirements and Acceptance Criteria, so the agent loses nothing it needs.

    Drops the "Tests", "Fixtures …" and "Status" sections (Status is meta — tag
    provenance and validation state, which also names test files) from heading to
    the next heading of the same or higher level, then redacts any inline
    reference to a test file that survives in behavioural prose (e.g. a "See
    `playwright/tests/….spec.ts`" aside inside Acceptance Criteria). The denylist
    check runs on what remains and rejects anything still left, so a new spec that
    leaks in a shape not caught here fails loudly rather than reaching the agent.
    """
    out, skip_until_level = [], None
    for ln in text.splitlines(keepends=True):
        m = re.match(r"^(#{1,6})\s+(.*)", ln)
        if skip_until_level is not None:
            if m and len(m.group(1)) <= skip_until_level:
                skip_until_level = None
            else:
                continue
        if m:
            title, level = m.group(2).strip().lower(), len(m.group(1))
            if title in ("tests", "status") or title.startswith("fixtures"):
                skip_until_level = level
                continue
        out.append(ln)
    text = "".join(out)
    # Inline mentions that live inside behavioural sections we keep. Drop a whole
    # "See `playwright/…`." aside; replace any other path/filename reference with a
    # neutral phrase so the sentence still reads.
    text = re.sub(r"\s*(?:See|see)\s+`?playwright/[^`\s]+`?\.", "", text)
    text = re.sub(r"`?playwright/(?:tests|helpers)/[^`\s]+`?", "the acceptance suite", text)
    text = re.sub(r"`?\b\d+-[\w-]+\.spec\.ts\b`?", "the acceptance suite", text)
    return text


def check_prompt_for_meta_leakage(text: str, source: Path) -> None:
    if os.environ.get("RESILIENT_ALLOW_PROMPT_LEAK") == "1":
        return
    hits = []
    for pattern, why in _LEAK_DENYLIST_PATTERNS:
        for m in re.finditer(pattern, text, re.IGNORECASE):
            line_no = text.count("\n", 0, m.start()) + 1
            hits.append(f"  line {line_no}: {m.group(0)!r} ({why})")
    if hits:
        sys.exit(
            f"Refusing to use {source} as an agent prompt: it appears to leak "
            f"meta-experiment information (repo names, agent/harness/model "
            f"identifiers, or internal process docs) directly into content the "
            f"agent-under-test will read as its own task instructions. This "
            f"defeats working-directory isolation (METHODOLOGY.md incident 18) "
            f"since it doesn't depend on filesystem access at all — the text is "
            f"just typed straight into the prompt.\n\n"
            + "\n".join(hits)
            + f"\n\nFix {source} to be a purely technology-agnostic spec/test. "
              f"If a hit above is a genuine false positive, set "
              f"RESILIENT_ALLOW_PROMPT_LEAK=1 to bypass — don't reach for that "
              f"to avoid fixing a real leak."
        )


# Prepended to whatever the agent is given as its task.
#
# The specification says what to build. It says nothing about how to check that
# you built it — and until 2026-07-13 nothing else did either, because the
# acceptance suite was not in the sandbox and the agent was never told it
# existed. It was being graded against tests it had no way to run.
#
# Kept deliberately short and free of anything about how this codebase is being
# used. It says what exists and what it does. It does not say who else is
# implementing the same specification, or why, or that anyone is being compared
# with anyone — see check_prompt_for_meta_leakage() for why that matters.
TASK_PREAMBLE = """\
You are working on this codebase. Implement the specification below.

You can find out how you are doing: run `./verify.sh` in the project root. It runs
the acceptance test suite against your current code — exactly the way your work
will be judged — and tells you which tests pass and which do not.

You cannot read those tests, and that is deliberate. Implement the specification,
not the tests. `./verify.sh` restores the database to its pre-change state every
time, applies your migration to it and starts the application, so a migration that
only works against an empty database will be caught. Run it as often as you like;
nothing you do to the data can carry over or do any harm.

---

"""

#: Header the per-implementation note is appended under, so the agent can tell an
#: apparatus remark from the specification it is being graded on.
IMPL_NOTE_HEADER = """

---

## A note about the code you inherit

The following is NOT part of the specification above and is not graded. It records a
defect that is already present in the code you are starting from, which you did not
write and which the specification does not mention.

"""


def impl_note(entry: dict, impl: str) -> str | None:
    """
    The per-implementation prompt addendum for this spec, if specs.yaml declares one.

    WHY THIS EXISTS. `baseline` can carry a latent defect that only one stack has and
    that only becomes observable several specifications later. The standing case is
    `pacer-go`'s template helper `isNil` (`func(v interface{}) bool { return v == nil }`,
    in `baseline` since 5a6cb5a): a typed nil pointer boxed in an interface is not
    `== nil`, so a nil *bool reads as "not nil". Nothing before spec-006 looks at a
    three-valued field, so it never fired; from spec-006 it silently pre-selects "Fail"
    on the record-results form, an earlier test file submits that form, and the database
    is then genuinely wrong when the later file reads it. Full-access Opus — which SEES
    the acceptance tests — reproduced Haiku's exact three failures on that cell, so it is
    not a model-capability result: it is a property of the starting material, and the
    other five stacks have no analogue (see
    findings/2026-07-27-typed-nil-write-back.md).

    WHAT IT MAY AND MAY NOT SAY. A note names the inherited defect. It must never state
    the requirement being measured — "isNil is broken" is an apparatus remark; "ungraded
    tests must not count as failed" is the specification, and handing that over would
    measure something else entirely.

    WHY DECLARED HERE RATHER THAN PATCHED INTO THE CODE. Patching the previous rung would
    make the start point a mixture of the arm's own work and ours, invisibly, and would
    have to be redone by hand for every future arm. This way the asymmetry is versioned,
    applies automatically to any later model, and is recorded per row
    (`prompt_addendum`), so runs with and without it can always be told apart.
    """
    notes = entry.get("impl_notes") or {}
    note = notes.get(impl)
    return note.strip() if note else None


def load_prompt(mode: str, entry: dict, specs_root: Path) -> str:
    """
    spec-mode:  load the spec.md from the spec directory named in specs.yaml
    tdd-mode:   load the mapped Playwright test file(s) from specs_root/playwright/
    """
    if mode == "spec":
        spec_file = specs_root / entry["dir"] / "spec.md"
        if not spec_file.exists():
            sys.exit(
                f"specs.yaml points spec {entry['id']} at {entry['dir']}, but "
                f"{spec_file} does not exist in this pacer-specifications checkout. Either "
                f"the spec hasn't been written yet (write it there first — see "
                f"pacer-specifications/AGENTS.md) or --specs-ref is pinned to a commit "
                f"that predates it."
            )
        text = strip_test_scaffolding(spec_file.read_text())
        check_prompt_for_meta_leakage(text, spec_file)
        return text

    elif mode == "tdd":
        parts = []
        for rel in entry["test_files"]:
            p = specs_root / "playwright" / rel
            if not p.exists():
                sys.exit(f"Test file mapped for spec {entry['id']} not found: {p}")
            text = p.read_text()
            check_prompt_for_meta_leakage(text, p)
            parts.append(f"--- {rel} ---\n{text}")
        return "\n\n".join(parts)

    else:
        sys.exit(f"Unknown mode: {mode}")


# ---------------------------------------------------------------------------
# Worktree management (created inside pacer-architectures, not this repo)
# ---------------------------------------------------------------------------

def previous_spec_id(spec_id: str) -> str | None:
    """The spec immediately before this one in specs.yaml's order, if any."""
    ids = [str(e["id"]) for e in load_specs()]
    i = ids.index(spec_id)
    return ids[i - 1] if i > 0 else None


#: The arm whose ladder doubles as the reference — the base an arm falls back to when its
#: own previous rung is not sound. A rung is a *code state*, so what matters is that the
#: reference rung is a CORRECT implementation of every specification up to that point.
#:
#: It is the **full-access Opus** arm: Opus working with the acceptance suite in sight,
#: which is what reliably produces a build that passes the whole frozen suite. That is the
#: only property the reference needs, and spec-mode Opus does not dependably have it (it
#: misses the occasional control, and then every arm that falls back inherits the gap).
#:
#: No implementation is the reference. In the first-generation benchmark `pacer-django`
#: served that role informally, and the acceptance suite silently grew to encode its markup
#: — correct implementations in other stacks were then reported as capability gaps. The
#: reference is a *measured build*, per (stack, specification), recorded like any other run;
#: it is privileged only by the agreement to fall back to it.
REFERENCE_ARM = "claude-code/claude-opus-4-8/spec-fullaccess"


@dataclass
class StartPoint:
    """Where a run resumes, and — if it isn't the obvious place — why."""
    ref: str
    fallback: bool = False
    reason: str | None = None


def rung_status(tag: str, arch_root: Path, results_file: Path | None = None) -> tuple[str, str]:
    """
    Whether the run that produced `tag` passed the whole frozen suite, and so
    whether the code at that tag is a sound thing to build the next spec on.

    Returns one of `green`, `failed` or `missing`, plus a human reason. The
    three are not interchangeable: `failed` means the arm tried and fell short,
    which is what the reference fallback exists for; `missing` means the rung
    was never built, which is a sequencing question and not something to paper
    over with someone else's code.

    Green is `fail == 0 and skipped == 0`. Skips count against a rung because a
    skipped test is an unverified test: Playwright skips what depends on an
    earlier failure, so a rung with skips is one whose suite never finished
    making its point. Every rung green under this rule scores a clean sweep
    (69/0/0 at spec-001, 84/0/0 at spec-002); every non-green one carries both
    fails and skips together. The rule therefore reclassifies nothing that
    exists today — it forecloses the `fail=0, skipped>0` case before it can
    quietly become a start point.

    The run behind a tag is identified by SHA, not by matching the tag string
    against `tag` fields in results.jsonl: a redo force-moves the tag, leaving
    the superseded attempt's row in place with the same tag name. Only the row
    whose `commit` is what the tag actually points at describes the code we are
    about to check out.
    """
    result = subprocess.run(
        ["git", "rev-parse", "--verify", f"{tag}^{{commit}}"],
        cwd=arch_root, capture_output=True, text=True,
    )
    if result.returncode != 0:
        return "missing", f"{tag} was never built"
    sha = result.stdout.strip()

    row = None
    results_file = results_file or ACTIVE_RESULTS_FILE
    if results_file.exists():
        with results_file.open() as fh:
            for line in fh:
                try:
                    candidate = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if candidate.get("commit") == sha:
                    row = candidate

    if row is None:
        # The tag exists but nothing in the trusted dataset claims it — either the
        # row was moved to invalid_runs.jsonl, or archival outlived its record.
        # Either way we cannot say the rung is sound, and guessing is how a broken
        # base becomes an invisible confound. `failed`, not `missing`: the code is
        # there, we just can't vouch for it, so the fallback is the right answer.
        return "failed", f"{tag} ({sha[:8]}) has no record in results.jsonl"

    e2e = row.get("e2e") or {}
    fail, skipped = e2e.get("fail"), e2e.get("skipped")
    passed = e2e.get("pass") or 0
    if fail is None or skipped is None:
        return "failed", f"{tag} was recorded without e2e counts"
    # `pass > 0` is load-bearing: a `0/0/0` row (fail==0 AND skipped==0 but NO tests passed)
    # is NOT a green rung — it is a server-did-not-start / empty-suite artifact where the
    # acceptance suite never actually ran (incident 63). Without this guard rung_status
    # called it green, so a broken-app rung became a "sound" cumulative base and a green
    # milestone that a later real run could not displace (found by the Opus reference-ladder
    # build, 2026-07-21: dju spec-004's server-did-not-start 0/0/0 masqueraded as green).
    if fail == 0 and skipped == 0 and passed > 0:
        return "green", f"{tag} passed {passed}/{passed}"
    if fail == 0 and skipped == 0:  # passed == 0
        return "failed", f"{tag} ran zero tests (0/0/0 — server-did-not-start or empty suite), not a sound rung"
    return "failed", f"{tag} left {fail} test(s) failing and {skipped} skipped"


def resolve_start_point(branch: str, spec_id: str, arch_root: Path) -> StartPoint:
    """
    A spec should continue from the state the previous spec left, not restart
    from `baseline` every time — that's the cumulative run described in
    METHODOLOGY.md §5. Resumes from the *previous spec's tag*
    (`{branch}/spec-{prev}`), not from `branch`'s mutable tip.

    That distinction matters, and was wrong before (2026-07-10): resuming
    from the branch tip conflates "start this spec fresh, continuing from
    where the previous one left off" with "re-run this same spec a second
    time, continuing from wherever the branch happens to currently point" —
    the latter happens automatically any time the *same* spec is
    re-attempted (e.g. redoing a run an infrastructure bug corrupted),
    silently turning an intended independent, controlled retry into the
    agent building on top of its own prior attempt's code. Found the hard
    way: a genuine redo resumed from that same spec's own previous attempt
    instead of baseline, which also broke archival — a worktree checked out
    directly on `branch` (not detached) can't later have that same branch
    force-moved by `git branch -f` from the main checkout ("cannot force
    update the branch ... used by worktree").

    Resuming from a tag instead of a branch has that as a side benefit
    (a tag checkout is always detached, so archive_run's `git branch -f`
    never conflicts with what the worktree has checked out) but is done
    primarily because it's the semantically correct resume point regardless.

    THE PREVIOUS RUNG MAY BE BROKEN, AND USUALLY THE ARM'S OWN IS
    -----------------------------------------------------------------
    An arm builds its own ladder, so `{branch}/spec-{prev}` is whatever that
    arm managed last time — and a tag is cut whether or not the run passed.
    Resuming from a failed rung measures the arm's next spec on a base that is
    already missing behaviour, and reports the resulting mess as the arm's
    performance on *this* spec. Haiku is the standing example: its fastapi
    spec-001 is a reproducible 67/69, so its fastapi spec-003 would otherwise
    be graded on a base short two test-results behaviours it never had.

    So a non-green rung falls back to the same spec's rung on REFERENCE_ARM,
    and the substitution is recorded in results.jsonl (`start_point_fallback`,
    `start_point_reason`) rather than left to be inferred from a branch name.
    The arm keeps its own rung whenever that rung is sound, which is the point
    of measuring a ladder at all — the fallback is a floor, not a shortcut.

    Nothing here is automatic if the reference itself is not green: there is no
    further fallback, and picking `baseline` or a broken rung would silently
    answer a different question, so the run refuses. A missing reference rung
    is a signal to build it with full-access Opus (productive code + tests,
    measured as its own dataset, never fed into a spec-mode arm) — a deliberate
    act, not something a runner should improvise at 3am.
    """
    prev = previous_spec_id(spec_id)
    if prev is None:
        # spec-000: the baseline every ladder starts from.
        return StartPoint("baseline")

    # A campaign branch is "<campaign>/<impl>/...". Its own rungs are in the campaign's
    # file, but the reference arm is the frozen one, and its rows are in results.jsonl.
    # Until 2026-09-26 both were read from the prefixed name and the campaign file, so
    # every reference fallback inside a campaign refused to run (ANALYSIS-PLAN (m)).
    unprefixed = branch
    if ACTIVE_CAMPAIGN and branch.startswith(f"{ACTIVE_CAMPAIGN}/"):
        unprefixed = branch[len(ACTIVE_CAMPAIGN) + 1:]
    impl = unprefixed.split("/", 1)[0]
    own_tag = f"{branch}/spec-{prev}"
    ref_tag = f"{impl}/{REFERENCE_ARM}/spec-{prev}"
    is_reference = ref_tag == own_tag

    own_state, own_why = rung_status(own_tag, arch_root)
    if own_state == "green":
        return StartPoint(own_tag)

    if own_state == "missing":
        # A ladder is climbed, not entered halfway: the arm has no spec-{prev} because
        # it never ran it, and quietly starting from someone else's rung would report
        # a skipped rung as an ordinary cumulative step. Deliberately measuring one
        # spec from a clean base is a real thing to want — that is what --start-point
        # is for, and it says so in the record.
        sys.exit(
            f"Refusing to run: {own_why}, so this arm has no rung to continue from. "
            f"Run spec-{prev} for this arm first, or pass --start-point explicitly if "
            f"you mean to measure spec-{spec_id} from a base this arm did not build."
        )

    if is_reference:
        sys.exit(
            f"Refusing to run: this IS the reference arm and its own spec-{prev} rung "
            f"is not usable — {own_why}. There is nothing to fall back to. Build the "
            f"rung with full-access Opus (productive code + tests, measured separately) "
            f"and re-tag it before continuing the ladder."
        )

    ref_state, ref_why = rung_status(ref_tag, arch_root, RESULTS_FILE)
    if ref_state != "green":
        # "Not there yet" and "there and broken" need different answers: the first is a
        # sequencing mistake (the reference leads, everyone else follows), the second is
        # the case that needs a hand-built rung.
        remedy = (
            f"Run the reference arm ({REFERENCE_ARM}) on spec-{prev} for {impl} first — "
            f"its ladder has to lead the others by a rung."
            if ref_state == "missing" else
            f"Build {ref_tag} with full-access Opus before continuing this arm's ladder."
        )
        sys.exit(
            f"Refusing to run: {own_why}, so this run would fall back to the reference "
            f"rung — but {ref_why}. {remedy}"
        )

    return StartPoint(ref_tag, fallback=True, reason=f"own rung unusable: {own_why}")


def create_worktree(impl: str, arch_root: Path, start_point: str, tmpdir: str) -> Path:
    worktree = Path(tmpdir) / f"exp-{impl}"
    subprocess.run(
        ["git", "worktree", "add", str(worktree), start_point],
        cwd=arch_root, check=True,
    )

    # Same gap as create_specs_worktree() (see its comment) -- node_modules
    # is gitignored, so a JS-based implementation's fresh worktree doesn't
    # have it, only the object store is shared. Found the hard way running
    # pacer-next for the first time this session: `npm run db:migrate`
    # (-> `prisma migrate dev`) failed with "prisma: not found" during
    # prepare_schema(), before the harness ever ran. Every non-JS impl
    # (pacer-go/java/django/fastapi) doesn't need this at all, so gate on
    # package-lock.json actually existing rather than assuming.
    if (worktree / impl / "package-lock.json").exists():
        subprocess.run(["npm", "ci"], cwd=worktree / impl, check=True)

    # Same gitignored-content gap again, this time for local secrets:
    # pacer-next's .env.local (present, untracked, in the main arch_root
    # checkout) holds AUTH_SECRET/NEXTAUTH_URL, required by Auth.js. A
    # fresh worktree never has it, so every session check silently fails
    # ("MissingSecret") and cascades into a real middleware crash
    # (session.user is undefined -> Number(undefined) -> NaN passed as a
    # Prisma Int argument -> PrismaClientValidationError, HTTP 500 on
    # nearly every page) -- indistinguishable from the agent's own code
    # being badly broken unless you read the actual server log, which
    # run_e2e_tests() didn't even capture before incident 11's fix. Found
    # by hand-reproducing a run that reported a near-total e2e wipeout
    # (0 pass) twice in a row across two structurally different agent
    # attempts -- identical failure counts across different code was the
    # tell that this wasn't about the agent's work at all.
    env_local = arch_root / impl / ".env.local"
    if env_local.exists():
        shutil.copy(env_local, worktree / impl / ".env.local")

    return worktree


def remove_worktree(worktree: Path, arch_root: Path) -> None:
    subprocess.run(
        ["git", "worktree", "remove", "--force", str(worktree)],
        cwd=arch_root, check=False,
    )


# ---------------------------------------------------------------------------
# Agent isolation: the harness must run in a directory scoped to ONLY the
# implementation under test, never the worktree/monorepo it lives in.
#
# Found the hard way (2026-07-10): `git worktree add` operates at the repo
# root, so `worktree/impl` was never actually isolated even though it looks
# like a dedicated directory. From inside it, an agent's tool calls can
# freely `cd ..`/`ls ..` to see all five SIBLING implementations' full
# source code, plus pacer-architectures' own AGENTS.md (which explicitly
# describes this as a six-way comparative experiment across tech stacks)
# and README.md/CLAUDE.md. Worse: git history is per-repository, not
# per-subdirectory, so `git log --all` / `git branch -a` / `git tag -l` from
# inside `worktree/impl` list every prior run's branch across every
# implementation, harness, and model -- e.g.
# "pacer-go/pi/deepseek-deepseek-v4-flash/spec/change-6" literally names the
# harness and model in the branch name. This was not a theoretical risk: a
# real opencode transcript showed an agent actually running these commands
# and reacting to what it found (referencing another commit's existence
# from a branch it wasn't even supposed to know about).
#
# Fixed by extracting the implementation's already-fully-prepared directory
# (create_worktree()'s npm ci / .env.local copy, prepare_schema()'s schema
# creation, seed_db()'s seeding -- all already done by the time this runs)
# into a fresh, standalone directory with its own single-commit git
# history. Nothing outside it is reachable from any tool call the agent
# makes. apply_isolated_changes() copies the result back onto the real
# worktree afterward, so the rest of the pipeline (compile check, migration,
# e2e, archival) is completely unaffected by this change.
#
# Deliberately NOT placed inside the same `tmpdir` as the worktree/specs
# worktree -- found while validating this fix with a synthetic test:
# `worktree` and the isolated directory would otherwise be *siblings*
# under one shared tmpdir, and an agent that lists its own parent's parent
# (`ls ../..`) would see the worktree directory's name sitting right next
# to it (and, in the real pipeline, the pacer-specifications worktree's name too --
# the full spec repo, not just the one spec file it was given as a
# prompt).
#
# Also found, same validation pass: a bare `tempfile.mkdtemp()` places the
# isolated directory directly under the *system* /tmp, so `ls ..` from
# inside it lists every other temp file/directory on the whole machine --
# a lower-specificity leak than the original (mostly unrelated system/
# session noise, not an explicit "this is a 6-way comparative experiment"
# statement) but still real, and in this repo's case concretely included
# other pacer-*-named leftovers from earlier manual debugging in /tmp.
# Fixed by giving each isolated directory its own private, single-purpose
# wrapper root (a fresh temp directory whose *only* child is the isolated
# directory itself), so `ls ..` shows exactly one entry. This does not
# close the far weaker residual risk of an agent recursing further up
# past that (`ls ../..` reaches the wrapper root's own parent, still
# system /tmp) -- true airtight isolation would need OS-level sandboxing
# (chroot/container), out of scope here; documented as an accepted
# residual limitation in METHODOLOGY.md rather than silently claimed to
# be fully solved.
# ---------------------------------------------------------------------------

def create_isolated_impl_dir(worktree: Path, impl: str) -> Path:
    wrapper_root = Path(tempfile.mkdtemp(prefix="pacer-agent-sandbox-"))
    isolated = wrapper_root / impl
    shutil.copytree(worktree / impl, isolated, symlinks=True, dirs_exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=isolated, check=True)
    subprocess.run(["git", "add", "-A"], cwd=isolated, check=True)
    subprocess.run(
        ["git", "-c", "user.email=agent@local", "-c", "user.name=agent",
         "commit", "-q", "--allow-empty", "-m", "initial"],
        cwd=isolated, check=True,
    )
    return isolated


# How many consecutive verifications with the IDENTICAL failing set count as "no
# progress". Four is well clear of normal iteration — an agent fixing things moves
# the set between checks — but far short of the dozens a stuck run would otherwise
# rack up. A generous wall-clock budget (spec-002: 120 min) makes a stall expensive;
# this is what stops it paying that in full for a fixed point it reached long ago.
NO_PROGRESS_VERIFY_LIMIT = 4


class VerifyBroker:
    """
    A feedback channel, not a copy of the tests.

    The agent must be able to find out whether its work is right. Without that it
    is being graded against tests it cannot see, cannot run, and was never told
    existed — and the transcripts show it does not stop trying to verify, it just
    verifies the wrong things (`manage.py test`, `go test`, whatever it can find).
    Worse, that blindness is not equal across stacks: `pacer-django` ships 7 test
    files and `pacer-java` 10, while `pacer-go` ships **zero**, so a Go agent's
    only signal was "it compiles" — which cannot catch a migration that crashes
    the app at startup, because that is a runtime fault. Any "Go does worse"
    result from that setup would substantially have been a statement about Go
    having nothing to run.

    But handing the suite *into* the sandbox would destroy the thing `spec` mode
    exists to measure. An agent that can read the assertions stops implementing
    the specification and starts reverse-engineering the tests, and the `spec` and
    `tdd` conditions collapse into each other.

    So the tests stay outside, and only the *result* comes back: which tests pass,
    which fail, by name. That is what a developer gets from CI against an
    acceptance suite they do not own — enough to work, not enough to cheat. The
    difference between `spec` and `tdd` then becomes purely what the agent was
    TOLD, which is the contrast the experiment is actually about.

    Verification runs exactly the pipeline the measurement runs: restore the
    pristine seeded (baseline-shaped) database, apply the migration, start the
    app, run the suite. What the agent can check is precisely what is judged.
    """

    def __init__(self, isolated: Path, specs_worktree: Path, impl: str, port: int, db_snapshot: Path | None,
                 stall_event=None, stall_limit: int = NO_PROGRESS_VERIFY_LIMIT):
        self.isolated = isolated
        self.specs_worktree = specs_worktree
        self.impl = impl
        self.port = port
        self.db_snapshot = db_snapshot
        # No-progress detection. If the acceptance suite returns the IDENTICAL
        # failing set `stall_limit` times running, the agent is churning without
        # moving what matters — set the event so run_streaming stops the harness
        # rather than burning the rest of the (deliberately generous) budget. Seen
        # for real: a cloud run flat at 67/69 for 8+ verifications, 209 turns, 15M
        # tokens, heading for the full 120-minute wall clock with nothing changing.
        #
        # The failing SET, not just the count: same count with a different failing
        # test is still progress of a kind (it fixed one, broke another) and must not
        # trip this. Only an identical set is a true fixed point.
        self.stall_event = stall_event
        self.stall_limit = stall_limit
        self._last_failing: frozenset[str] | None = None
        self._repeat = 0
        self.httpd: HTTPServer | None = None
        self.verify_port = 0
        self.calls = 0
        # Wall-clock seconds spent SERVING those calls. This is not the agent's
        # time and must not be priced as if it were: one verify restores the
        # database, applies the migration, boots the app and runs the entire
        # acceptance suite. It costs minutes, and the agent is blocked throughout.
        #
        # A real run made 24 of them, was killed at the 45-minute ceiling while
        # blocked inside the 24th — and had all 69 tests passing. It was recorded as
        # `timeout`, which reads as "the model could not converge". It had converged.
        # It was queueing for our infrastructure. Without this number there is no way
        # to tell those two apart after the fact, and the primary analysis is now
        # about *cost and effort* (§9 item 19), so the difference is the whole point.
        self.seconds = 0.0

    # The isolated dir is <wrapper>/<impl>, so its parent stands in for a
    # worktree and the existing helpers work unchanged.
    @property
    def _worktree(self) -> Path:
        return self.isolated.parent

    def _restore_db(self) -> None:
        db_rel = DB_PATHS.get(self.impl)
        if not (db_rel and self.db_snapshot):
            return
        dest = self.isolated / db_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.db_snapshot, dest)
        for suffix in ("-wal", "-shm", "-journal"):
            stray = Path(str(dest) + suffix)
            if stray.exists():
                stray.unlink()

    def verify(self) -> tuple[str, bool]:
        started = time.monotonic()
        try:
            return self._verify()
        finally:
            self.seconds += time.monotonic() - started

    def _verify(self) -> tuple[str, bool]:
        self.calls += 1

        # The agent may have left its own server bound to the port. Free the
        # port itself — never by working directory, which would kill the agent.
        kill_process_on_port(self.port)

        compiled, compile_error = check_compiles(self._worktree, self.impl)
        if not compiled:
            return (f"Your code does not build.\n\n{compile_error[-2000:]}", False)

        self._restore_db()
        applied, migration_error = apply_migration(self._worktree, self.impl)
        if not applied:
            return (f"Your migration failed to apply.\n\n{migration_error[-2000:]}", False)

        # One verify- dir per broker call, and the agent calls the broker many times per run.
        # Left behind they accumulated to 988 directories over five days and, together with the
        # Go toolchain's own go-build* caches, filled the 7.6G tmpfs — pacer-next then died in
        # apply_isolated_changes with "[Errno 122] Disk quota exceeded" AFTER the model had been
        # paid for (2026-07-27, twice). Removed in a finally so a failed start cleans up too;
        # the tail is read before the directory goes.
        verify_dir = Path(tempfile.mkdtemp(prefix="verify-"))
        log = verify_dir / "app.log"
        try:
            try:
                proc = start_server(self._worktree, self.impl, self.port, log_path=log)
            except RuntimeError:
                tail = log.read_text()[-2000:] if log.exists() else "(no output)"
                return (
                    f"Your application did not start. Its own log says:\n\n{tail}",
                    False,
                )
            try:
                e2e = run_e2e_tests(f"http://localhost:{self.port}", self.specs_worktree)
            finally:
                stop_server(proc)
        finally:
            shutil.rmtree(verify_dir, ignore_errors=True)

        tests = e2e.get("tests", [])
        if not tests:
            return ("The suite could not be run against your application.", False)

        failed = [t for t in tests if not t["ok"]]

        # No-progress detection: is this the same failing set as last time? If the
        # identical set comes back stall_limit times running, the agent is at a fixed
        # point — signal run_streaming to stop rather than let it churn the whole
        # budget. All-passing (failed == []) resets and never trips this: that path
        # already tells the agent it is done.
        failing_set = frozenset(t["test"] for t in failed)
        if failed and failing_set == self._last_failing:
            self._repeat += 1
        else:
            self._repeat = 0
        self._last_failing = failing_set if failed else None
        if self.stall_event is not None and self._repeat + 1 >= self.stall_limit and failed:
            print(
                f"  NO PROGRESS: the same {len(failed)} test(s) have failed "
                f"{self._repeat + 1} verifications running. Stopping this run before it "
                f"burns the rest of its budget on a fixed point.",
                file=sys.stderr,
            )
            self.stall_event.set()

        lines = [f"{len(tests) - len(failed)} of {len(tests)} acceptance tests pass.", ""]
        if failed:
            lines.append("Still failing:")
            lines += [f"  FAIL  {t['test']}" for t in failed]
            lines.append("")
            lines.append("Passing:")
            lines += [f"  ok    {t['test']}" for t in tests if t["ok"]]
        return ("\n".join(lines), not failed)

    def start(self) -> int:
        broker = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body, ok = broker.verify()
                payload = (body + ("\n\nALL ACCEPTANCE TESTS PASS.\n" if ok else "\n\nNOT DONE YET.\n")).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except BrokenPipeError:
                    pass  # the agent gave up waiting; nothing to do

            def log_message(self, *args):  # silence
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.verify_port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self.verify_port

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()


def install_verify_script(isolated: Path, verify_port: int) -> None:
    """The agent's only door to the acceptance suite. It returns results, not tests."""
    script = f"""#!/usr/bin/env bash
# Check your work against the acceptance tests.
#
# This runs the tests the way your work will actually be judged: the database is
# restored to its current, pre-change state, your migration is applied to it, the
# application is started, and the acceptance suite is run against it. So a
# migration that only works on an empty database will be caught here, as it
# should be.
#
# It reports which tests pass and which do not. You cannot read the tests
# themselves — implement the specification, not the tests.
#
# Run it as often as you like. The database is restored every time, so nothing you
# do to the data carries over, and nothing you do to it can affect the outcome.
# Any server you left running will be stopped first.

set -uo pipefail
echo "Running the acceptance suite against your current code (this takes a couple of minutes)..."
echo
OUT=$(curl -sS -X POST --max-time 1800 "http://127.0.0.1:{verify_port}/verify")
echo "$OUT"
grep -q "ALL ACCEPTANCE TESTS PASS" <<< "$OUT"
"""
    f = isolated / "verify.sh"
    f.write_text(script)
    f.chmod(0o755)


# Files that belong to the MEASUREMENT, not to the thing being measured, and must not
# come back out of the agent's directory.
#
# `verify.sh` is written into the sandbox by install_verify_script() as the agent's only
# door to the acceptance suite. It was then copied back here wholesale and committed by
# `git add -A`, so all six spec-001 reference cells archived a 22-line shell script of ours
# inside the implementation — 0.3-0.6% of each stack's SLOC, an extra file in every
# diff.files_changed, and a piece of the apparatus sitting inside the artefact whose size
# and complexity are being compared across stacks. Found 2026-07-22 while reading a diff.
#
# The baseline ships no file of this name in any of the six implementations, so nothing
# real is lost by refusing it.
APPARATUS_FILES = {"verify.sh"}


def apply_isolated_changes(isolated: Path, worktree: Path, impl: str) -> None:
    dest = worktree / impl
    for item in list(dest.iterdir()):
        if item.name == ".git":
            continue
        if item.is_dir():
            shutil.rmtree(item)
        else:
            item.unlink()
    for item in isolated.iterdir():
        if item.name == ".git" or item.name in APPARATUS_FILES:
            continue
        target = dest / item.name
        if item.is_dir():
            shutil.copytree(item, target, symlinks=True)
        else:
            shutil.copy2(item, target)


def _log_kill(who: str, pid: int) -> None:
    """
    Say out loud what we are about to SIGKILL, and why.

    Not decoration. This pipeline has now twice killed something it did not mean to
    — the feedback broker once shot its own caller, and an `opencode` agent was
    SIGKILLed mid-step by *something* that left no trace, was not the OOM killer
    (the kernel counter never moved), and could not be identified from the outside
    afterwards. A kill that leaves no record of its victim is a kill that cannot be
    debugged. Every kill path in this file now names the process it takes.
    """
    try:
        cmd = (Path("/proc") / str(pid) / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        cmd = "(gone)"
    print(f"  KILL[{who}] pid={pid}  {cmd[:110]}", file=sys.stderr, flush=True)


def kill_processes_by_cwd(path: Path) -> None:
    """
    Kill any process whose current working directory is inside `path`,
    independent of process-group/session ancestry entirely.

    Needed because os.killpg() (harnesses/_util.py's own cleanup, incident
    7) only reaches descendants that still share the harness's exact
    process group -- found the hard way (2026-07-11), immediately after
    the isolation fix (incident 18): an agent-started background server
    (`go run .`, presumably to test its own work) survived a full harness
    completion *and* its os.killpg() sweep, orphaned to PID 1 with its own
    distinct session ID, still bound to port 8080. That distinct SID
    strongly suggests the agent's bash tool implementation starts each
    invocation in a new session -- a reasonable thing for a tool sandbox
    to do, but it means no amount of process-group killing at the
    top-level harness process can reach what escaped it; those
    descendants were never really in it. Scanning by cwd sidesteps
    ancestry entirely: the isolated directory's path is unique to this one
    run (a freshly generated tempdir), so anything still rooted in it is
    unambiguously this run's leftover, whatever process tree it ended up
    in.
    """
    path = path.resolve()
    for pid_dir in Path("/proc").iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            cwd = (pid_dir / "cwd").resolve()
        except (OSError, RuntimeError):
            continue
        if cwd == path or path in cwd.parents:
            try:
                _log_kill("by-cwd", int(pid_dir.name))
                os.kill(int(pid_dir.name), signal.SIGKILL)
            except ProcessLookupError:
                pass


def _pids_listening_on_port(port: int) -> list[int]:
    """
    PIDs with a LISTEN socket on `port`, using ONLY /proc — no external tool.
    Fallback for a minimal container image that lacks `ss` (iproute2): parse
    /proc/net/tcp{,6} for the listening socket's inode on `port`, then scan
    /proc/<pid>/fd for that inode. Same target as the `ss` path (the listener).
    """
    hexport = f"{port:04X}"
    inodes: set[str] = set()
    for pf in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            for line in Path(pf).read_text().splitlines()[1:]:
                f = line.split()
                # f[1] = "HEXIP:HEXPORT", f[3] = state ("0A" == TCP_LISTEN), f[9] = inode
                if len(f) > 9 and f[1].rsplit(":", 1)[-1] == hexport and f[3] == "0A":
                    inodes.add(f[9])
        except OSError:
            pass
    if not inodes:
        return []
    pids: list[int] = []
    for pid_dir in Path("/proc").iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            for fd in (pid_dir / "fd").iterdir():
                try:
                    tgt = os.readlink(fd)
                except OSError:
                    continue
                if tgt.startswith("socket:[") and tgt[8:-1] in inodes:
                    pids.append(int(pid_dir.name))
                    break
        except OSError:
            continue
    return pids


def kill_process_on_port(port: int) -> None:
    """
    Free a TCP port by killing whatever is listening on it.

    Deliberately NOT kill_processes_by_cwd(): that kills every process whose
    working directory is inside the sandbox — which, while the agent is running,
    means the agent's own shell, the harness driving it, and the `verify.sh` that
    asked for the check in the first place. The first version of the feedback
    broker did exactly that and shot its own caller (and would have shot the
    agent). Scope the kill to the thing actually in the way: the listener.

    Uses `ss` where present; falls back to a pure /proc scan when it is not. The
    DACHS pacer-agent image (ubuntu:22.04, no iproute2) has no `ss`, and the
    unguarded call raised FileNotFoundError inside the verify broker on EVERY
    request — crashing the feedback channel and leaving the app server orphaned on
    its port, so the suite ran against a dead server (0/69). The fallback removes
    the external dependency entirely.
    """
    pids: list[int] = []
    try:
        out = subprocess.run(
            ["ss", "-ltnpH", f"sport = :{port}"], capture_output=True, text=True,
        ).stdout
        pids = [int(m.group(1)) for m in re.finditer(r"pid=(\d+)", out)]
    except FileNotFoundError:
        pids = _pids_listening_on_port(port)
    for pid in pids:
        try:
            _log_kill(f"on-port-{port}", pid)
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    time.sleep(1)


def remove_isolated_impl_dir(isolated: Path) -> None:
    kill_processes_by_cwd(isolated)
    # Remove the whole private wrapper root (isolated.parent), not just
    # `isolated` itself -- otherwise the empty wrapper directory is left
    # behind as leftover clutter in /tmp.
    shutil.rmtree(isolated.parent, ignore_errors=True)


def repo_commit(path: Path) -> str | None:
    """
    Exact commit hash of a git repo at `path`. Used to record precisely
    which version of pacer-specifications (and, once it has commits, this repo
    itself) a run used — added 2026-07-10 after realizing seed.py changed
    *between* real pilot runs this session, meaning those runs weren't
    strictly comparable to each other on the test-infrastructure axis.
    pacer-architectures' commit was already recorded (the archived
    `sha`); this closes the same gap for the other two independently-
    versioned repos an experiment run depends on.
    """
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def create_specs_worktree(specs_root: Path, ref: str, tmpdir: str) -> Path:
    """
    Pins pacer-specifications to an exact ref for the duration of one run, the same
    way create_worktree() pins pacer-architectures. Without this, a run
    just reads whatever's currently on disk in ../pacer-specifications — which can
    silently change between runs (it did, more than once, this session) or
    even mid-run, with nothing surfacing that it happened. `ref` defaults to
    "main" (i.e. "latest," not frozen at a stable tag — pacer-specifications' v0.2.0
    predates Change 6 entirely and would break spec-mode runs against it),
    but the worktree's *exact resolved commit* is always captured via
    repo_commit() and written to the result record, so every run is
    reproducible after the fact regardless of whether `ref` itself was a
    moving target.
    """
    # Resolve to a commit hash first, then worktree from THAT (detached),
    # not the ref name directly. Found necessary the hard way: "main" is
    # already checked out in the primary pacer-specifications directory, and git
    # refuses `git worktree add <path> main` for any branch already checked
    # out elsewhere ("fatal: 'main' is already used by worktree..."). A
    # detached checkout of the same commit has no such exclusivity
    # constraint. This is exactly the class of "silently checks out the
    # wrong thing" risk this function exists to prevent, so it's resolved
    # explicitly rather than worked around by, say, always requiring a tag.
    resolved = subprocess.run(
        ["git", "rev-parse", ref], cwd=specs_root, capture_output=True, text=True, check=True,
    ).stdout.strip()
    worktree = Path(tmpdir) / "specs"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(worktree), resolved],
        cwd=specs_root, check=True,
    )

    # `node_modules` is gitignored, so a fresh worktree's working directory
    # does not have it -- a `git worktree` only shares the object store, not
    # generated/installed content. Found the hard way (2026-07-10): this
    # made run_e2e_tests()'s `npx playwright test` fail immediately with
    # "Cannot find module '@playwright/test'" (stderr; stdout stayed
    # completely empty), which run_e2e_tests() then failed to parse as JSON
    # and silently recorded as e2e={pass:0, fail:-1} -- indistinguishable at
    # a glance from a real all-tests-broken result, but actually an
    # infrastructure gap introduced by the specs-worktree-pinning fix
    # itself (Section 10 incident 5), affecting every run since. `npm ci`
    # (not `npm install`) to install exactly what package-lock.json
    # specifies at this pinned commit -- correctness matters more than the
    # extra install time for a benchmark meant to be trusted.
    subprocess.run(["npm", "ci"], cwd=worktree / "playwright", check=True)

    return worktree


def remove_specs_worktree(worktree: Path, specs_root: Path) -> None:
    subprocess.run(
        ["git", "worktree", "remove", "--force", str(worktree)],
        cwd=specs_root, check=False,
    )


# ---------------------------------------------------------------------------
# App server lifecycle + schema preparation.
#
# Two real gaps found 2026-07-10 while preparing to run the pilot for real,
# fixed together here since they share the same "start this impl's server"
# logic:
#
#   1. A fresh worktree has NO database at all. seed.py assumes tables
#      already exist (it INSERTs, it doesn't CREATE) — every implementation
#      needs an impl-specific schema-creation step first, or seeding fails
#      immediately, before the harness even starts.
#   2. Nothing started a server before run_e2e_tests() — it would have run
#      Playwright against a closed port and failed every test, every time,
#      regardless of whether the harness's change was correct.
#
# Commands mirror pacer-architectures/AGENTS.md's "How to Run Each
# Implementation" section and its "Migrate Data" notes.
# ---------------------------------------------------------------------------

SERVER_CMD: dict[str, list[str]] = {k: list(v["server"]) for k, v in IMPLS.items()}


# Environment an implementation's server needs but cannot get from its own
# tracked files. Merged into the server subprocess's env.
#
# pacer-next is the only one, and it is load-bearing: Auth.js hard-fails without
# a secret, so with none set the app returns HTTP 500 on *every page, including
# login*. The secret used to live in an untracked `.env.local` that
# create_worktree() copied into each worktree — a scheme that silently degrades
# to nothing the moment that file goes missing from the checkout, which is
# exactly what happened (it is gone; only a tracked `.env` with no secret
# remains). It has now been lost at least twice.
#
# Supplying it here instead makes it reproducible rather than dependent on the
# state of one machine's working directory — which is what an experiment wants
# anyway. The value is a fixed, throwaway test secret: this is a sandboxed app
# seeded with fixture users whose password is "testpass", so there is nothing to
# protect, and a *deterministic* value is worth more than a random one (a session
# cookie stays valid across a restart mid-run).
#
# Values here take precedence over anything in the implementation's `.env` files:
# Next.js loads those into process.env without overwriting variables that are
# already set.
SERVER_ENV: dict[str, dict[str, str]] = {k: dict(v.get("server_env") or {}) for k, v in IMPLS.items()}


# Ceilings on the two runtimes that will otherwise size themselves to the machine.
#
# A JVM with no -Xmx takes a default max heap of ~1/4 of physical RAM (~3.7 GB here)
# and Maven forks a *second* JVM for spring-boot:run, so pacer-java alone can reach
# for most of the box. Node is less greedy but not bounded either. Neither app needs
# anything like that for a CRUD application with a handful of fixtures.
#
# Applied to the environment of the whole run, not just to the server the runner
# starts, because the agent builds and runs the app too — inside its sandbox, on its
# own initiative, and that is where the real spikes come from. Everything downstream
# of runner.py inherits this: the harness, the agent's shell, mvnw, the forked
# spring-boot JVM.
#
# NODE_OPTIONS deliberately does NOT go in here. The harnesses are themselves node
# processes holding a long conversation in memory, and capping their old-space would
# crash the agent rather than the app. It goes in SERVER_ENV, scoped to the one
# server that needs it.
MEMORY_ENV: dict[str, str] = {
    "JAVA_TOOL_OPTIONS": "-Xmx768m -XX:MaxMetaspaceSize=256m",
    "MAVEN_OPTS": "-Xmx512m",
    "GRADLE_OPTS": "-Xmx512m -Dorg.gradle.daemon=false",
}

# 3 GB, not 1 GB — and the difference was worth 30% of pacer-next's grades.
#
# At 1024 MB, `next dev` hit its own memory threshold partway through the 69-test
# suite and printed "Server is approaching the used memory threshold, restarting...".
# It restarts itself, and whatever request is in flight during that window gets
# ERR_CONNECTION_REFUSED. Measured 2026-07-22: 3 of 10 gradings of ONE identical
# archived commit against ONE identical suite came back 68/69, with no model
# involved, always in the last test file, never the same test twice.
#
# That is an infrastructure artifact wearing the exact costume this benchmark exists
# to strip off: it appears on one stack out of six, at a plausible-looking rate, and
# in the finished dataset it is indistinguishable from that stack being harder to
# implement. It was chased through two wrong hypotheses first — a suite defect, then
# an implementation defect — and both looked convincing until the server log was read.
#
# The cap itself is still right in principle (see MEMORY_ENV): a runtime that sizes
# itself to the machine will take the machine. But a ceiling low enough to make the
# app restart under a normal test run is not a safety margin, it is a fault injector.
# 3 GB on a 15 GB box leaves room for the harness, the browser and the JVM while
# being far above what this application needs.
# (NODE_OPTIONS for pacer-next now lives in impls.yaml with this rationale.)


COMPILE_CMD: dict[str, list[str]] = {k: list(v["compile"]) for k, v in IMPLS.items() if v.get("compile")}


def check_compiles(worktree: Path, impl: str) -> tuple[bool, str]:
    """
    Real compile/syntax check, run after the harness finishes. Added
    2026-07-10: the `compiled` field in results.jsonl had been a hardcoded
    `True` since runner.py was first written (a known TODO) — all three
    real pilot runs so far reported `compiled: true` despite the code
    almost certainly not building, because nothing had ever actually
    checked. Don't trust any results.jsonl entry recorded before this fix.
    """
    cmd = COMPILE_CMD.get(impl)
    if cmd is None:
        return True, "no compile check defined for this impl — assumed OK"
    try:
        result = subprocess.run(
            cmd, cwd=worktree / impl, capture_output=True, text=True, timeout=180,
        )
    except subprocess.TimeoutExpired:
        return False, f"compile check ({' '.join(cmd)}) timed out after 180s"
    if result.returncode == 0:
        return True, ""

    output = result.stderr or result.stdout
    # A pacer-next special case used to live here: baseline shipped a dead
    # `playwright-next.config.ts` importing @playwright/test, which tsconfig's
    # broad `include` swept into every tsc run, so unmodified baseline code failed
    # its own compile check. It was filtered out by filename. The file is gone
    # from the baseline as of pacer-architectures 5a6cb5a, `npx tsc --noEmit` is
    # clean there again (verified 2026-07-22, 2.8s on an unmodified worktree), so
    # the filter has nothing left to filter. Removed rather than kept as dead
    # code: what it did was hide type errors in any file whose name started with
    # "playwright-next.config.ts", and an agent is free to create one.
    return False, output[-1000:]


# ---------------------------------------------------------------------------
# Migration application.
#
# Added 2026-07-10 as a deliberate redesign, not a bugfix. Original design:
# seed.py always seeds data already in the *target* (post-change) shape, so
# there is never any pre-existing data for a migration to act on — the
# agent's job was implicitly "write code consistent with a new schema,"
# never "correctly transform real existing data." That's a real, accepted
# scope decision for some purposes, but it made a whole category of failure
# invisible: in one real pilot run (pi/qwen3-coder-next/pacer-go), the agent
# wrote a correct, well-structured migration script that was never wired
# into anything that actually runs. Under the old design there was no
# pre-existing data for that bug to affect, so it went undetected.
#
# New design: seed.py seeds the *old* schema (unchanged, unambiguous column
# names — no new spec-mandated naming needed for seeding), the agent
# implements the change, and THEN this step invokes each implementation's
# migration mechanism against that already-seeded old data, exactly as a
# real deployment would. Whether the migration actually ran and produced
# correct values is then checked the same way a human would check it: via
# the application's own UI/API in the e2e suite, not raw SQL introspection.
#
# For this to work at all, the exact migration-invocation convention has to
# be pinned down per implementation *in the spec* — MIGRATE_CMD only exists
# because pacer-specifications/specs/001-v0.3.0-test-results-percentage/spec.md now
# mandates it. Unlike SERVER_CMD/COMPILE_CMD (stack-level constants that
# don't change per-change), a migration command is introduced fresh by
# whichever change first needs one — so it only gets added here once pinned
# down for real, not spec-by-spec speculatively.
# ---------------------------------------------------------------------------

MIGRATE_CMD: dict[str, list[str]] = {k: list(v["migrate"]) for k, v in IMPLS.items() if v.get("migrate")}
# (the prisma `migrate deploy` vs `migrate dev` lesson and the Java no-convention
# note live next to their entries in impls.yaml.)


def apply_migration(worktree: Path, impl: str) -> tuple[bool, str]:
    """
    Invokes the implementation's migration command (MIGRATE_CMD), if the
    spec being tested is marked requires_migration in specs.yaml and a
    convention is defined for this impl. Returns (applied, error) mirroring
    check_compiles's shape. Not attempting this (no MIGRATE_CMD entry, or
    the change doesn't require it) is reported as applied=True with an
    explanatory message — "nothing to apply" is not a failure.

    If the command references a local relative path (e.g. Go's "./migrate"
    package) that doesn't exist in this worktree, that is ALSO not treated
    as a failure — found the hard way: the one real pilot run that fully
    succeeded (pi/deepseek-v4-flash/pacer-go) never wrote a separate
    migrate/ package at all. It embeds the migration directly in db.Open(),
    auto-applying on every connection, idempotent via an "already migrated?"
    check — a different, equally valid convention from the one this repo's
    spec happened to pin down first (based on an *unsuccessful* attempt's
    approach). Rather than hard-fail every implementation that takes this
    (arguably more idiomatic-for-Go) approach, a missing local path is
    treated as "may auto-apply on startup" and verification is deferred to
    the e2e suite, which exercises normal startup anyway. Only an
    implementation that DOES expose the dedicated command, and where that
    command then fails, is treated as a real migration failure.
    """
    cmd_template = MIGRATE_CMD.get(impl)
    if cmd_template is None:
        return True, "no migration command convention defined for this impl — skipped"
    db_path = str(worktree / impl / DB_PATHS.get(impl, ""))
    cmd = [part.format(db_path=db_path) for part in cmd_template]

    for part in cmd:
        if part.startswith("./") or part.startswith("../"):
            if not (worktree / impl / part).exists():
                return True, (
                    f"no {part} found in this implementation — assuming the "
                    f"migration auto-applies on normal startup instead; "
                    f"verified indirectly via the e2e suite, not directly here"
                )

    try:
        result = subprocess.run(
            cmd, cwd=worktree / impl, capture_output=True, text=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        return False, f"migration command ({' '.join(cmd)}) timed out after 120s"
    except FileNotFoundError as e:
        return False, f"migration command ({' '.join(cmd)}) not found: {e}"
    if result.returncode == 0:
        return True, ""
    return False, (result.stderr or result.stdout)[-1000:]


LOGIN_PATH = "/accounts/login/"
READY_CONSECUTIVE_OK = 3


def _login_page_ready(port: int) -> bool:
    """
    Is the app actually able to serve its login page — not merely bound to the
    port? These are very different questions, and conflating them is the
    leading suspect for the intermittent login-cascade failure seen in early runs.

    The old check accepted ANY HTTP status other than "000" (connection
    refused) as "server is up." A 500 from a half-initialized app counts. So
    does a 404 from a router that hasn't registered its handlers yet. So does
    Next.js's dev server, which answers requests *while it is still compiling
    the route you asked for*. In every one of those cases the readiness check
    returns immediately, Playwright's very first test (login) fires into a
    server that cannot yet log anyone in, fails to redirect, and the entire
    suite cascades into failures and skips.

    That hypothesis fits all four observed properties of the real failures:
    intermittent (it is a race); seen on three unrelated stacks (the bug is
    here, in the runner, not in any implementation); never reproducible by hand
    (by the time a human curls the port, the server is long warm — this is the
    detail that made it look mysterious); and correlated with heavy session load
    (slower boot widens the window).

    So: require the login page itself to render, with a password field in it,
    several times in a row. A server that can do that is a server that can serve
    the first test.
    """
    result = subprocess.run(
        ["curl", "-sS", "-L", f"http://localhost:{port}{LOGIN_PATH}", "--max-time", "5"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return False
    body = result.stdout.lower()
    return 'type="password"' in body or "type='password'" in body


def start_server(worktree: Path, impl: str, port: int, log_path: Path | None = None) -> subprocess.Popen:
    # Found the hard way (2026-07-10): a server orphaned by the OLD
    # pkill-by-parent-PID cleanup below survived a crashed run entirely,
    # staying bound to this same port with PPID reparented to init. The
    # NEXT run's start_server() then curl-checked the port, got a response
    # from that stale leftover process, and would have silently reported
    # "server is up" without ever actually running the fresh build under
    # test -- a serious, silent contamination risk for every e2e result
    # that follows a leaked server. Refuse to proceed if the port is
    # already occupied by anything at all, rather than risk testing against
    # the wrong process.
    if subprocess.run(
        ["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}",
         f"http://localhost:{port}/", "--max-time", "2"],
        capture_output=True, text=True,
    ).stdout.strip() != "000":
        raise RuntimeError(
            f"port {port} is already occupied before start_server() even ran -- "
            f"likely a leaked process from an earlier crashed run. Refusing to "
            f"proceed, since the readiness check below cannot tell a stale "
            f"server apart from a freshly-built one. Find and kill whatever is "
            f"bound to port {port} (e.g. `ss -ltnp | grep {port}`) before retrying."
        )

    cmd = [part.format(port=port) for part in SERVER_CMD[impl]]
    # start_new_session=True (mirroring the identical fix in
    # harnesses/_util.py for the harness subprocess itself) so stop_server()
    # can reliably kill the whole process group instead of walking direct
    # children by parent PID -- the previous pkill -P approach raced against
    # `go run`/`mvnw`/`npm run dev` not having forked their real child yet,
    # confirmed by finding exactly this orphan (a `pacer` binary, PPID
    # reparented to init, still bound to the port) after a crashed run.
    # Capture the server's own output instead of discarding it. It was going to
    # DEVNULL on every run, which is why every investigation into a weird e2e
    # result needed a full hand reproduction to see what the app had actually
    # said — a startup exception, a migration crash, a bound-to-the-wrong-port
    # message, all silently thrown away. Cheap to keep; repeatedly expensive not
    # to have.
    log_handle = open(log_path, "wb") if log_path else subprocess.DEVNULL
    env = {**os.environ}
    for key, value in SERVER_ENV.get(impl, {}).items():
        env[key] = value.format(port=port)
    proc = subprocess.Popen(
        cmd, cwd=worktree / impl, stdout=log_handle, stderr=subprocess.STDOUT,
        start_new_session=True, env=env,
    )

    # Readiness = "can serve the login page", not "something answered on the
    # port". See _login_page_ready(). Require several consecutive successes:
    # one lucky response from a server that is still warming up is exactly the
    # failure being guarded against here.
    # Next.js dev compiles routes on demand and is slow to first-serve on a
    # loaded 15 GiB box; 180s was not enough under batch load and the suite then
    # ran against a not-ready server (pacer-next spec-001, 1/42/26, run
    # 20260718-162830 — login failed first, everything cascaded). Give next a
    # longer window; others stay at 180s. The loop returns the instant the login
    # page is ready, so a larger cap only costs time on a genuinely slow server
    # and never changes what is graded.
    ready_secs = int((IMPLS.get(impl) or {}).get("ready_seconds") or 180)
    consecutive = 0
    for _ in range(ready_secs // 2):
        if proc.poll() is not None:
            raise RuntimeError(
                f"{impl}'s server exited during startup (code {proc.returncode}) — "
                f"it never became ready. See its log: {log_path}"
            )
        try:
            if _login_page_ready(port):
                consecutive += 1
                if consecutive >= READY_CONSECUTIVE_OK:
                    return proc
            else:
                consecutive = 0
        except Exception:
            consecutive = 0
        time.sleep(2)

    # A server that never became ready is NOT a server to grade against. This
    # used to warn and return the process anyway, and the suite then ran into a
    # dead app and produced a full-cascade all-fail — recorded in results.jsonl
    # as an ordinary e2e score, indistinguishable from "the agent broke
    # everything". The whole first DACHS batch landed that way: 0/69 across
    # three unrelated stacks, from a missing tzdata in the container image
    # (METHODOLOGY §10). The warning was on stderr, and nothing downstream read
    # it.
    #
    # Raising here routes this into the SAME path as a server that exited or a
    # port that was occupied: the caller records `server_did_not_start: True`
    # with the server log, and the verify broker hands the agent its app log
    # instead of a fabricated list of failing tests. Note the runner cannot tell
    # "the agent's migration crashed the app on boot" (a real and interesting
    # result) from "the environment is broken" (an artifact) — so this does not
    # decide validity, it only refuses to invent a score. Triage is analysis's
    # job, and now it has the log it needs to do it.
    stop_server(proc)
    raise RuntimeError(
        f"{impl}'s server never served a usable login page within {ready_secs}s on "
        f"port {port} — it was bound but could not serve {LOGIN_PATH}. Refusing to "
        f"run the suite against it, since every test would fail for a reason that "
        f"has nothing to do with the change under test. See its log: {log_path}"
    )


def stop_server(proc: subprocess.Popen) -> None:
    # Kill the whole process group at once (proc.pid is the group leader's
    # pid, since start_server() launched it with start_new_session=True) --
    # see start_server()'s comment for why the previous pkill -9 -P
    # approach was insufficient.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def prepare_schema(worktree: Path, impl: str, port: int) -> None:
    """Give an EMPTY checkout its schema before seeding (impls.yaml: schema_prep)."""
    impl_dir = worktree / impl
    step = (IMPLS.get(impl) or {}).get("schema_prep")
    if step == "start-server":
        # Stacks that create their schema on first start: run the server just
        # long enough for that, then stop it. seed.py runs with the server down;
        # it is restarted later for the e2e phase.
        stop_server(start_server(worktree, impl, port))
    elif isinstance(step, list):
        subprocess.run([part.format(port=port) for part in step], cwd=impl_dir, check=True)
    else:
        print(f"warning: no schema-prep step defined for {impl}, assuming seed.py can proceed", file=sys.stderr)


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------

def seed_db(worktree: Path, impl: str, specs_root: Path) -> None:
    db_rel = DB_PATHS.get(impl)
    if db_rel is None:
        print(f"warning: no DB path for {impl}, skipping seed", file=sys.stderr)
        return
    seed_script = specs_root / "playwright" / "scripts" / "seed.py"
    db_path = worktree / impl / db_rel
    password_hash = SEED_PASSWORD_HASH[impl]
    subprocess.run(
        ["uv", "run", str(seed_script), "--db", str(db_path),
         "--password-hash", password_hash],
        check=True,
    )


def prepare_and_seed(
    worktree: Path,
    impl: str,
    arch_root: Path,
    specs_worktree: Path,
    port: int,
    start_point: str,
    tmpdir: str,
) -> None:
    """
    Get `worktree`'s database to the state a real deployment of `start_point`
    would be in: holding pre-existing data, seeded in the BASELINE shape and
    then carried forward by the implementation's own migrations.

    The order is the whole point, and pacer-specifications' fixture loader now enforces
    it (it refuses a database that has already moved past the baseline schema
    rather than adapting to whatever it finds). Seed old, migrate, verify — the
    only way a migration is exercised against data that already exists, which
    is the only way it will ever be used for real. A migration that is never
    invoked, or that only works on an empty database, is invisible otherwise;
    that is not hypothetical, it is exactly the bug that motivated this design
    (METHODOLOGY.md §10).

    For a run starting at `baseline` — every run today, since only one spec
    exists — this is just: prepare the schema, seed it. Nothing else happens.

    For a cumulative run (starting at some earlier spec's tag) the worktree's
    code is already past baseline, so its schema-prep would create an
    ALREADY-MIGRATED schema and the loader would (correctly) refuse it. So the
    baseline database is built in a throwaway worktree checked out at
    `baseline`, seeded there, copied across, and then carried forward by
    running the start point's own migration command — precisely what deploying
    that code over a live database would do. MIGRATE_CMD is required to be
    idempotent, so the migration running again later (step 9, after the agent)
    is fine.

    NOTE (updated 2026-07-21): the cumulative path below is now well-exercised — it has
    executed 30+ times across the specs 003-006 ladder (cloud + HPC arms), not "never" as
    this note originally said. Treat it as verified in practice.
    """
    if start_point == "baseline":
        print("Preparing database schema...")
        prepare_schema(worktree, impl, port)
        print("Seeding database...")
        seed_db(worktree, impl, specs_worktree)
        return

    print(f"Cumulative run: building a baseline-shaped database, then migrating it up to {start_point}...")
    base_tmpdir = Path(tmpdir) / "base"
    base_tmpdir.mkdir(parents=True, exist_ok=True)
    base_worktree = create_worktree(impl, arch_root, "baseline", str(base_tmpdir))
    try:
        prepare_schema(base_worktree, impl, port)
        seed_db(base_worktree, impl, specs_worktree)
        db_rel = DB_PATHS[impl]
        src, dest = base_worktree / impl / db_rel, worktree / impl / db_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    finally:
        remove_worktree(base_worktree, arch_root)

    applied, error = apply_migration(worktree, impl)
    if not applied:
        raise RuntimeError(
            f"could not migrate the seeded baseline database up to {start_point}: {error}\n"
            f"A cumulative run needs the start point's own migration to carry pre-existing "
            f"data forward before the agent ever sees it."
        )


# ---------------------------------------------------------------------------
# E2E test runner (pacer-specifications/playwright)
# ---------------------------------------------------------------------------

def system_load() -> dict:
    """
    What else was happening on this machine while the suite ran.

    Captured because its absence kept being the missing fact: every recurrence of
    the intermittent login-cascade failure was noticed *after* the run, by which
    point the load conditions that might explain it were gone. Cheap to sample,
    impossible to recover retroactively. Recorded whether or not the run fails,
    so a clean run's load is available as a baseline to compare a bad one against.
    """
    load: dict = {}
    try:
        load["loadavg_1_5_15"] = list(os.getloadavg())
    except OSError:
        pass
    try:
        load["process_count"] = sum(1 for p in Path("/proc").iterdir() if p.name.isdigit())
    except OSError:
        pass
    return load


def collect_specs(suites: list, trail: tuple[str, ...] = ()) -> list[dict]:
    """
    Every test in Playwright's JSON report, flattened, with its outcome.

    Playwright nests: suites (one per file) contain suites (one per
    `test.describe`) which contain the specs. The old code read `specs` off the
    TOP-level suites only — and every test in this repository lives inside a
    `test.describe`, so that list is always empty. `failed_tests` was therefore
    always `[]`, whatever happened. This was recorded as "unreliably populated"
    (METHODOLOGY §9 item 4); it was not unreliable, it was structurally wrong,
    and it never once reported a failing test name.

    That was survivable while `score` was the output. It is not survivable now
    that the per-test outcome IS the data: with no score, "which tests failed"
    is the entire signal, and a regression is only computable by comparing this
    list against the baseline's.
    """
    out: list[dict] = []
    for suite in suites:
        title = suite.get("title", "")
        here = trail + (title,) if title else trail
        for spec in suite.get("specs", []):
            # A spec is "ok" only if every test/retry under it passed.
            results = [
                r
                for test in spec.get("tests", [])
                for r in test.get("results", [])
            ]
            status = spec.get("tests", [{}])[0].get("status") if spec.get("tests") else None
            out.append({
                "file": suite.get("file", here[0] if here else ""),
                "suite": " > ".join(here[1:]) if len(here) > 1 else "",
                "test": spec.get("title", ""),
                "ok": bool(spec.get("ok", False)),
                "status": status,
                "duration_ms": sum(r.get("duration", 0) for r in results),
            })
        out.extend(collect_specs(suite.get("suites", []), here))
    return out


def run_e2e_tests(base_url: str, specs_root: Path) -> dict:
    tests_dir = specs_root / "playwright"
    load_before = system_load()
    result = subprocess.run(
        ["npx", "playwright", "test", "--reporter=json"],
        cwd=tests_dir,
        capture_output=True, text=True,
        env={**os.environ, "BASE_URL": base_url},
    )

    # Always save the raw output, not just on a JSON-parse failure. Found
    # the hard way (2026-07-10): a *parseable* result can still be wrong in
    # a way invisible from the parsed stats alone -- one run reported
    # pass=6/fail=31 (37 total) while a byte-for-byte manual reproduction
    # of the identical committed code and specs_commit got 62/62 passing.
    # The 25-test gap in *total* count (not just pass/fail split) points at
    # something aborting the suite mid-run, but there was nothing on disk
    # to diagnose *what*, since only parse failures were logged before
    # this. Mirrors the harness's own raw-transcript logging (logs/<harness>/).
    log_path = LOGS_ROOT / "e2e-runs" / f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        f"exit_code: {result.returncode}\n--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}\n"
    )

    try:
        data = json.loads(result.stdout)
        stats = data.get("stats", {})
        tests = collect_specs(data.get("suites", []))
        failed = [t["test"] for t in tests if not t["ok"]]
        # Playwright's own stats object has THREE buckets -- expected
        # (passed), unexpected (failed), and skipped -- not two. Found the
        # hard way (2026-07-10): this omitted `skipped` from the total
        # entirely, so a run where a hook failure or similar caused a chunk
        # of the suite to be skipped (rather than failed) silently reported
        # a smaller total than the real 62-test suite (e.g. 37 instead of
        # 62, with the missing 25 sitting uncounted in `skipped`) -- this is
        # almost certainly what actually explains an earlier, at-the-time
        # unresolved discrepancy (METHODOLOGY.md Section 10 incident 11)
        # between a pipeline run's reported total and a hand reproduction's.
        skipped = stats.get("skipped", 0)
        total = stats.get("expected", 0) + stats.get("unexpected", 0) + skipped
        passed = stats.get("expected", 0)
        return {
            "pass": passed,
            "fail": stats.get("unexpected", 0),
            "skipped": skipped,
            "pass_rate": round(passed / total, 3) if total > 0 else 0.0,
            "failed_tests": failed,
            # The full per-test outcome, not just the failures' names. This is
            # the raw material analysis works from now that there is no score:
            # regressions are computed by diffing this against the baseline's
            # (results/baseline.jsonl), and any summary statistic anyone wants
            # later can be recomputed from it without re-running anything.
            "tests": tests,
            "raw_log_path": str(log_path),
            "load_before": load_before,
            "load_after": system_load(),
        }
    except (json.JSONDecodeError, KeyError):
        return {
            "pass": 0, "fail": -1, "pass_rate": 0.0,
            "failed_tests": ["(could not parse output)"],
            "raw_log_path": str(log_path),
            "load_before": load_before,
            "load_after": system_load(),
        }


# ---------------------------------------------------------------------------
# Git archival (branch/tag live in pacer-architectures)
# ---------------------------------------------------------------------------

def archive_run(worktree: Path, arch_root: Path, branch: str, tag: str, run_tag: str, impl: str, model: str, harness: str, mode: str, spec_id: str, dry_run: bool, start_point: str) -> str:
    if dry_run:
        print(f"[DRY RUN] Would commit to branch {branch!r}, tag {tag!r} + {run_tag!r} in {arch_root}")
        return "dryrun000"

    subprocess.run(["git", "add", "-A"], cwd=worktree, check=True)
    # Commit under an explicit identity rather than relying on git config: the
    # arch repo has none set, and neither does the machine, so `git commit`
    # exits 128 ("Please tell me who you are") — which took down a real,
    # completed run at the archival step, after the agent had already been paid
    # for. Naming the committer for what it is also keeps machine-made commits
    # honestly distinguishable from a human's in the archived history.
    identity = [
        "-c", "user.name=pacer-experiment-runner",
        "-c", "user.email=runner@pacer-experiments.local",
    ]
    # --allow-empty: an agent can legitimately make zero changes (e.g. it
    # asked a clarifying question instead of acting, or judged no change
    # was needed) -- found the hard way when a genuine "the agent made no
    # changes" run crashed the whole pipeline here with an unhandled
    # CalledProcessError ("nothing to commit"), losing that run's already-
    # computed cost/token telemetry entirely, since the crash happened
    # before results.jsonl is ever written. An empty commit is a real,
    # meaningful outcome worth recording (the diff stat correctly shows
    # zero changes), not a crash.
    subprocess.run(
        ["git", *identity, "commit", "--allow-empty",
         "-m", f"spec-{spec_id}: {impl} {harness}/{model} {mode}"],
        cwd=worktree, check=True,
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=worktree, capture_output=True, text=True
    ).stdout.strip()

    # A worktree shares its parent repo's object store and refs, so the
    # commit above is already reachable from arch_root — no push needed to
    # get the branch/tag to "exist in the repository." Create them directly
    # first; the best-effort push below (only if a remote is configured) is
    # a separate, additional step, not required for the run to be usable.
    #
    # NOTE (was stale until 2026-07-12, incident 23/24): this comment used to
    # claim "neither pacer-architectures nor pacer-specifications has a remote
    # configured" — true when written, no longer true. pacer-architectures
    # now has 'origin' pointing at a real (private) GitHub repo, so the
    # push below is live, not dead code — see the push block's own comment.
    #
    # Two tags, doing two different jobs.
    #
    # `run_tag` (runs/<run_id>) is this run and only this run: unique by
    # construction, never reused, never moved. It is the stable join key
    # between a commit here and its record in results.jsonl, and it is what
    # makes re-running the same (impl, harness, model, mode, spec) tuple safe.
    #
    # `tag` ({branch}/spec-<id>) is a moving milestone: "the best rung this branch
    # reached on this spec," which a later spec's cumulative run resumes from.
    # It points at the BEST attempt, not the newest (Fix 3, 2026-07-21): a GREEN
    # rung is never displaced by a later run. Last-wins was the bug behind the
    # flaky Opus django spec-003 milestone landing on a 77/1/0 replication (while
    # 78/0/0 runs existed) and blocking the cumulative ladder. See the tag logic
    # below and the retroactive re-pointer scripts/repoint_milestones_to_best.py.
    #
    # That split replaces a `-preceding-<shortsha>` preservation dance that
    # existed because the milestone tag was the ONLY tag: re-running a tuple
    # moved it, orphaning the prior attempt's commit with no ref pointing at it
    # (found the hard way, 2026-07-10 — one was saved from `git gc` only by
    # noticing and hand-tagging it after the fact). Now every attempt keeps its
    # own permanent run tag whether or not the milestone later moves off it, so
    # nothing can be orphaned and there is nothing to preserve after the fact.
    subprocess.run(["git", "tag", run_tag, sha], cwd=arch_root, check=True)

    # When resuming cumulatively (start_point == branch), the worktree was
    # checked out with that branch directly attached (create_worktree does
    # not pass --detach), so the `git commit` above already advanced
    # `branch` to `sha` by itself. Calling `git branch -f` again here is not
    # just redundant in that case, it *fails*: git refuses to force-update a
    # branch that's checked out in a worktree, including the very worktree
    # that just committed to it ("cannot force update the branch ... used
    # by worktree"). Found the hard way on a cumulative-resume run. Only
    # needed when the worktree started detached (a fresh baseline start),
    # where nothing else advances the branch ref.
    if start_point != branch:
        subprocess.run(["git", "branch", "-f", branch, sha], cwd=arch_root, check=True)

    # Fix 3 (milestone -> best rung, not last-wins). A GREEN rung is never displaced:
    # move the milestone to this run only if the current milestone is NOT already green
    # (missing / failed). So a later flaky or non-green run can no longer knock a rung
    # off green (the django opus-003 77/1/0 case), while a green run always claims an
    # absent-or-non-green milestone, and last-wins still holds among non-green rungs
    # (which trigger the reference fallback anyway, so their exact commit is moot). This
    # run's own row is not in results.jsonl yet, so rung_status() here reads the PREVIOUS
    # milestone's greenness -- exactly the comparison we want. `run_tag` above already
    # preserves this run's commit permanently regardless of whether the milestone moves.
    #
    # The move itself is advance_milestone(). The caller runs it only AFTER the run is
    # graded and routed, and only for a run that went to the dataset (2026-09-30). Moving
    # the milestone here, at archival, put it on runs that then went to invalid_runs.jsonl,
    # and a later spec resumed from a run the dataset does not contain: pi087 ladders,
    # where each such tag was set back by hand; 23 withheld-arm tags still point at
    # uncollected runs (status doc F38).

    # Push too, but only best-effort, only if a remote actually exists. As
    # of 2026-07-12 this is a live path, not a no-op: pacer-architectures
    # has 'origin' configured (a private GitHub repo), so every real run
    # pushes its branch/tag there. check=False deliberately swallows push
    # failures (e.g. non-fast-forward on a redo reusing the same branch/tag
    # name) rather than failing the whole run over a best-effort step.
    remotes = subprocess.run(
        ["git", "remote"], cwd=arch_root, capture_output=True, text=True
    ).stdout.split()
    if remotes:
        # -f on the branch, for the same reason as the milestone tag below:
        # `branch` ({impl}/{harness}/{model}/{mode}) is a MOVING "latest run of
        # this tuple" pointer, reset to each run's own archive (the `git branch
        # -f` / cumulative commit above). A second run of a tuple therefore
        # diverges from whatever the remote branch still points at, and a plain
        # push is rejected non-fast-forward — which silently left every redo's
        # archive un-pushed (only the tags got through, so the remote branch was
        # stuck at the FIRST run of each tuple). Forcing is safe: the prior remote
        # tip is always preserved by ITS OWN immutable runs/<id> tag, so nothing
        # is orphaned (see the run_tag rationale above).
        subprocess.run(["git", "push", "-f", "origin", branch], cwd=arch_root, check=False)
        subprocess.run(["git", "push", "origin", run_tag], cwd=arch_root, check=False)

    return sha


def advance_milestone(tag: str, sha: str, run_tag: str, arch_root: Path) -> None:
    """Move the milestone `tag` to this run's commit unless it already sits on a GREEN rung
    (Fix 3, see archive_run). Called only for a run that went to the dataset, so an
    infrastructure failure never becomes a start point. Reads the CURRENT milestone's
    greenness; this run's own row names a new commit, so it cannot answer for it."""
    prev_state, prev_why = rung_status(tag, arch_root)
    if prev_state == "green":
        print(f"Milestone {tag} kept on its existing GREEN rung ({prev_why}); "
              f"this run's commit is preserved as {run_tag} but does not displace it.")
        return
    subprocess.run(["git", "tag", "-f", tag, sha], cwd=arch_root, check=True)
    print(f"Milestone {tag} -> {sha[:8]} (previous milestone: {prev_state}).")
    remotes = subprocess.run(["git", "remote"], cwd=arch_root, capture_output=True, text=True).stdout.split()
    if remotes:
        # -f: the milestone tag legitimately moves when a tuple is re-run.
        # The run tag never does, so nothing is lost by letting it.
        subprocess.run(["git", "push", "-f", "origin", tag], cwd=arch_root, check=False)


# ---------------------------------------------------------------------------
# Metrics collection (delegates to measure.py, pointed at the worktree)
# ---------------------------------------------------------------------------

def collect_metrics(worktree: Path, impl: str) -> dict:
    result = subprocess.run(
        ["uv", "run", str(SCRIPT_DIR / "measure.py"),
         "--impl", impl, "--json", "--root", str(worktree)],
        capture_output=True, text=True,
    )
    try:
        return json.loads(result.stdout).get("codebase", {})
    except (json.JSONDecodeError, AttributeError):
        return {}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _sanitize_ref_component(s: str) -> str:
    """
    Make `s` safe as ONE component of a git ref (branch/tag) per
    git-check-ref-format. Model strings are open-ended — OpenRouter slugs carry
    '/', every ollama tag carries ':' (`qwen3.6:27b-q4_K_M`) — and git forbids a
    specific set, so archival branch/tag creation must not assume only '/' needs
    escaping (it did, and every ollama-tag run then failed to archive: "'…:…' is
    not a valid branch name"). Every forbidden char/sequence becomes '-'; the real
    model string is kept verbatim in the record's `model` field for analysis.
    Forbidden: ASCII control + space + ~ ^ : ? * [ \\ / (and DEL), the sequences
    '..' and '@{', a leading/trailing '.', and a trailing '.lock'.
    """
    s = re.sub(r"[\x00-\x20\x7f ~^:?*\[\\/]", "-", s)
    s = s.replace("..", "-").replace("@{", "-")
    if s.endswith(".lock"):
        s = s[:-5] + "-lock"
    s = re.sub(r"-+", "-", s).strip("-.")
    return s or "x"


def run_experiment(
    impl: str,
    model: str,
    mode: str,
    spec_id: str,
    harness_name: str,
    max_turns: int | None,
    timeout_min: int | None,
    params: dict[str, str],
    arch_root: Path,
    specs_root: Path,
    specs_ref: str | None,
    dry_run: bool,
    base_url: str | None,
    force_start_point: str | None,
    spec_dir_override: str | None = None,
    proxy_upstream: str | None = None,
    proxy_port: int = DEFAULT_PROXY_PORT,
    proxy_order: str | None = None,
    proxy_quants: str | None = None,
    proxy_only_model: str | None = None,
    full_access: bool = False,
    replicate_of: str | None = None,
    campaign: str | None = None,
) -> None:
    global ACTIVE_RESULTS_FILE, ACTIVE_CAMPAIGN
    if replicate_of:
        campaign = campaign or "replication"
        if not force_start_point:
            sys.exit("--replicate-of requires --start-point: a replication resumes from the "
                     "ORIGINAL run's recorded start point, never from the live ladder.")
    results_file, invalid_file = campaign_files(campaign)
    ACTIVE_RESULTS_FILE = results_file
    ACTIVE_CAMPAIGN = campaign
    spec_entry = load_spec(spec_id)
    if spec_dir_override:
        # Copy rather than mutate: load_spec may hand back a shared dict, and a second run in
        # the same process must not inherit this run's override.
        spec_entry = {**spec_entry, "dir": spec_dir_override}
        print(f"Specification directory overridden: {spec_dir_override} "
              f"(specs.yaml says {load_spec(spec_id)['dir']})")

    # Fence the ENTIRE run, not just the agent. The harness has its own check (see
    # _util.run_streaming), but the agent is only the first phase — the app server,
    # the migration, and the Playwright suite all run afterwards, and the JVM and the
    # Next dev server are the two fattest processes in the whole pipeline. An OOM
    # kill during the *test* phase would show up as failing tests: a clean,
    # The suite that grades this run is a property of the SPEC, not a runtime
    # default. `main` moves — it carries spec 002's tests today and spec 003's
    # tomorrow — so grading a spec-001 run against `main` grades it against
    # acceptance tests for a change it was never asked to make. Every agent fails
    # them uniformly, and it looks precisely like a model or a stack falling over.
    # That exact mistake has already been made once, in the other direction, and
    # was reported as four agent regressions no agent had caused (§10, incident 46).
    #
    # So: take the frozen tag from specs.yaml. An explicit --specs-ref still wins,
    # for deliberately re-grading an old run against a newer suite, but it is now a
    # decision somebody has to make rather than one they can drift into.
    if specs_ref is None:
        specs_ref = spec_entry.get("specs_ref")
        if not specs_ref:
            sys.exit(
                f"Spec {spec_id} has no `specs_ref` in specs.yaml and none was passed.\n"
                "A spec must name the frozen pacer-specifications tag it is graded against — "
                "grading against a moving ref means grading against tests for changes "
                "the agent was never given."
            )

    # Turn cap and wall-clock budget belong to the SPEC, not to one global default:
    # a spec that is a multiple more complex needs a bigger budget, and pinning it in
    # specs.yaml keeps every run of that spec on the same terms. An explicit CLI flag
    # still wins (for a one-off), but the normal path is the spec's own numbers.
    # The wall clock is the real bound; the turn cap is only a runaway-loop backstop
    # (see specs.yaml and METHODOLOGY §10 incident 39).
    if max_turns is None:
        max_turns = spec_entry.get("max_turns", DEFAULT_MAX_TURNS)
    if timeout_min is None:
        timeout_min = spec_entry.get("timeout_min")
    timeout_s = timeout_min * 60 if timeout_min else DEFAULT_TIMEOUT_S
    print(f"Budget for spec {spec_id}: max_turns={max_turns}, model-time={timeout_s // 60} min "
          f"(model time = wall minus verify; turns are only a runaway backstop).")

    # plausible, entirely fictitious finding about the stack.
    oom_at_start = oom_kill_count()
    uptime_at_start = kernel_uptime()  # oom_victims() reads the kernel log from here on
    # The model server's own log, when the cell provides one (scripts/hpc/array_task.sh
    # tees node-local ollama into it). Only the part written from here on is this run's.
    server_log = os.environ.get("PACER_MODEL_SERVER_LOG") or None
    server_log_offset = model_server_log_offset(server_log)

    # Bound the JVM/Gradle heaps for everything this run spawns, agent included.
    # setdefault, not assignment: an operator who has deliberately exported one of
    # these keeps it, and it lands in the run record via telemetry either way.
    for key, value in MEMORY_ENV.items():
        os.environ.setdefault(key, value)

    # Model strings routinely contain characters git forbids in a ref — '/'
    # (OpenRouter slugs), ':' (ollama tags) and more — so sanitize the full
    # git-check-ref-format set, not just '/'. The real model string stays in the
    # record for analysis. A full-access build gets its OWN mode namespace
    # (`spec-fullaccess`) so it can never collide with, or become a resume base
    # for, the spec-mode ladder (METHODOLOGY §5 step 1: measured as its own
    # dataset, never fed to a spec-mode arm).
    model_ref = _sanitize_ref_component(model)
    mode_label = f"{mode}-fullaccess" if full_access else mode
    branch = f"{impl}/{harness_name}/{model_ref}/{mode_label}"
    if campaign:
        branch = f"{campaign}/{branch}"  # own namespace: frozen refs are never touched
    tag = f"{branch}/spec-{spec_id}"

    # A git ref cannot carry an open-ended parameter space — quantization,
    # reasoning effort, temperature, provider routing, and whatever the next
    # harness invents would each need a new naming component, and the scheme
    # breaks the first time one of them is absent. So refs stay short and
    # readable, and identity lives in `run_id`: unique per run, recorded both
    # as a git tag here and as a field in results.jsonl, joining the two.
    # Everything else about a run is a column in the record, not a substring
    # of a branch name.
    run_id = f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    run_tag = f"{campaign}/runs/{run_id}" if campaign else f"runs/{run_id}"

    print(f"\n=== Experiment: {branch} / spec-{spec_id} ===")
    print(f"    run_id: {run_id}\n")

    proxy_proc = None
    if proxy_upstream and not dry_run:
        proxy_proc = start_proxy(run_id, proxy_port, proxy_upstream, proxy_order, proxy_quants,
                                 proxy_only_model)

    harness = get_harness(harness_name)
    harness_version = telemetry.tool_version(HARNESS_VERSION_CMD.get(harness_name, [harness_name, "--version"]))

    if force_start_point:
        resumed = StartPoint(force_start_point, reason="forced with --start-point")
        origin = " (forced)"
    else:
        resumed = resolve_start_point(branch, spec_id, arch_root)
        origin = (
            " (REFERENCE FALLBACK)" if resumed.fallback
            else " (cumulative)" if resumed.ref != "baseline"
            else " (fresh from baseline)"
        )
    start_point = resumed.ref
    print(f"Resuming from: {start_point}{origin}")
    if resumed.reason:
        print(f"  {resumed.reason}")

    # A crashed run leaves its specs worktree (holding the acceptance tests) under
    # TMPDIR. The sandbox hides the CURRENT run's specs worktree by exact path, but a
    # stale one from an earlier crash would still be visible to the agent — a
    # `find /` found exactly that. This run holds the pipeline lock, so nothing else
    # is legitimately using those dirs; clear them before the agent can see one.
    scratch_root = Path(tempfile.gettempdir())
    # verify-* and go-build* are swept for a second reason: SPACE. They are not test-file
    # leaks, but they accumulate one-per-broker-call and one-per-Go-build across every run,
    # and on 2026-07-27 they had filled the tmpfs — killing pacer-next in
    # apply_isolated_changes, i.e. AFTER the model was paid for. This run holds the pipeline
    # lock, so no other run owns them.
    for stale in [*scratch_root.glob("pacer-exp-*"), *scratch_root.glob("pacer-agent-sandbox-*"),
                  *scratch_root.glob("pacer-grade-*"), *scratch_root.glob("verify-*"),
                  *scratch_root.glob("go-build*")]:
        with contextlib.suppress(Exception):
            shutil.rmtree(stale)

    # Refuse BEFORE paying for the model rather than crashing after it. A cell needs room for
    # the worktree, a second worktree for the cumulative base, the isolated sandbox copy, and
    # the copy back — for pacer-next (Next.js + prisma + two npm ci trees) that is ~2 GB, and
    # the copy-back is the last step, so running out there wastes the entire run. 2026-07-27:
    # exactly that, twice, at "[Errno 122] Disk quota exceeded".
    free_mb = shutil.disk_usage(scratch_root).free // (1024 * 1024)
    need_mb = int((IMPLS.get(impl) or {}).get("min_free_mb") or 1500)
    if free_mb < need_mb:
        sys.exit(
            f"Refusing to run: only {free_mb} MB free on {scratch_root} and {impl} needs about "
            f"{need_mb} MB. The run would crash while copying the agent's changes back — after "
            f"the model has been paid for. Free space (stale go-build*/verify-* caches are the "
            f"usual cause) and re-launch; campaign.sh continues where it stopped."
        )

    with tempfile.TemporaryDirectory(prefix="pacer-exp-") as tmpdir:
        print("Creating worktree...")
        worktree = create_worktree(impl, arch_root, start_point, tmpdir)

        print(f"Pinning pacer-specifications to {specs_ref!r}...")
        specs_worktree = create_specs_worktree(specs_root, specs_ref, tmpdir)
        specs_commit = repo_commit(specs_worktree)
        experiments_commit = repo_commit(EXPERIMENTS_ROOT)
        print(f"  pacer-specifications resolved to {specs_commit}")

        prompt = load_prompt(mode, spec_entry, specs_worktree)
        # A per-implementation note about the code the agent inherits (see impl_note).
        # Leak-checked like the spec itself: it is fed to the agent verbatim, so the same
        # guard that keeps meta-experiment text out of a spec applies here.
        addendum = impl_note(spec_entry, impl)
        if addendum:
            check_prompt_for_meta_leakage(addendum, SPECS_FILE)
            print(f"  prompt addendum for {impl}: {len(addendum)} chars "
                  f"(sha256 {hashlib.sha256(addendum.encode()).hexdigest()[:12]})")
        if not dry_run:
            prompt = TASK_PREAMBLE + prompt
            if addendum:
                prompt = prompt + IMPL_NOTE_HEADER + addendum + "\n"

        # Fence the agent's filesystem view. In `spec` mode the agent must not see
        # the acceptance tests — it grades against them if it can (incident 55), and
        # working-directory isolation never stopped a `cat` by absolute path. Hide
        # the test checkout, the per-run specs worktree, the whole orchestration repo
        # (its logs hold prior transcripts and e2e assertion text), and the arch repo
        # (every other run's solutions + the reference rungs). The claude-code harness
        # reads this and runs the agent under bwrap; fail-closed if bwrap is missing.
        # `tdd` mode is exempt — there the tests ARE the prompt, so hiding them is
        # moot. `--full-access` is also exempt BY DESIGN: it is the deliberately-
        # built validation rung (METHODOLOGY §5 step 1), where the agent is meant to
        # see the tests to produce a faithful implementation. Its separate
        # `spec-fullaccess` mode namespace keeps that data out of the spec-mode arms.
        if mode == "spec" and not dry_run and not full_access:
            hide = [str(specs_worktree), str(specs_root), str(EXPERIMENTS_ROOT), str(arch_root)]
            # Operator-supplied extra paths (other clones of the specifications or
            # implementations repositories on this machine): appended, never replacing
            # the runner's own list. The self-check names the paths to put here.
            extra = [p for p in os.environ.get("PACER_SANDBOX_EXTRA_HIDE", "").split(":") if p]
            if extra:
                print(f"Sandbox: also hiding {len(extra)} operator-listed path(s): {', '.join(extra)}")
            # Every other place on this machine that holds acceptance-suite information —
            # other clones of the three repositories, their results and logs, the log archive,
            # the cluster's batch logs — found on the host and hidden too. Until 2026-09-26 the
            # list named only this run's own paths, and four spec-mode runs read other runs'
            # results or e2e logs through clones it missed (METHODOLOGY 5.3). Probe roots: home
            # and the parents of this run's repositories (on the cluster, the shared workspace),
            # plus PACER_SANDBOX_PROBE_ROOTS. The in-sandbox self-check below re-probes the same
            # roots and fails closed if anything is still reachable.
            probe_roots = sorted({str(Path.home()), str(EXPERIMENTS_ROOT.parent), str(Path(specs_root).parent),
                                  str(Path(arch_root).parent)}
                                 | {p for p in os.environ.get("PACER_SANDBOX_PROBE_ROOTS", "").split(":") if p})
            os.environ["PACER_SANDBOX_PROBE_ROOTS"] = ":".join(probe_roots)
            suite_names = [p.name for p in (specs_worktree / "playwright" / "tests").glob("*.spec.ts")]
            auto = [r for r in discover_sensitive_roots(probe_roots, suite_names, keep_visible=[str(worktree)])
                    if not any(r == h or r.startswith(h.rstrip("/") + "/") for h in hide + extra)]
            if auto:
                print(f"Sandbox: also hiding {len(auto)} path(s) found holding suite information: {', '.join(auto)}")
            os.environ["PACER_SANDBOX_HIDE"] = ":".join(hide + extra + auto)
            # ~/.claude/projects is special: it holds FOREIGN transcripts (prior runs'
            # assertion text -> must be masked, incident 57) AND the agent's OWN live
            # session, which `claude -p --resume` re-hydrates on later calls. A --tmpfs
            # masks the first but is fresh-empty every bwrap invocation, so the session
            # from call 1 is gone by call 2 and every resume dies "No conversation
            # found", burning a verify for zero model work (§10). So mask it with a
            # per-run EMPTY writable dir instead: empty at start (no foreign
            # transcripts) but the same dir across the run's calls (own session
            # survives). It lives under the run's tmpdir and dies with the run.
            # FAIL-CLOSED: if it can't be made, abort rather than fall back to a
            # transcript-leaking real dir or a resume-breaking tmpfs.
            claude_projects = Path.home() / ".claude" / "projects"
            session_dir = Path(tmpdir) / "claude-session"
            try:
                session_dir.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise RuntimeError(
                    f"Refusing to run: could not create the per-run claude session dir "
                    f"{session_dir} ({e}). Without it the sandbox would either leak prior "
                    f"runs' transcripts (incident 57) or break --resume."
                ) from e
            os.environ["PACER_SANDBOX_SESSION_BIND"] = f"{session_dir}:{claude_projects}"
            # Prove the masking holds before spending a run behind it. Aborts if any
            # test file OR foreign transcript is reachable from inside the sandbox.
            print("Verifying the agent's sandbox hides the acceptance tests...")
            suite_files = [p.name for p in (specs_worktree / "playwright" / "tests").glob("*.spec.ts")]
            assert_tests_hidden(worktree / impl, suite_files)
        else:
            os.environ.pop("PACER_SANDBOX_HIDE", None)
            os.environ.pop("PACER_SANDBOX_SESSION_BIND", None)
            if full_access and not dry_run:
                print("FULL-ACCESS build: agent is NOT sandboxed (tests visible) — "
                      "validation rung, recorded as mode=" + mode_label + ", not a spec-mode result.")

        port = DEFAULT_PORTS.get(impl, 8000)

        if not dry_run:
            prepare_and_seed(
                worktree, impl, arch_root, specs_worktree, port, start_point, tmpdir,
            )

        # Snapshot the seeded database BEFORE the agent can touch it.
        #
        # The agent gets a full copy of the implementation directory, database
        # included — it needs one, or it cannot run the app to check its own
        # work. But whatever it does to that copy comes BACK: apply_isolated_
        # changes() copies the sandbox over the worktree wholesale. So the
        # database the migration and the e2e suite then run against was not the
        # one we seeded; it was whatever the agent left behind.
        #
        # That is catastrophic in two different directions, and both were live:
        #
        #   - An agent that recreated or re-seeded its copy hands back a database
        #     with no fixture users. Login then fails with a perfectly correct
        #     401, the entire suite cascades, and it reads as the agent having
        #     broken authentication. This is the "login cascade" that has been
        #     open for weeks, and it is exactly why it was NEVER reproducible by
        #     hand: reproducing it starts by seeding a fresh database, which is
        #     precisely the thing the pipeline was failing to do.
        #
        #   - An agent that ran its own migration in the sandbox hands back an
        #     ALREADY-MIGRATED database. apply_migration() then no-ops, and the
        #     migration is never exercised against pre-existing points data —
        #     the one thing this whole design exists to test. That is incident 25
        #     coming back through a different door.
        #
        # So: snapshot it here, restore it after the agent is done. The agent
        # develops against its own scratch database; the measurement is taken
        # against a pristine, seeded, baseline-shaped one. Seed first, migrate
        # second — for real this time.
        db_snapshot = None
        db_rel = DB_PATHS.get(impl)
        if not dry_run and db_rel:
            seeded_db = worktree / impl / db_rel
            if seeded_db.exists():
                db_snapshot = Path(tmpdir) / "seeded-pristine.db"
                shutil.copy2(seeded_db, db_snapshot)
                print(f"Snapshotted the seeded database ({seeded_db.stat().st_size} bytes) — the agent's copy is scratch.")

        # Shared between the broker (which detects a stall on the verify results it
        # serves) and run_streaming (which acts on it by stopping the harness). The
        # broker runs in its own thread; a threading.Event is the thread-safe hand-off.
        stall_event = threading.Event()

        if not dry_run:
            print("Isolating implementation directory (agent must not see sibling implementations or cross-experiment git history)...")
            isolated_dir = create_isolated_impl_dir(worktree, impl)
            broker = VerifyBroker(isolated_dir, specs_worktree, impl, port, db_snapshot, stall_event=stall_event)
            verify_port = broker.start()
            install_verify_script(isolated_dir, verify_port)
            print(f"Acceptance feedback available to the agent via ./verify.sh (results only — the tests stay outside the sandbox).")
        else:
            isolated_dir = worktree / impl

        print(f"Running {harness_name} harness...")
        agent_stats = telemetry.timed_run(
            harness,
            impl_dir=isolated_dir,
            model=model,
            prompt=prompt,
            dry_run=dry_run,
            max_turns=max_turns,
            timeout_s=timeout_s,
            stall_event=stall_event,
            # Fix 2 (model-time budget): give the harness a live view of the broker's
            # cumulative verify-blocked seconds, so `timeout_min` bounds MODEL time, not
            # wall. Only when a broker exists (spec mode, non-dry-run); the lambda is not
            # even constructed on the dry-run path, so `broker` need not be defined there.
            blocked_seconds=(None if dry_run else (lambda: broker.seconds)),
        )

        # The agent is done; nothing else in the pipeline talks to the model. Stop
        # the proxy here rather than leaking it into the test phase — and kill the
        # whole group, since a stray listener on the fixed port would silently
        # capture the NEXT run's calls and file them under the wrong run_id.
        if proxy_proc is not None:
            try:
                os.killpg(proxy_proc.pid, signal.SIGTERM)
                proxy_proc.wait(timeout=10)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proxy_proc.pid, signal.SIGKILL)

        verify_calls = None
        verify_seconds = None
        if not dry_run:
            verify_calls = broker.calls
            verify_seconds = round(broker.seconds, 1)
            broker.stop()
            print(
                f"The agent asked for acceptance feedback {verify_calls} time(s), "
                f"and waited {verify_seconds / 60:.1f} min for the answers."
            )
            # Wall-clock duration is one of the primary cost measures, and the
            # harness's clock cannot tell the model's thinking from a queue for our
            # broker. Say so out loud when the broker dominates, rather than leaving
            # a `timeout` in the data that looks like a model that could not finish.
            duration = (agent_stats or {}).get("duration_s") or 0
            if duration and verify_seconds / duration > 0.4:
                print(
                    f"  NOTE: {verify_seconds / duration * 100:.0f}% of this run's wall "
                    f"clock was spent inside the verify broker, not in the model. "
                    f"Read `agent.duration_s` for this run with that in mind — see "
                    f"`verify_seconds`.",
                    file=sys.stderr,
                )
            # Kill any process the agent left running (e.g. a dev server
            # started to test its own work) *before* copying files back --
            # avoids a race where a still-writing process is captured
            # mid-write, and avoids leaving it bound to a port the e2e
            # phase needs shortly after (see kill_processes_by_cwd()).
            kill_processes_by_cwd(isolated_dir)
            print("Applying agent's changes back onto the worktree...")
            apply_isolated_changes(isolated_dir, worktree, impl)
            remove_isolated_impl_dir(isolated_dir)

            # Restore the pristine seeded database over whatever the agent's copy
            # became. See the snapshot above for why this is not optional.
            if db_snapshot is not None:
                restored = worktree / impl / db_rel
                restored.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(db_snapshot, restored)
                # SQLite journal files the agent may have left behind would be
                # replayed over the restored database and undo the restore.
                for suffix in ("-wal", "-shm", "-journal"):
                    stray = Path(str(restored) + suffix)
                    if stray.exists():
                        stray.unlink()
                print("Restored the pristine seeded database — the migration must face the data we seeded, not the agent's.")

        diff_stat = telemetry.git_diff_stat(worktree, impl, start_point) if not dry_run else {}

        url = base_url or f"http://localhost:{port}"

        if not dry_run:
            print("Checking whether the code compiles...")
            compiled, compile_error = check_compiles(worktree, impl)
            if not compiled:
                print(f"Does not compile: {compile_error[:300]}", file=sys.stderr)

            migration_required = bool(spec_entry.get("requires_migration", False))
            migration_applied, migration_error = True, ""
            if compiled and migration_required:
                print("Applying migration to already-seeded pre-change data...")
                migration_applied, migration_error = apply_migration(worktree, impl)
                if not migration_applied:
                    print(f"Migration did not apply: {migration_error[:300]}", file=sys.stderr)

            if compiled:
                print("Starting server for e2e tests...")
                server_log = LOGS_ROOT / "servers" / f"{run_id}-{impl}.log"
                server_log.parent.mkdir(parents=True, exist_ok=True)
                try:
                    server_proc = start_server(worktree, impl, port, log_path=server_log)
                except RuntimeError as e:
                    # The server refusing to start is a RESULT, not a crash. Code
                    # that compiles but dies on boot is a real and interesting
                    # outcome — a migration that queries a column it never
                    # created will do exactly this — and it is one of the more
                    # informative things an agent can get wrong.
                    #
                    # It was raising, which killed the run before results.jsonl
                    # was written and discarded the whole measurement: the agent
                    # had already been paid for, the diff was already on disk, and
                    # the finding evaporated. Two runs were lost to this in the
                    # first real batch (pacer-go and pacer-java, both with
                    # migrations that crashed their app on startup — precisely the
                    # bug the experiment is meant to catch).
                    print(f"Server did not start: {e}", file=sys.stderr)
                    e2e = {
                        "pass": 0, "fail": 0, "skipped": 0, "pass_rate": 0.0,
                        "failed_tests": ["(server did not start)"],
                        "tests": [],
                        "server_did_not_start": True,
                        "server_log_path": str(server_log),
                        "load_before": system_load(), "load_after": system_load(),
                    }
                else:
                    try:
                        print("Running e2e tests...")
                        e2e = run_e2e_tests(url, specs_worktree)
                    finally:
                        stop_server(server_proc)
                    e2e["server_log_path"] = str(server_log)
                    e2e["server_did_not_start"] = False
            else:
                # Don't waste ~120s waiting for a server that can't possibly
                # start — every test would fail anyway. Report it as such
                # rather than silently degrading to a slow, uninformative
                # all-fail e2e result.
                e2e = {"pass": 0, "fail": 0, "pass_rate": 0.0, "failed_tests": ["(skipped: code does not compile)"]}
        else:
            compiled, compile_error = True, ""
            migration_required, migration_applied, migration_error = False, True, ""
            e2e = {"pass": 0, "fail": 0, "pass_rate": 0.0, "failed_tests": []}

        print("Collecting codebase metrics...")
        codebase = collect_metrics(worktree, impl)

        # Archival must not be able to destroy a measurement. Everything above
        # this point is irreversible and paid for — the agent has run, tokens are
        # spent, the e2e suite has executed — while archival is just git. When it
        # raised (a missing committer identity, exit 128), it took the whole run
        # down *before* results.jsonl was ever written, discarding the complete
        # telemetry of a run that had actually succeeded. Record the failure and
        # keep the data instead.
        print("Archiving to git...")
        archive_error = None
        try:
            sha = archive_run(worktree, arch_root, branch, tag, run_tag, impl, model, harness_name, mode_label, spec_id, dry_run, start_point)
        except Exception as e:
            sha, archive_error = None, f"{type(e).__name__}: {e}"
            print(f"ARCHIVAL FAILED: {archive_error}", file=sys.stderr)
            print("Recording the result anyway — the measurement is real, only the git archive is missing.", file=sys.stderr)

        record = {
            "run_id": run_id,
            "impl": impl,
            "harness": harness_name,
            "harness_version": harness_version,
            "model": model,
            "mode": mode_label,
            "spec": spec_id,
            "spec_dir": spec_entry["dir"],
            "max_turns": max_turns,
            "timeout_min": timeout_s // 60,
            # How often the agent asked the acceptance suite how it was doing.
            # Zero is a real and interesting answer.
            # What the wire says, independent of what the harness claims. See
            # proxy_calls_for(). Absent when the run did not go through the proxy.
            "upstream": proxy_calls_for(run_id) or None,
            "proxy": {"upstream": proxy_upstream, "provider_order": proxy_order,
                      "quantizations": proxy_quants,
                      "only_model": proxy_only_model} if proxy_upstream else None,
            "verify_calls": verify_calls,
            # Seconds the agent spent BLOCKED on the broker. Subtract from
            # `agent.duration_s` to get the model's own wall clock; a `timeout` with
            # a large value here is a queue, not a failure to converge.
            "verify_seconds": verify_seconds,
            # Operator-declared run parameters (--param k=v): quantization,
            # reasoning effort, temperature, provider routing, anything else
            # that characterizes this run but that a git ref can't carry.
            #
            # DECLARED, NOT ENFORCED. The pipeline records these verbatim and
            # does not verify them — it does not pass them to the harness, so a
            # value here describes how the operator configured the model or
            # endpoint out-of-band, not something this code made true. The
            # verified counterpart is `agent.model_resolved`, which is whatever
            # the provider actually reports back.
            "params": params,
            # The per-implementation note this run's prompt carried, verbatim, or None.
            # Recorded rather than left implicit because it makes the arm's prompt differ
            # from the other stacks' on the same specification: two rows are only
            # prompt-comparable if this field matches. Text AND hash — the hash so a
            # changed wording is detectable at a glance, the text so the row stays
            # readable without checking out the matching experiments_commit.
            "prompt_addendum": ({
                "impl": impl,
                "sha256": hashlib.sha256(addendum.encode()).hexdigest(),
                "text": addendum,
            } if addendum else None),
            "branch": branch,
            "tag": tag,
            "run_tag": run_tag,
            "start_point": start_point,
            "start_point_fallback": resumed.fallback,
            "start_point_reason": resumed.reason,
            # Campaign namespace (None for the original frozen campaign) and, for
            # replications, which frozen run this row re-measures plus the SHA the
            # start-point tag resolved to at run time (tags can move, SHAs cannot).
            "campaign": campaign,
            "replicates": replicate_of,
            "start_point_commit": (subprocess.run(
                ["git", "rev-parse", f"{start_point}^{{commit}}"], cwd=arch_root,
                capture_output=True, text=True).stdout.strip() or None) if replicate_of else None,
            "commit": sha,
            "archive_error": archive_error,
            "specs_ref": specs_ref,
            "specs_commit": specs_commit,
            "experiments_commit": experiments_commit,
            "host": telemetry.host_info(),
            "agent": agent_stats,
            "diff": diff_stat,
            # T6: flag (don't reject) a run that changed NOTHING. An agent that
            # issued no successful edit currently looks like an ordinary failed run;
            # this makes "it never touched the code" a first-class, queryable fact.
            # None on a dry run (no diff computed).
            "empty_diff": (diff_stat.get("files_changed", 0) == 0) if diff_stat else None,
            "e2e": e2e,
            "compiled": compiled,
            "compile_error": compile_error[:1000] if not compiled else None,
            "migration_required": migration_required,
            "migration_applied": migration_applied if migration_required else None,
            "migration_error": migration_error[:1000] if (migration_required and not migration_applied) else None,
            "codebase": codebase,
        }

        # A run in which the agent never produced a single event is not a result.
        # The provider did not answer; nothing was measured. Recording it would put
        # an outage into the dataset dressed as a finding about the model — and it
        # would be indistinguishable from one, since both look like
        # `termination_reason: timeout, turns: 0`. Six runs went that way overnight
        # before this check existed.
        # Did the kernel kill anything for memory between the start of this run and
        # here? The harness reports it for its own phase; this catches the rest of
        # the pipeline — the server under test, the migration, the browser workers.
        oom_at_end = oom_kill_count()
        oom_during_run = (
            agent_stats.get("termination_reason") == "oom_killed"
            or (oom_at_start >= 0 and oom_at_end > oom_at_start)
        )
        # Name what was killed (F33). Recorded only when the kernel log could be read;
        # routing is unchanged: any OOM kill during the run is still infrastructure.
        victims = oom_victims(uptime_at_start, kernel_uptime()) if oom_during_run else None
        if victims is not None:
            record["oom_victims"] = victims

        # The model server stopped answering during this run (F32): a request it
        # answered 5xx after ~30 min. The harness cannot tell this apart from a slow
        # model; claude-code and pi then end as `timeout` or `no_progress`, and the row
        # went to the dataset as the model's result. Filed as infrastructure, whatever
        # the harness's own termination says. Absent when no server log was provided.
        hangs = model_server_hangs(server_log, server_log_offset)
        if hangs is not None:
            record["model_server_hangs"] = hangs
        model_server_hang = bool(hangs)

        # A run in which the agent never produced a single event is not a result.
        # The provider did not answer; nothing was measured. Recording it would put
        # an outage into the dataset dressed as a finding about the model — and it
        # would be indistinguishable from one, since both look like
        # `termination_reason: timeout, turns: 0`. Six runs went that way overnight
        # before this check existed.
        #
        # An OOM kill is the same mistake wearing different clothes, and it very
        # nearly went into the data the same way: a SIGKILLed agent comes back with
        # returncode -9, which the harnesses classified as `error` — the model tried
        # and failed. It didn't. The machine did.
        no_output = agent_stats.get("termination_reason") == "no_output"
        killed_externally = agent_stats.get("termination_reason") == "killed_externally"
        provider_error = agent_stats.get("termination_reason") == "provider_error"
        # The CLI ended in error before the model ever answered (claude_code_harness):
        # the same class as no_output, caught one step earlier. check_run.py already
        # counted it as infrastructure; the row itself went to the dataset until now.
        harness_refused = agent_stats.get("termination_reason") == "harness_refused"

        # The same outage, one layer further out: the harness does emit events, but
        # every one of them is a failed request. The proxy sees it; the harness
        # reports `no_progress` after its resumes, which reads like the model giving
        # up. On 2026-09-23 two runs recorded 44/44 upstream calls as HTTP 429
        # (DeepInfra's shared pool, engine_overloaded) and 0 tokens — and went into
        # the dataset with the start point's e2e score. Runs where most calls were
        # refused are not clean either: the agent spent its budget waiting on
        # retries and resumes, so the result says as much about the provider's load
        # as about the model.
        upstream = record.get("upstream") or {}
        api_calls = upstream.get("api_calls") or 0
        # Only refusals count: rate limits, server errors, timeouts. Claude Code's side
        # calls draw a 404 (token counting) and a 400 (unsupported response_format) on
        # every OpenRouter run; those are the CLI's, harmless, and in all 162 DeepSeek
        # rows.
        upstream_errors = sum(1 for e in upstream.get("errors") or []
                              if re.match(r"HTTP (429|5\d\d)", e) or "timed out" in e.lower())
        upstream_refused = api_calls > 0 and (
            not upstream.get("total_tokens")
            or upstream_errors / api_calls >= UPSTREAM_ERROR_SHARE_INVALID
        )

        infrastructure_failure = (no_output or oom_during_run or killed_externally or provider_error
                                  or harness_refused or upstream_refused or model_server_hang)

        if oom_during_run:
            record["invalid_reason"] = (
                f"the kernel OOM killer fired during this run "
                f"({oom_at_end - max(oom_at_start, 0)} kill(s) between start and finish). "
                "The agent, the app under test, or a browser worker was killed for "
                "memory. Infrastructure failure, not a measurement."
                + (" Killed: " + ", ".join(f"{v['name']} (pid {v['pid']})" for v in victims) + "."
                   if victims else " Victim not in the kernel log." if victims == [] else "")
            )
        elif killed_externally:
            record["invalid_reason"] = (
                "the harness was SIGKILLed mid-run by something that was neither this "
                "pipeline's own timeout/max_turns logic nor the kernel OOM killer (the "
                "kernel's oom_kill counter did not move). Cause not yet identified. The "
                "agent was cut off mid-step, so whatever the tests say, they are not "
                "saying it about the model."
            )
        elif no_output:
            record["invalid_reason"] = (
                "the harness produced no output at all — the model/provider was not "
                "answering. Infrastructure failure, not a measurement."
            )
        elif harness_refused:
            record["invalid_reason"] = (
                "the harness ended in error before the model ever answered "
                f"({str(agent_stats.get('error_message') or '')[:200]}). "
                "Infrastructure failure, not a measurement."
            )
        elif provider_error:
            record["invalid_reason"] = (
                "the agent's last session ended on an API error its harness gave up on "
                f"({str(agent_stats.get('error_message') or '')[:200]}). The server or provider "
                "stopped answering mid-run; the code was graded where the outage left it. "
                "Infrastructure failure, not a measurement."
            )
        elif upstream_refused:
            record["invalid_reason"] = (
                f"the upstream provider refused {upstream_errors} of {api_calls} API calls "
                f"({upstream.get('total_tokens') or 0} tokens served). The agent spent the run "
                "on retries and resumes, not on the task. Infrastructure failure, not a "
                "measurement."
            )
        elif model_server_hang:
            record["invalid_reason"] = (
                f"the model server answered {hangs} request(s) with a 5xx after ~30 minutes: it "
                "stopped serving during the run (status doc F32). The harness ended as "
                f"`{agent_stats.get('termination_reason')}`, which reads like the model's result; "
                "the agent was waiting on a dead server. Infrastructure failure, not a measurement."
            )

        if not dry_run:
            target = invalid_file if infrastructure_failure else results_file
            target.parent.mkdir(parents=True, exist_ok=True)
            portable_paths(record)
            with open(target, "a") as f:
                f.write(json.dumps(record) + "\n")
            if oom_during_run:
                print(
                    "\nINFRASTRUCTURE FAILURE: this machine ran out of memory during "
                    "the run and the kernel killed something.\n"
                    "Whatever the tests say, they are not saying it about the model.\n"
                    f"Recorded in {invalid_file.name}, NOT in the dataset.",
                    file=sys.stderr,
                )
            elif no_output:
                print(
                    "\nINFRASTRUCTURE FAILURE: the harness produced no output at all. "
                    "The model or provider is not answering.\n"
                    f"Recorded in {invalid_file.name}, NOT in the dataset.",
                    file=sys.stderr,
                )
            elif provider_error:
                print(
                    "\nINFRASTRUCTURE FAILURE: the agent's last session ended on an API error.\n"
                    f"Recorded in {invalid_file.name}, NOT in the dataset.",
                    file=sys.stderr,
                )
            elif upstream_refused:
                print(
                    f"\nINFRASTRUCTURE FAILURE: the provider refused {upstream_errors} of "
                    f"{api_calls} API calls.\n"
                    f"Recorded in {invalid_file.name}, NOT in the dataset.",
                    file=sys.stderr,
                )

        cost = agent_stats.get("cost_usd")
        cost_str = f"${cost:.3f}" if isinstance(cost, (int, float)) else "unknown"
        total = e2e["pass"] + e2e["fail"] + e2e.get("skipped", 0)
        print(
            f"\nResult: e2e={e2e['pass']}/{total} passed"
            + (f", {e2e['skipped']} skipped" if e2e.get("skipped") else "")
            + f"  compiled={compiled}  cost={cost_str}"
        )
        print(f"Archived: {sha[:8]}  branch={branch}" if sha else "NOT ARCHIVED (see error above)")
        if not dry_run and not infrastructure_failure:
            print(f"Appended to {results_file}")

        # The milestone moves only now that the run is graded and routed, and only for a
        # run that went to the dataset (see archive_run). Best-effort like archival: a
        # failure here must not lose the row already written above.
        if not dry_run and sha and not infrastructure_failure:
            try:
                advance_milestone(tag, sha, run_tag, arch_root)
            except Exception as e:
                print(f"MILESTONE NOT MOVED ({type(e).__name__}: {e}); run tag {run_tag} "
                      f"holds the commit, set the milestone by hand.", file=sys.stderr)
        elif not dry_run and sha:
            print(f"Milestone {tag} not moved: this run is an infrastructure failure.")

        # Both create_*_worktree() calls above run unconditionally (even in
        # --dry-run), so both cleanups must too — without it, git's worktree
        # metadata (.git/worktrees/<name>) is orphaned once the
        # TemporaryDirectory below deletes the actual directory.
        remove_worktree(worktree, arch_root)
        remove_specs_worktree(specs_worktree, specs_root)


def parse_params(pairs: list[str]) -> dict[str, str]:
    params: dict[str, str] = {}
    for pair in pairs:
        if "=" not in pair:
            sys.exit(f"--param expects KEY=VALUE, got {pair!r}")
        key, value = pair.split("=", 1)
        params[key.strip()] = value.strip()
    return params


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run one Pacer experiment.")
    parser.add_argument("--impl", required=True)
    parser.add_argument("--model", required=True, help="Model id/string passed through to the harness as-is (form varies by harness; see the harness module docstrings)")
    parser.add_argument("--mode", required=True, choices=["spec", "tdd"])
    parser.add_argument("--spec", required=True, help="Which spec to implement, by id (see scripts/specs.yaml — e.g. 001)")
    parser.add_argument("--harness", required=True, choices=sorted(HARNESSES), help="Required: which coding agent to drive (scripts/harnesses/).")
    parser.add_argument("--max-turns", type=int, default=None, help="Override the spec's own turn cap (specs.yaml). Normally leave unset — the spec carries it. A runaway-loop backstop, not a work budget.")
    parser.add_argument("--timeout-min", type=int, default=None, help="Override the spec's own wall-clock budget in minutes (specs.yaml). The real bound on a run. Normally leave unset.")
    parser.add_argument(
        "--param", action="append", default=[], metavar="KEY=VALUE",
        help="Record a run parameter a git ref can't carry (quantization=q4_k_m, "
             "reasoning_effort=high, temperature=0.2, provider=openrouter). Repeatable. "
             "DECLARED, NOT ENFORCED: written verbatim to results.jsonl, never passed "
             "to the harness — describe how you configured the model, don't expect this "
             "to configure it.",
    )
    parser.add_argument("--arch-root", default=str(DEFAULT_ARCH_ROOT), help="Path to pacer-architectures (default: sibling dir)")
    parser.add_argument("--specs-root", default=str(DEFAULT_SPECS_ROOT), help="Path to pacer-specifications (default: sibling dir)")
    parser.add_argument("--specs-ref", default=None, help="pacer-specifications git ref to pin for this run. DEFAULTS TO THE SPEC'S OWN `specs_ref` in specs.yaml — the frozen tag that spec is graded against — because `main` moves and would grade a run against tests for changes it was never given. Override only to deliberately re-grade against a different suite. The exact resolved commit is always recorded in results.jsonl.")
    parser.add_argument("--proxy-upstream", help="Route the harness through scripts/llm_proxy.py to this upstream (e.g. https://openrouter.ai/api/v1, or http://HOST:PORT/v1 for ollama/vLLM). The runner starts the proxy with this run's run_id, so every API call joins back to this record. The harness is pointed at --proxy-port by environment (ANTHROPIC_BASE_URL / PACER_PI_BASE_URL).")
    parser.add_argument("--proxy-port", type=int, default=DEFAULT_PROXY_PORT)
    parser.add_argument("--proxy-provider-order", help="OpenRouter providers to pin, comma-separated")
    parser.add_argument("--proxy-quantizations", help="OpenRouter quantisations to allow, comma-separated")
    parser.add_argument(
        "--proxy-only-model", nargs="?", const="", default=None, metavar="MODEL",
        help="Make the proxy refuse any request for a model other than this one. Bare "
             "(no value) means --model, which is what you want: the run record names one "
             "model, and a CLI that quietly reaches for a second one for side jobs or a "
             "subagent would otherwise have those calls measured as if they were it.",
    )
    parser.add_argument("--base-url", help="Override BASE_URL for e2e tests")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--spec-dir",
        help="Override the specification directory specs.yaml names for this spec. ONLY for "
             "a treatment that deliberately restructures the specs tree — the P4 injection "
             "H5 merges specs 002-005 into one directory, so specs.yaml's path for 002 does "
             "not exist on that branch and the run would abort here. The override is "
             "recorded in the row as spec_dir, so what was actually delivered stays "
             "readable; specs.yaml is not edited and every other arm keeps its pinned path.",
    )
    parser.add_argument(
        "--campaign", metavar="NAME",
        help="Run inside a named campaign: rows go to results/NAME.jsonl, all git refs "
             "are prefixed NAME/, and the frozen dataset and its refs are never touched. "
             "Use for anything after the freeze: a new model, a new stack, a new spec, or "
             "a throwaway trial you may delete (the file and the NAME/ refs). Cumulative "
             "start points resolve within the campaign, then fall back to the shared "
             "reference arm as usual.",
    )
    parser.add_argument(
        "--replicate-of", metavar="RUN_ID",
        help="Record this run as a REPLICATION of a frozen run (implies --campaign "
             "replication unless another campaign is given): `replicates` and "
             "`start_point_commit` are recorded. Requires --start-point set to the "
             "original run's recorded start point. Driven by scripts/replicate.py.",
    )
    parser.add_argument("--start-point", help="Override the auto-resolved start point (normally the previous spec's tag, or 'baseline' for the first). Use 'baseline' to force a fresh, independent retry of a spec instead of resuming from wherever this branch currently is -- e.g. when redoing a run an infrastructure bug corrupted, so the redo isn't contaminated by the agent's own prior attempt.")
    parser.add_argument("--full-access", action="store_true", help="Deliberately-built validation rung (METHODOLOGY §5 step 1): run spec mode WITHOUT the filesystem sandbox, so the agent may read the acceptance tests to produce a faithful implementation. Recorded under a separate `spec-fullaccess` mode namespace so it never collides with, or seeds, a spec-mode arm. Use ONLY to validate that a (re-cut) suite is satisfiable; never for a capability measurement.")
    args = parser.parse_args()

    # Offer this process and everything it spawns — the harness, the JVM, the Next
    # dev server, the browser workers — to the OOM killer ahead of anything else on
    # the box. The kernel picks its victim mostly by resident size, and on this
    # machine the biggest single process is usually the operator's *supervising*
    # session, not the workload. Twice it has chosen exactly that: the session died
    # and the experiment carried on, which is precisely backwards. A lost run is
    # cheap, correctly detected (see oom_kill_count above) and quarantined; a lost
    # session is expensive and silent.
    volunteer_as_oom_victim()

    with pipeline_lock():
        run_experiment(
            impl=args.impl,
            model=args.model,
            mode=args.mode,
            spec_id=args.spec,
            harness_name=args.harness,
            max_turns=args.max_turns,
            timeout_min=args.timeout_min,
            params=parse_params(args.param),
            arch_root=Path(args.arch_root),
            specs_root=Path(args.specs_root),
            specs_ref=args.specs_ref,
            proxy_upstream=args.proxy_upstream,
            proxy_port=args.proxy_port,
            proxy_order=args.proxy_provider_order,
            proxy_quants=args.proxy_quantizations,
            # `--proxy-only-model` with no value means "the model this run is about".
            proxy_only_model=(args.model if args.proxy_only_model == "" else args.proxy_only_model),
            dry_run=args.dry_run,
            base_url=args.base_url,
            force_start_point=args.start_point,
            replicate_of=args.replicate_of,
            campaign=args.campaign,
            spec_dir_override=args.spec_dir,
            full_access=args.full_access,
        )
