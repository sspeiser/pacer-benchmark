"""Shared helpers for harness implementations. Not part of the public interface."""

from __future__ import annotations

import contextlib
import os
import re
import selectors
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

# The literal that means "let the provider decide" for a window or output cap.
# Spelled out rather than implied by an unset variable, so a row can distinguish
# "deliberately the provider's default" from "nobody stated it" — the distinction
# 547 claude-code rows lack (findings/2026-08-05-the-context-window-is-not-in-the-
# model-name.md).
PROVIDER_DEFAULT = "provider-default"

LOGS_ROOT = Path(__file__).resolve().parents[2] / "logs"


def sandbox_command(cmd: list[str], chdir: Path) -> list[str]:
    """
    Wrap an agent command so it runs in a mount namespace that MASKS every path
    in $PACER_SANDBOX_HIDE (colon-separated) behind an empty tmpfs.

    The acceptance tests are not in the agent's working directory — the
    VerifyBroker deliberately keeps them out — but they are still on the same
    filesystem, and the agent runs as this user with a shell. So it can, and
    demonstrably did, read them by absolute path (`cat /…/pacer-specifications/…`,
    `find / -name '*.spec.ts'`) and implement to the tests instead of the spec
    (METHODOLOGY §10 incident 55; the django spec-003 78/0/0 that turned a real
    gap into a pass by reading `10-instructor-test-dates.spec.ts`). Working-
    directory isolation never sandboxed the filesystem; this does.

    Isolate the AGENT, not the tests: the tests always exist somewhere for the
    broker to run. bwrap gives the agent's process a mount namespace in which
    the test checkout, the per-run specs worktree, and the whole orchestration
    tree simply do not exist — `/…/pacer-specifications` becomes an empty directory.
    Unprivileged (user namespaces), so no root and no daemon. The verify path is
    untouched: `./verify.sh` talks to the broker over a localhost port, which the
    shared network namespace still reaches.

    FAIL-CLOSED. If paths are set to hide but bwrap is missing, this raises rather
    than run the agent unsandboxed — an unsandboxed spec run produces data that
    cannot be trusted, which is worse than no run. Clear PACER_SANDBOX_HIDE to
    deliberately opt out (e.g. a tdd run, where the tests ARE the prompt).
    """
    hide = [p for p in os.environ.get("PACER_SANDBOX_HIDE", "").split(":") if p]
    # "hostdir:containerpath" — a per-run EMPTY writable dir to bind over a path that
    # must be masked from FOREIGN content but persist the agent's OWN writes across the
    # run's calls. Used for ~/.claude/projects: it holds prior runs' transcripts (which
    # embed the hidden tests' assertion text -> must be masked, incident 57) AND the
    # agent's live session, which `claude -p --resume` needs to still exist on the
    # SECOND call. A --tmpfs masks the foreign content but is fresh-empty every bwrap
    # invocation, so the session written on call 1 is gone on call 2 and every --resume
    # dies with "No conversation found" — burning a verify for zero model work
    # (METHODOLOGY §10). A host-backed bind is empty at run start (no foreign
    # transcripts) yet the same dir on every call (own session survives).
    session_bind = os.environ.get("PACER_SANDBOX_SESSION_BIND", "")
    if not hide and not session_bind:
        return cmd
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise RuntimeError(
            "PACER_SANDBOX_HIDE is set but bwrap (bubblewrap) is not installed. "
            "Refusing to run the agent unsandboxed: it could read the hidden "
            "acceptance tests by absolute path and grade against them. Install "
            "bubblewrap (`apt install bubblewrap`), or clear PACER_SANDBOX_HIDE to "
            "run without isolation on purpose."
        )
    # A private empty /tmp: the host's /tmp accumulates copies of test files
    # (prior sandboxes, manual debugging, scratchpads) that a `find /tmp` would
    # surface. The agent needs a writable /tmp but never the host's contents.
    # --unshare-pid: the agent gets its own PID namespace, so it can only see and
    # signal its own processes.
    #
    # Added 2026-08-03 (findings/2026-08-03-agent-pkill-kills-the-runner.md). Without
    # it the mount namespace hid the tests while `--proc /proc` in the HOST's PID
    # namespace still showed the agent every process on the machine — and the agent
    # routinely runs `pkill -f <pattern>` to restart its own dev server (72 of 324
    # transcripts in one campaign). `pkill -f` matches full command lines, and the
    # runner's contains `--impl pacer-next`, so `pkill -f next` SIGTERMed the process
    # measuring it. That is the "killed by unidentified external signals" this
    # repository has been recording since the first generation.
    #
    # Measured, not assumed: with the same bwrap arguments the sandbox saw 238
    # processes and its pkill killed a target outside; with --unshare-pid it saw 5 and
    # the target survived.
    #
    # It goes FIRST so the --proc mount below lands in the new namespace. One
    # behavioural change to know about: a background server the agent starts no longer
    # outlives its `claude` invocation, because the namespace dies with bwrap — so a
    # server started before a `--resume` is gone after it. That is cleaner (it is what
    # kill_processes_by_cwd() had to clean up afterwards) but it is a change, which is
    # why this landed at a batch boundary and is recorded in METHODOLOGY.
    args = [bwrap, "--unshare-pid",
            "--bind", "/", "/", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for p in hide:
        # --tmpfs overlays an empty tmpfs at p even though / is already bound
        # there; a later mount wins. The path must exist on the host for bwrap to
        # mount over it — every path we hide does (it is what we are hiding).
        args += ["--tmpfs", p]
    if session_bind:
        # Applied AFTER the --tmpfs hides so a later mount wins if paths overlapped.
        # The host dir must exist (the caller creates it, empty, per run) — bwrap
        # binds it read-write over the container path.
        host, _, cont = session_bind.partition(":")
        args += ["--bind", host, cont]
    # Restore the agent's OWN working directory over the /tmp tmpfs.
    #
    # The working dir (the isolated impl copy in a real run, the worktree impl dir
    # in the self-check) lives under /tmp, because tempfile puts it there. The
    # `--tmpfs /tmp` above masks the host's /tmp to hide stray test-file copies —
    # but it also masks the working dir itself, so bwrap could not even chdir into
    # it ("Can't chdir to …: No such file or directory"). Found the first time the
    # sandbox ran in this generation (2026-07-22, step 3b); full-access bypasses
    # the sandbox, so nothing had exercised this path.
    #
    # Bind just that one directory back, last, so it wins over the tmpfs. Only the
    # working dir is restored — its /tmp siblings (the specs worktree among them)
    # stay masked, which is the whole point — and assert_tests_hidden runs from
    # inside this exact arrangement to prove the tests are still unreachable. A
    # working dir NOT under /tmp makes this a harmless re-bind of a visible path.
    args += ["--bind", str(chdir), str(chdir)]
    args += ["--chdir", str(chdir), "--"]
    return args + cmd


# Files that carry acceptance-suite information besides the suite itself: other runs'
# per-test results (results/ledger/replication rows embed every test title with its
# outcome), graded e2e logs (Playwright output with titles, errors and spec line numbers),
# the log archive and the cluster's per-batch logs. Four spec-mode runs read such files
# through clones the hide list did not name (findings 2026-09-26 F20; METHODOLOGY 5.3).
SENSITIVE_FIND_CLAUSE = (
    r"\( -name results.jsonl -o -name invalid_runs.jsonl -o -name replication.jsonl"
    r" -o -name replication-invalid.jsonl -o -name log-manifest.jsonl -o -name e2e-test-universe.json"
    r" -o -name e2e.log.gz -o -path '*/logs/e2e-runs/*.log' -o -path '*/hpc-batches/*' \)"
)
PRUNE_CLAUSE = r"\( -name node_modules -o -name .git -o -name .venv -o -name site-packages -o -name .cache -o -name .npm -o -name .nvm \) -prune -o"


def _sensitive_root(path: str) -> str:
    """The directory to hide for one sensitive file: the repository or archive it sits in."""
    for marker in ("/playwright/", "/results/", "/logs/e2e-runs/"):
        if marker in path:
            return path.split(marker)[0]
    if path.endswith("/e2e.log.gz"):  # <archive>/<run_id>/e2e.log.gz
        return str(Path(path).parent.parent)
    return str(Path(path).parent)


def discover_sensitive_roots(probe_roots: list[str], suite_spec_files: list[str] | None,
                             keep_visible: list[str], maxdepth: int = 8) -> list[str]:
    """Find, on the HOST, every directory that holds acceptance-suite information (suite
    files by name, results rows, e2e logs, log archives, batch logs) under probe_roots, and
    return the roots to hide. A root that contains a keep_visible path (the agent's own
    working copy) is not returned; the in-sandbox self-check then fails closed if it leaks."""
    names = ""
    if suite_spec_files:
        names = " -o " + " -o ".join(f"-name '{n}'" for n in sorted(set(suite_spec_files)))
    roots_arg = " ".join(f"'{r}'" for r in probe_roots if r and Path(r).is_dir())
    if not roots_arg:
        return []
    clause = SENSITIVE_FIND_CLAUSE[:-3] + names + r" \)"
    cmd = f"find {roots_arg} -maxdepth {maxdepth} {PRUNE_CLAUSE} {clause} -print 2>/dev/null"
    # Stream the whole listing (an archive alone yields thousands of hits; truncating it
    # hid a second archive in the first test) and reduce to roots as it comes.
    res = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=900)
    found: set[str] = set()
    for line in res.stdout.splitlines():
        root = _sensitive_root(line.strip())
        if any(k == root or k.startswith(root.rstrip("/") + "/") for k in keep_visible):
            continue
        if root in ("/", str(Path.home())):
            continue
        found.add(root)
    # Clones and worktrees of the benchmark's own repositories, recognised by their remote:
    # an implementations clone holds no test file but every run tag, i.e. other models'
    # solutions to the same specification; an orchestration clone holds rows and logs.
    git_cmd = (f"find {roots_arg} -maxdepth 5 \\( -name node_modules -o -name .venv \\) -prune -o "
               r"-name .git -print 2>/dev/null")
    gres = subprocess.run(["bash", "-c", git_cmd], capture_output=True, text=True, timeout=300)
    for g in gres.stdout.splitlines():
        gp = Path(g.strip())
        try:
            if gp.is_file():  # worktree: "gitdir: <main>/.git/worktrees/<name>"
                cfg = Path(gp.read_text().split("gitdir:", 1)[1].strip()).parent.parent / "config"
            else:
                cfg = gp / "config"
            text = cfg.read_text(errors="replace")
        except (OSError, IndexError):
            continue
        if re.search(r"url\s*=.*pacer-(architectures|experiments|specifications)", text):
            root = str(gp.parent)
            if not any(k == root or k.startswith(root.rstrip("/") + "/") for k in keep_visible) \
                    and root not in ("/", str(Path.home())):
                found.add(root)
    # keep only outermost roots
    out = sorted(found)
    return [r for r in out if not any(r != o and r.startswith(o.rstrip("/") + "/") for o in out)]


def assert_tests_hidden(chdir: Path, suite_spec_files: list[str] | None = None) -> None:
    """
    Prove, from INSIDE the exact sandbox the agent will use, that the acceptance
    tests are unreachable — every run, not once at setup. Turns "we configured
    masking" into "we verified masking held this time," which is the claim a
    result needs to stand on. Blocklist masking is only as complete as the list of
    places a test file might sit; this catches a copy the list missed.

    The authoritative signal: the agent's isolated implementation copy contains no
    Playwright spec files, so ANY `*.spec.ts` reachable from inside the sandbox is
    a leak. A bounded search of the directories where copies actually turn up
    (home, tmp, var, opt, srv, root — /tmp is a private tmpfs so this also proves
    that took). If one is found, raise; the caller aborts rather than grade a run
    that may have been test-peeked.

    ALSO checks for foreign session transcripts. `~/.claude/projects/**/*.jsonl`
    embeds the assertion text of tests from PRIOR runs, and is now masked with a
    per-run EMPTY bind (not a --tmpfs) so the agent's own --resume session survives
    the run. That bind must be empty of OTHER runs' transcripts at run start — this
    check is what proves the bind held rather than the real, transcript-laden dir
    leaking through. (The self-check runs before the agent, so the run's own session
    does not exist yet; any `.claude/projects/**/*.jsonl` seen here is foreign.)
    """
    if not (os.environ.get("PACER_SANDBOX_HIDE") or os.environ.get("PACER_SANDBOX_SESSION_BIND")):
        return
    # What counts as a leak is a copy of THIS benchmark's suite: probe for the
    # suite's own spec-file names. The earlier `*.spec.ts` wildcard was correct
    # on a dedicated campaign machine and wrong on any other: a Playwright
    # template in an unrelated tool's plugin directory (~/.codex/..., 2026-09-22)
    # tripped it and blocked every run. If the caller cannot name the suite
    # files (no specs worktree yet), the wildcard stays as the fail-closed default.
    if suite_spec_files:
        names = " -o ".join(f"-name '{n}'" for n in sorted(set(suite_spec_files)))
        spec_clause = f"\\( {names} \\)"
    else:
        spec_clause = "-name '*.spec.ts'"
    # Report EVERY reachable copy (up to 20), not the first: a machine with several
    # clones of the specifications repository needs the whole list to hide them.
    # Also every root the runner probed on the host (the parents of its own repositories:
    # on the cluster the shared workspace), and the other files that carry suite information.
    extra_roots = " ".join(f"'{r}'" for r in os.environ.get("PACER_SANDBOX_PROBE_ROOTS", "").split(":") if r)
    probe = (
        f"f=$(find /home /tmp /var /opt /srv /root {extra_roots} -maxdepth 12 {PRUNE_CLAUSE} \\( {spec_clause} -o "
        r"\( -path '*/.claude/projects/*' -name '*.jsonl' \) -o " + SENSITIVE_FIND_CLAUSE + r" \) -print 2>/dev/null | head -20); "
        'if [ -n "$f" ]; then echo "$f" | sed "s|^|LEAK:|"; else echo CLEAN; fi'
    )
    cmd = sandbox_command(["bash", "-c", probe], chdir)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if "LEAK:" in res.stdout:
        leaks = [l[5:] for l in res.stdout.splitlines() if l.startswith("LEAK:")]
        # Suggest the directories to hide: the repository root above playwright/tests.
        roots = sorted({_sensitive_root(l) for l in leaks})
        raise RuntimeError(
            "Sandbox self-check FAILED: the acceptance suite (or a foreign session transcript) "
            "is reachable from inside the agent's sandbox:\n  " + "\n  ".join(leaks) +
            "\nRefusing to run; a result graded here could be test-peeked. Other clones of the "
            "specifications repository on this machine must be hidden: export\n  "
            "PACER_SANDBOX_EXTRA_HIDE=" + ":".join(roots) +
            "\nor remove them. (The runner hides its own --specs-root, worktrees and repositories automatically.)"
        )
    if "CLEAN" not in res.stdout:
        raise RuntimeError(f"Sandbox self-check did not complete: {res.stdout!r} {res.stderr!r}")

# Hard wall-clock ceiling for one harness invocation. Added 2026-07-10 after
# a real pilot run against pacer-go (pi + qwen3-coder-next) ran 35+ minutes,
# reportedly burned ~40M tokens on OpenRouter (vs. an expected ~100k for the
# equivalent hand-written Django change), and was found genuinely hung: the
# agent ran `./pacer --help`, which pacer-go doesn't implement — the binary
# falls through to starting its HTTP server instead, which blocks forever.
# Had to be killed manually, and because output was previously only written
# to disk *after* the subprocess returned, killing it lost the entire
# transcript. Both problems are fixed here: a timeout, and live streaming.
#
# Raised 20 -> 45 minutes on 2026-07-13, together with the turn ceiling (see
# runner.py's DEFAULT_MAX_TURNS). This is now the *primary* bound on a run, and
# the turn count is the secondary one — that is the right way round. A wall
# clock measures the thing actually worth bounding, which is failure to
# converge. A turn count measures how an agent chooses to decompose its work,
# and penalises one that takes many small, careful steps over one that takes few
# large reckless ones. The first is not worse.
#
# 45 minutes is ~3x the longest observed genuinely-productive run and costs at
# most a few tenths of a dollar at these rates, so it binds only on a run that
# has really stopped making progress.
DEFAULT_TIMEOUT_S = 45 * 60

# How long to wait for the harness to emit ANYTHING at all before concluding that
# it is not going to.
#
# A harness whose provider is unavailable does not fail — it hangs, silently, and
# burns the entire wall-clock budget. Six runs did exactly that overnight: zero
# bytes of transcript, zero turns, zero tool calls, 45 minutes each, and then
# recorded as `termination_reason: timeout` — which is indistinguishable, in the
# data, from a model that tried and got nowhere. An infrastructure outage would
# have been written into results.jsonl as a finding about the model.
#
# A working run emits its session header within seconds. Three minutes of complete
# silence is not a slow model, it is a dead channel.
#
# That reasoning holds for a hosted endpoint and for claude-code, which streams a
# session header immediately. It does NOT hold for every harness against a slow local
# model: opencode emits nothing until its first model response completes, and measured
# 2026-08-04 on a CPU-only box, qwen3:1.7b under ollama took 2m17s–2m58s to answer
# opencode's ~7400-token system prompt. Every such run died here at exactly 180.2s and
# was recorded `no_output` — "the provider is not answering" — when the provider was
# answering, slowly. Overridable so that combination is measurable without changing
# what the gate means anywhere else; the default is unchanged, so nothing that does not
# set it can behave differently.
FIRST_OUTPUT_TIMEOUT_S = int(os.environ.get("PACER_FIRST_OUTPUT_TIMEOUT_S") or 180)

# How long to keep draining the pipes after the harness process itself has exited,
# for output already in flight. Beyond this, anything still holding the pipe open is
# a process the harness spawned and did not clean up (a dev server, a build daemon)
# — and it has nothing to tell us about the run. See the orphaned_pipe branch in
# run_streaming for why waiting on it is actively harmful.
CHILD_EXIT_DRAIN_S = 10


def oom_kill_count() -> int:
    """
    How many times the kernel's OOM killer has fired since boot (-1 if unknowable).

    Used as a before/after fence around anything that could be disturbed by memory
    pressure. If this number moves while a run is in flight, some process on this
    box was SIGKILLed for memory — and it does not much matter which one. If it was
    the agent, the run is truncated. If it was the JVM or the Next dev server, the
    app under test died mid-suite. If it was a Chromium worker, tests failed for
    reasons that have nothing to do with the code. All three would otherwise be
    written into results.jsonl as a fact about the model or the stack.

    This is the same class of bug as the silent provider outage (see
    FIRST_OUTPUT_TIMEOUT_S below): an infrastructure failure that is *shaped* like a
    measurement. It is worth being blunt about how it was found — the OOM killer
    fired twice on this machine and took the operator's editor session with it, and
    only then did anyone check what the runner would have done with an agent process
    that came back with returncode -9. It would have called it `error` and filed it.
    """
    try:
        for line in Path("/proc/vmstat").read_text().splitlines():
            if line.startswith("oom_kill "):
                return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return -1


def kernel_uptime() -> float | None:
    """Seconds since boot, the clock the kernel log's timestamps are on (None if unknowable)."""
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def oom_victims(since: float | None, until: float | None) -> list[dict] | None:
    """
    Which processes the kernel OOM killer took between `since` and `until` (kernel_uptime()
    values), read from the kernel log. None when the log cannot be read: an unknown victim
    is recorded as absent, never as "nobody" (invariant 10).

    oom_kill_count() says THAT something was killed; it cannot say what. Status doc F33:
    the only victim of one run's OOM kill was the agent's own runaway script, the agent
    finished normally and the code was graded 90/90, but the run was routed as
    infrastructure and had to be reinstated by hand. The name, the pid and the memory
    cgroup make that call possible from the row. The kill counter is machine-wide, so the
    uid and cgroup also show a kill that hit someone else's job on a shared node.
    """
    if since is None:
        return None
    try:
        out = subprocess.run(["dmesg"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    victims: list[dict] = []
    memcg: dict[str, tuple[str, int]] = {}
    for line in out.stdout.splitlines():
        m = re.match(r"^\[\s*(\d+(?:\.\d+)?)\]\s*(.*)$", line)
        if not m:
            continue
        t, msg = float(m.group(1)), m.group(2)
        if t < since or (until is not None and t > until + 5):
            continue
        mc = re.search(r"oom-kill:.*task_memcg=([^,]+),task=[^,]*,pid=(\d+),uid=(\d+)", msg)
        if mc:
            memcg[mc.group(2)] = (mc.group(1), int(mc.group(3)))
            continue
        mk = re.search(r"Killed process (\d+) \(([^)]*)\)", msg)
        if mk:
            cg, uid = memcg.get(mk.group(1), (None, None))
            victims.append({"pid": int(mk.group(1)), "name": mk.group(2), "memcg": cg, "uid": uid,
                            "own_uid": uid == os.getuid() if uid is not None else None})
    return victims


# A request the model server answered with a 5xx after about 30 minutes: ollama stopped
# serving (status doc F32; ollama 0.32.1 after an unparseable tool call) and the client
# gave up at its 30-min request timeout. GIN access-log line:
#   [GIN] 2026/09/26 - 21:45:05 | 500 |        30m0s |       127.0.0.1 | POST "/v1/chat/completions"
_GIN_LINE = re.compile(r"\|\s*(\d{3})\s*\|\s*((?:\d+h)?(?:\d+m)?(?:\d+(?:\.\d+)?(?:s|ms|µs|us|ns))?)\s*\|")
MODEL_SERVER_HANG_S = 29 * 60 + 50


def _gin_seconds(d: str) -> float:
    total = 0.0
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)(h|ms|µs|us|ns|m|s)", d):
        total += float(num) * {"h": 3600, "m": 60, "s": 1, "ms": 1e-3, "µs": 1e-6, "us": 1e-6, "ns": 1e-9}[unit]
    return total


def model_server_log_offset(path: str | None) -> int | None:
    """Current size of the model server's log, so a run can later read only its own part."""
    if not path:
        return None
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def model_server_hangs(path: str | None, offset: int | None) -> int | None:
    """How many requests the model server answered with a 5xx after ~30 minutes since
    `offset`, i.e. during this run. None when there is no server log to read (a hosted
    provider, or a cell that does not tee its server log): absent, not zero."""
    if not path or offset is None:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            text = f.read().decode(errors="replace")
    except OSError:
        return None
    n = 0
    for line in text.splitlines():
        m = _GIN_LINE.search(line)
        if m and m.group(1).startswith("5") and _gin_seconds(m.group(2)) >= MODEL_SERVER_HANG_S:
            n += 1
    return n


def volunteer_as_oom_victim(adj: int = 700) -> None:
    """
    Ask the kernel to kill *this process tree* first when memory runs out.

    The OOM killer scores candidates mostly by resident size, so on a box running
    the experiment it reliably picks the fattest thing in sight. That is not the
    workload — the workload is a pile of medium-sized JVMs and node processes — it
    is whatever long-lived editor/agent session is supervising the run. Twice now it
    has chosen exactly that, killing the observer and leaving the experiment running.

    `oom_score_adj` is deliberately asymmetric for unprivileged processes: you may
    raise your own score (volunteer) but not lower it (claim protection). So the
    supervising session cannot defend itself, and there is no root here to do it for
    it. The pipeline can, however, offer itself up — which reaches the same outcome
    from the other side. Children inherit the value across fork/exec, so setting it
    once in the runner covers the harness, the JVM, the dev server and Playwright.

    Losing a run to the OOM killer is cheap and, as of oom_kill_count() above, is now
    correctly recorded as an infrastructure failure rather than as data. Losing the
    supervising session is expensive and silent. This makes the kernel choose the
    cheap one.
    """
    try:
        Path("/proc/self/oom_score_adj").write_text(str(adj))
    except OSError:
        pass  # not Linux, or restricted -- prevention is best-effort; detection is not


def new_log_path(harness_name: str, suffix: str) -> Path:
    """
    A fresh, collision-safe path under logs/<harness_name>/ for the raw
    transcript of one invocation. Timestamp + PID keeps concurrent runs
    from clobbering each other.
    """
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    d = LOGS_ROOT / harness_name
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{ts}-{os.getpid()}.{suffix}"


@dataclass
class StreamedResult:
    stdout: str
    stderr: str
    returncode: int | None  # None if killed
    timed_out: bool
    exceeded_turns: bool = False
    # The harness emitted nothing at all — the provider is not answering. This is
    # an infrastructure failure, NOT a result, and must never be recorded as one.
    no_output: bool = False
    # The kernel OOM killer fired while this run was in flight. Also an
    # infrastructure failure, and for the same reason: whatever it killed, the run
    # was disturbed by the state of the machine rather than by the model.
    oom_killed: bool = False
    # The harness was SIGKILLed by something that was not us and was not the OOM
    # killer. Equally not a result, but we do not know the cause and must not
    # pretend to. See run_streaming for why these two are kept apart.
    killed_externally: bool = False
    # The run stopped making progress: the acceptance suite returned the identical
    # failing set on several consecutive verifications (the agent is churning
    # without moving the thing that matters). Unlike the above, this IS a result —
    # the model reached a fixed point below full pass — and stopping here rather
    # than burning the whole budget is the point. Signalled by the VerifyBroker via
    # a threading.Event.
    stalled: bool = False
    # The hard wall-clock backstop fired (only possible when the caller passes
    # blocked_seconds/wall_cap_s for model-time budgeting): the run exceeded
    # wall_cap_s of REAL time even though its model-time budget was not spent,
    # i.e. it was pathologically dominated by verify. Distinct from `timed_out`
    # (model-time budget genuinely exhausted). See run_streaming's deadline logic.
    wall_capped: bool = False


def _filter_lines(pending: bytearray, data: bytes, markers: list[bytes]) -> tuple[bytes, int]:
    """Drop whole lines containing any marker. Returns (kept bytes, dropped bytes).

    Line-oriented, with `pending` carrying a partial trailing line across chunk
    boundaries — the stream arrives in 64 KiB reads, not in lines, so a naive per-chunk
    filter would corrupt the JSON at every boundary.

    WHY. pi's `--mode json` emits a `message_update` per streamed delta, and each one
    repeats the whole message built so far, so a transcript grows with the SQUARE of the
    conversation. Measured 2026-08-04 on a real spec-001 run: after six minutes the
    transcript was 452 MB, of which **99.6 % (450.7 MB in 36,135 events) was
    message_update** — and the parser explicitly ignores those, counting only
    `message_end`. Left alone it grew ~100 MB/min, projecting to ~12 GB for a 120-minute
    budget, and `stdout_buf` holds the same bytes in memory, so the run would have hit
    the 15 GB box's OOM killer before the budget ran out.

    Dropping is done at the point of arrival, not afterwards: post-processing would still
    require the 12 GB to exist first, on disk and in RAM.
    """
    pending += data
    keep = bytearray()
    dropped = 0
    while True:
        nl = pending.find(b"\n")
        if nl < 0:
            break
        line = bytes(pending[:nl + 1])
        del pending[:nl + 1]
        if any(m in line for m in markers):
            dropped += len(line)
        else:
            keep += line
    return bytes(keep), dropped


def run_streaming(
    cmd: list[str],
    cwd: Path,
    log_path: Path,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    max_turns: int | None = None,
    turn_marker: bytes | None = None,
    stall_event: "threading.Event | None" = None,
    env: "dict | None" = None,
    first_output_timeout_s: int = FIRST_OUTPUT_TIMEOUT_S,
    blocked_seconds: "Callable[[], float] | None" = None,
    wall_cap_s: "float | None" = None,
    drop_markers: "list[bytes] | None" = None,
) -> StreamedResult:
    """
    Runs `cmd`, writing stdout to `log_path` AS IT ARRIVES (not just
    captured and written at the end — a run that gets killed or times out
    still leaves a real, inspectable transcript on disk, which
    capture_output=True does not give you). Enforces `timeout_s` as a hard
    wall-clock ceiling; on timeout, kills the whole process *tree* (not just
    the direct child) since harnesses commonly spawn shells/servers as
    grandchildren that outlive a plain proc.kill() — confirmed necessary the
    hard way (a hung `./pacer --help`-spawned Go HTTP server survived
    killing its immediate parent during this same incident).

    Uses select() on the raw file descriptors rather than `for line in
    proc.stdout`. That iteration form was tried first and is wrong: it only
    re-checks the deadline once a line actually arrives, so a subprocess
    that produces zero output (exactly the hung-server case above) blocks
    forever regardless of timeout_s — confirmed with a `sleep 30` test
    against a 2s timeout, which took the full 30s. select() with its own
    timeout is what actually enforces a ceiling when nothing is arriving.

    `max_turns`/`turn_marker`: a second, independent circuit breaker, added
    after a real run got stuck on a single hung tool call (`./pacer --help`,
    which falls through to starting pacer-go's HTTP server instead of
    printing help and exiting) and reportedly burned ~40M OpenRouter tokens
    before being killed manually — far more than a working run should ever
    need. `timeout_s` alone is a blunt backstop; this catches the same class
    of problem much sooner by counting occurrences of `turn_marker` (e.g.
    `b'"type":"turn_start"'` for pi, `b'"type":"step_start"'` for opencode)
    in the streamed bytes and killing the process the moment the count
    exceeds `max_turns` — independent of whether any single tool call
    within a turn is itself hung. This is also, not incidentally, the first
    actual enforcement of `max_turns` for pi/opencode; previously it was
    accepted by both harnesses' `run()` signatures and silently ignored.
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    oom_before = oom_kill_count()
    # start_new_session=True makes this process the leader of its own new
    # process group (pgid == pid at creation). Everything it spawns —
    # including a command backgrounded with `&`, which is NOT a direct
    # child of the harness's own PID once its immediate parent shell exits —
    # inherits that same group unless something explicitly detaches further
    # (rare). This lets cleanup target the whole group, not just direct
    # children (see the finally block below and _kill_process_group).
    proc = subprocess.Popen(
        cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        env=env,
    )
    pgid = proc.pid
    assert proc.stdout is not None and proc.stderr is not None

    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, "out")
    sel.register(proc.stderr, selectors.EVENT_READ, "err")
    open_fds = {proc.stdout.fileno(), proc.stderr.fileno()}

    stdout_buf = bytearray()
    pending = bytearray()   # partial trailing line, when drop_markers is in use
    dropped_bytes = 0
    stderr_buf = bytearray()
    timed_out = False
    exceeded_turns = False
    no_output = False
    stalled = False
    turn_count = 0
    got_output = False
    orphaned_pipe = False
    child_exited_at: float | None = None
    wall_capped = False
    start_mono = time.monotonic()
    # blocked0: verify-blocked seconds already accrued before THIS call (the broker's
    # counter is cumulative across the whole run). The model-time budget for this call
    # is spent only by wall time that is NOT blocked on the broker.
    blocked0 = blocked_seconds() if blocked_seconds is not None else 0.0
    # `deadline` governs the legacy path (blocked_seconds is None): a plain wall ceiling,
    # byte-for-byte the old behaviour. The model-time path ignores it and recomputes the
    # remaining MODEL budget in-loop (wall elapsed minus verify-blocked time).
    deadline = start_mono + timeout_s
    first_output_deadline = start_mono + first_output_timeout_s

    with open(log_path, "wb") as logf:
        while open_fds:
            now = time.monotonic()
            if blocked_seconds is not None:
                # MODEL-time budget: wall elapsed minus the verify time the agent spent
                # blocked on the broker during this call. Verify does not consume the
                # budget, so a verify-heavy stack (next) is no longer cut off mid-think
                # (METHODOLOGY §10.65 / incident 50). select() below re-polls every 5s, so
                # this is re-evaluated regularly even through a long no-output verify.
                model_elapsed = (now - start_mono) - (blocked_seconds() - blocked0)
                remaining = timeout_s - model_elapsed
                if wall_cap_s is not None and (now - start_mono) >= wall_cap_s:
                    # Pathological verify domination — real time blew past the backstop
                    # while the model budget was not spent. A distinct outcome from a
                    # genuine model-time timeout; recorded so it is never read as the
                    # model failing to converge.
                    wall_capped = True
                    break
            else:
                remaining = deadline - now
            if remaining <= 0:
                timed_out = True
                break

            # A no-progress signal from the VerifyBroker: the acceptance suite has
            # returned the identical failing set several times running, so the agent
            # is churning without moving what actually matters. Stop now rather than
            # burn the rest of the (deliberately generous) budget on a fixed point.
            if stall_event is not None and stall_event.is_set():
                stalled = True
                break

            # The harness itself has exited, but the pipe is still open — something
            # it spawned inherited the fd and is holding it. Waiting for EOF here
            # waits for that grandchild, not for the harness, and the loop would sit
            # until the full 45-minute ceiling and then report `timeout`.
            #
            # This is the shape a real OOM kill takes: the kernel shoots ONE process
            # (the agent — it's the fattest), and the dev server or build it had
            # started survives, still holding stdout. The evidence that the agent
            # died violently (returncode -9) was then thrown away, because the
            # timeout path forces returncode to None. So an out-of-memory event
            # arrived in the data as a 45-minute timeout: a slow, expensive,
            # completely fictitious statement about the model.
            #
            # Once the direct child is gone there is nothing more the harness can
            # say. Drain briefly for output already in flight, then stop.
            if child_exited_at is None and proc.poll() is not None:
                child_exited_at = now
            if child_exited_at is not None and now - child_exited_at > CHILD_EXIT_DRAIN_S:
                orphaned_pipe = True
                break
            # A dead channel, not a slow model: nothing at all has arrived. Fail
            # fast and loudly rather than burning the full budget in silence and
            # then reporting a timeout that looks like the model's fault.
            if not got_output and time.monotonic() > first_output_deadline:
                no_output = True
                break
            events = sel.select(timeout=min(remaining, 5.0))
            if not events:
                # The deadline (model-time budget or, on the legacy path, the plain wall
                # ceiling) is checked authoritatively at the top of the loop, which this
                # 5s poll re-enters promptly; just re-loop rather than duplicate it here.
                continue
            for key, _ in events:
                data = os.read(key.fd, 65536)  # safe: select() just confirmed readiness
                if not data:
                    sel.unregister(key.fileobj)
                    open_fds.discard(key.fd)
                    continue
                got_output = True
                if key.data == "out":
                    # Count turns on the RAW chunk, before any filtering, so the runaway
                    # backstop can never be weakened by what we choose not to keep.
                    if turn_marker is not None and max_turns is not None:
                        turn_count += data.count(turn_marker)
                        if turn_count > max_turns:
                            exceeded_turns = True
                    if drop_markers:
                        data, dropped_now = _filter_lines(pending, data, drop_markers)
                        dropped_bytes += dropped_now
                    if data:
                        stdout_buf += data
                        logf.write(data)
                        logf.flush()
                else:
                    stderr_buf += data
            if exceeded_turns:
                break

        try:
            if exceeded_turns:
                _kill_process_group(pgid)
                logf.write(f"\n--- killed: exceeded max_turns={max_turns} ---\n".encode())
            elif wall_capped:
                _kill_process_group(pgid)
                logf.write(
                    f"\n--- killed: wall backstop {wall_cap_s}s (verify-dominated; the "
                    f"model-time budget of {timeout_s}s was NOT spent) ---\n".encode()
                )
            elif timed_out:
                _kill_process_group(pgid)
                budget = "model-time budget" if blocked_seconds is not None else "wall-clock timeout"
                logf.write(f"\n--- killed: exceeded {timeout_s}s {budget} ---\n".encode())
            elif no_output:
                # The process is still alive and still saying nothing. Kill it here
                # rather than falling through to the wait() below, which would block
                # for another 30s on a process we have already given up on and then
                # ALSO set timed_out — leaving a run flagged both `no_output` and
                # `timeout`, which are contradictory accounts of the same event.
                _kill_process_group(pgid)
                logf.write(
                    f"\n--- killed: no output at all within {first_output_timeout_s}s ---\n".encode()
                )
            elif stalled:
                _kill_process_group(pgid)
                logf.write(b"\n--- killed: no progress (acceptance suite stalled) ---\n")
            else:
                try:
                    # Streams closed, OR the child is already gone and only an
                    # orphan was holding the pipe (orphaned_pipe) — either way this
                    # returns immediately and, crucially, yields the child's REAL
                    # exit status. That is what preserves the -SIGKILL evidence of
                    # an OOM kill instead of flattening it into `timeout: None`.
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    _kill_process_group(pgid)
                    logf.write(b"\n--- killed: did not exit within 30s of closing its streams ---\n")
                if orphaned_pipe:
                    logf.write(
                        f"\n--- harness exited ({proc.returncode}) but left a process "
                        f"holding its output pipe; stopped waiting after "
                        f"{CHILD_EXIT_DRAIN_S}s ---\n".encode()
                    )
        finally:
            # Always sweep the whole process group clean, even after a
            # normal exit — found necessary the hard way: a real run's agent
            # started `go run . &` (a background server, to test its own
            # work) in its final turns, then got killed by max_turns. The
            # server survived, still bound to its port, because it had
            # already escaped the direct-child relationship the previous
            # pkill -P-based cleanup relied on — and it went on to corrupt
            # the NEXT pipeline step (runner.py's own e2e server start
            # collided with the stale orphan). This also matters on the
            # *clean*-completion path, not just the kill paths: an agent
            # that starts a background process for its own testing and
            # simply never stops it would otherwise leak it regardless of
            # how the harness itself terminated.
            _kill_process_group(pgid)

    returncode = None if (timed_out or exceeded_turns or stalled) else proc.returncode

    # Two tells, and they must NOT be conflated — an earlier version of this code
    # did exactly that and it produced a confident, false diagnosis.
    #
    #   oom_killed: the KERNEL COUNTER MOVED. This is the only thing that actually
    #     evidences an out-of-memory event, and it catches every victim: the agent,
    #     the JVM under test, a Chromium worker.
    #
    #   killed_externally: the harness came back -SIGKILL while our own kill paths
    #     (timeout, max_turns, no_output) did not fire — they force returncode to
    #     None. So somebody else shot it. WHO is not knowable from here, and
    #     guessing "the OOM killer" was wrong: a real run was quarantined as
    #     `oom_killed` with the invalid_reason cheerfully reporting "0 kill(s)
    #     between start and finish", because the kernel counter had not moved at all.
    #
    # Both invalidate the run — a SIGKILLed agent measured nothing either way — but
    # they are different claims about the world, and the record should only assert
    # the one that is actually supported. "Something killed the agent" is honest.
    # "The machine ran out of memory" is a story.
    # The last line may have arrived without a trailing newline; it was never flushed
    # out of `pending`. Keep it unless it is one of the dropped kinds.
    if drop_markers and pending:
        tail = bytes(pending)
        if not any(m in tail for m in drop_markers):
            stdout_buf += tail
            with contextlib.suppress(OSError):
                with open(log_path, "ab") as f:
                    f.write(tail)
        else:
            dropped_bytes += len(tail)
    if dropped_bytes:
        # Say so in the transcript itself. A log that silently omits 99 % of the stream
        # is worse than a big one — the next person must be able to see that a filter
        # ran, and what it removed, without reading this file.
        note = (f"\n--- {dropped_bytes} bytes of redundant events dropped at write time "
                f"(markers: {[m.decode(errors='replace') for m in drop_markers]}); "
                f"they repeat state carried by the events that were kept ---\n")
        with contextlib.suppress(OSError):
            with open(log_path, "ab") as f:
                f.write(note.encode())

    oom_after = oom_kill_count()
    oom_killed = oom_before >= 0 and oom_after > oom_before
    killed_externally = (not oom_killed) and returncode == -signal.SIGKILL

    return StreamedResult(
        stdout=stdout_buf.decode(errors="replace"),
        stderr=stderr_buf.decode(errors="replace"),
        returncode=returncode,
        timed_out=timed_out,
        exceeded_turns=exceeded_turns,
        no_output=no_output,
        oom_killed=oom_killed,
        killed_externally=killed_externally,
        stalled=stalled,
        wall_capped=wall_capped,
    )


def _kill_process_group(pgid: int) -> None:
    """
    Kills every process in the group at once (see start_new_session=True
    above for why this is the whole group, not just the harness's own PID).
    Superseded the previous pkill -9 -P <pid> approach, which only walked
    one level of the process *tree* by parent-PID — insufficient for a
    backgrounded command (`cmd &`) whose immediate parent shell may have
    already exited, orphaning it outside that direct-child relationship
    while it stays in the same process *group* regardless.
    """
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # group already fully gone -- fine, nothing to clean up
