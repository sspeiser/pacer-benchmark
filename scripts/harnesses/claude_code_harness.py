"""
Claude Code, driven headlessly via `claude -p ... --output-format stream-json`.

Uses the machine's logged-in `claude` session (NOT `--bare`). stream-json (not plain
`json`) so run_streaming's no-output stall detector (first-output only) does not kill a
silent run.

RESUME LOOP (2026-07-16): headless `-p` has no coming back once the model stops calling
tools. On the slow-verify Next.js stack this bit us three ways, all the same shape — the
model kicks off the >10-min `./verify.sh` and ends its turn without seeing the result:
  1. Bash-tool timeout backgrounds a synchronous verify -> model reads "moved to
     background" as done. Mitigated by BASH_MAX_TIMEOUT_MS below + the prompt.
  2. The model runs verify via Claude Code's OWN run_in_background -> the stream ends on
     a `system/task_notification` event with NO final `{"type":"result"}`. Mitigated by
     the prompt (foreground only) AND by this harness recovering: session_id is taken
     from the init event (not the result event), so we can `--resume` even when the run
     ended abnormally, run ./verify.sh ourselves for ground truth, and continue.
The loop runs each turn, checks the acceptance suite itself, and resumes with the real
failures until green or the wall-clock/attempt budget is spent. A run that ends without
a result event is `incomplete`, not `error`, and is resumed rather than abandoned.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from ._util import DEFAULT_TIMEOUT_S, FIRST_OUTPUT_TIMEOUT_S, new_log_path, run_streaming, sandbox_command
from .base import RunStats

HARNESS_NAME = "claude-code"

# "API Error: ..." messages the CLI emits for something the MODEL did, not the
# server: a runaway generation past the output cap, a malformed content block.
# Every other API error a session ends on is infrastructure (see provider_error).
MODEL_CAUSED_API_ERRORS = ("output token maximum", "Content block not found")

# Wraps every agent call in sandbox_command (see below), so spec mode is valid here.
# Declared on all three harnesses so the property can be read rather than remembered:
# until 2026-08-04 pi and opencode silently ignored PACER_SANDBOX_HIDE, and the only
# thing standing between that and an invalid spec run was a check in hpc/array_task.sh
# that named opencode by hand.
SANDBOXES_SPEC_MODE = True

# Appended to the task prompt. English, to match the rest of the experiment. About
# HARNESS MECHANICS (slow verify + headless one-shot), not the task itself.
OPERATIONAL_NOTES = """

---
IMPORTANT — how this run works, read carefully:
- Check your work by running `./verify.sh` in the project root. On some stacks (e.g. a
  Next.js build) it can take 10-20 minutes. Run it in the FOREGROUND and give the Bash
  tool a long timeout (e.g. `timeout: 1800000`). Do NOT run `./verify.sh` in the
  background (no `run_in_background`, no trailing `&`) — you must WAIT for its output.
- If a command is moved to the background because it exceeded its timeout, it did NOT
  finish. Do not treat that as a result and do not conclude from it.
- Do NOT end your turn while `./verify.sh` is running, or while any acceptance test is
  failing. Keep working: fix the failures, run `./verify.sh` again, repeat.
- Only stop once `./verify.sh` reports that every acceptance test passes.
"""

VERIFY_PASS_MARKER = "ALL ACCEPTANCE TESTS PASS"


class ClaudeCodeHarness:
    MAX_ATTEMPTS = 6            # initial call + up to 5 resume continuations
    MIN_CYCLE_S = 90           # don't start a new claude turn with less budget than this
    VERIFY_CAP_S = 1800        # per-call ceiling for our own ground-truth ./verify.sh
    # A `--resume` must re-hydrate the whole prior session (150+ turns on a spec-002
    # run) before it emits its first stream-json event, which legitimately takes longer
    # than the 180 s dead-channel guard meant for a FRESH call. Resuming a big session
    # was being killed as `no_output` at 180 s — the "resume produced 0 output, ended
    # messy" failure. Give resume more first-output headroom; the fresh initial call
    # keeps the strict 180 s (a genuinely dead provider still fails fast there).
    RESUME_FIRST_OUTPUT_S = 600

    def run(
        self,
        impl_dir: Path,
        model: str,
        prompt: str,
        dry_run: bool,
        max_turns: int,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        stall_event=None,
        blocked_seconds=None,
    ) -> RunStats:
        base_opts = [
            "--output-format", "stream-json", "--verbose",
            "--permission-mode", "acceptEdits",
            "--allowedTools", "Bash,Read,Edit,Write",
            "--model", model,
            "--max-turns", str(max_turns),
        ]
        # EFFORT / thinking level. Never set on any run before 2026-08-05 and never
        # recorded, which makes every claude-code row in the dataset silent about a
        # parameter that on a reasoning model is worth a third of the output tokens
        # (measured on gpt-5.6-terra: 33 % and 32 %). Campaign rule since that day
        # (2026-08-05): the level is stated and recorded on every run.
        #
        # VALIDATED HERE, because the CLI does not fail on a bad value — it prints
        # "Unknown --effort value 'x' — ignoring it and using the default effort" and runs
        # anyway. A typo would therefore produce a full, expensive, silently-default batch
        # that the rows would describe as something else.
        effort = os.environ.get("PACER_CLAUDE_EFFORT")
        if effort:
            valid = ("low", "medium", "high", "xhigh", "max")
            if effort not in valid:
                raise RuntimeError(
                    f"PACER_CLAUDE_EFFORT={effort!r} is not one of {valid}. claude-code would "
                    "ignore it with a warning and run at its default, and the row would "
                    "record an effort the run did not use."
                )
            base_opts += ["--effort", effort]

        if dry_run:
            print(
                f"[DRY RUN] Would run in {impl_dir}:\n"
                f"  claude -p <prompt+operational-notes> {' '.join(base_opts)}\n"
                f"  then, if ./verify.sh is not green and budget remains, up to "
                f"{self.MAX_ATTEMPTS - 1} `--resume` continuations."
            )
            return RunStats(completed=False, termination_reason="unknown")

        # Long Bash-tool ceiling so a slow foreground ./verify.sh completes in one call.
        # DEFAULT is set EQUAL to MAX on purpose: the default is what applies when the
        # model runs `./verify.sh` without an explicit `timeout`, which is the common
        # case. At 600000 (10 min) it was SHORTER than the known Next.js/java verify
        # (>10 min), so Claude Code auto-moved the command to the background at the 10-min
        # mark, the model read the background notification as "done", and ended its
        # headless turn mid-work — the dominant trigger of the backgrounded-verify
        # pathology (see METHODOLOGY §10 / the harness docstring). A ceiling only binds a
        # command that never returns; a fast `ls`/`git` still returns at once. This
        # closes the AUTO-background path; a model that DELIBERATELY passes
        # run_in_background is a separate, un-settable case handled by the resume loop.
        env = {**os.environ, "BASH_MAX_TIMEOUT_MS": "1800000", "BASH_DEFAULT_TIMEOUT_MS": "1800000"}

        # Model-time budgeting (Fix 2, 2026-07-21). When the runner passes blocked_seconds
        # (a live view of VerifyBroker.seconds -- the cumulative time the agent + our own
        # ground-truth verify spent blocked on the acceptance suite), `timeout_s` bounds
        # MODEL time, not wall: budget spent = wall elapsed minus verify-blocked time. This
        # stops the verify-heavy stack (next) being cut off mid-think (METHODOLOGY §10.65).
        # WALL_BACKSTOP is a hard real-time ceiling so a pathological all-verify run can't
        # run unbounded; at 2x the model budget it leaves generous verify headroom (and on
        # HPC the Slurm --time is a coarser backstop still). blocked_seconds is None for a
        # dry run or a broker-less caller -> pure wall behaviour, unchanged.
        start_mono = time.monotonic()
        blocked0 = blocked_seconds() if blocked_seconds is not None else 0.0
        WALL_BACKSTOP = 2 * timeout_s
        deadline = start_mono + timeout_s  # legacy wall deadline (blocked_seconds is None)

        def model_remaining() -> int:
            """Seconds of MODEL budget left (wall path when no broker)."""
            now = time.monotonic()
            if blocked_seconds is not None:
                return int(timeout_s - ((now - start_mono) - (blocked_seconds() - blocked0)))
            return int(deadline - now)

        def wall_remaining() -> int:
            return int(WALL_BACKSTOP - (time.monotonic() - start_mono))

        agg = {"cost": 0.0, "turns": 0, "in": 0, "out": 0, "cr": 0, "cc": 0}
        got_tokens = False
        tokens_partial = False
        session_id: str | None = None
        last_log: Path | None = None
        last_reason = "error"
        verify_tail = ""
        green = False
        used_attempts = 0
        last_api_error: str | None = None

        for attempt in range(self.MAX_ATTEMPTS):
            remaining = model_remaining()
            wall_left = wall_remaining()
            if remaining < self.MIN_CYCLE_S or wall_left < self.MIN_CYCLE_S:
                break
            used_attempts += 1
            log_path = new_log_path(HARNESS_NAME, "json")
            last_log = log_path

            if attempt == 0:
                cmd = ["claude", "-p", prompt + OPERATIONAL_NOTES, *base_opts]
            else:
                nudge = (
                    "The acceptance suite still has failing tests. Its output ended with:\n"
                    f"{verify_tail}\n\n"
                    "Keep going. Fix the failures, then run `./verify.sh` in the FOREGROUND "
                    "(it is slow — long timeout, wait for it, do NOT background it), and repeat "
                    "until every acceptance test passes. Do not stop while any test is failing."
                )
                cmd = ["claude", "-p", nudge, "--resume", session_id, *base_opts]

            # Run the agent inside the filesystem sandbox (bwrap) that hides the
            # acceptance tests and the orchestration tree. No-op unless the runner
            # set $PACER_SANDBOX_HIDE; fail-closed if it did and bwrap is missing.
            cmd = sandbox_command(cmd, impl_dir)

            first_output_s = FIRST_OUTPUT_TIMEOUT_S if attempt == 0 else self.RESUME_FIRST_OUTPUT_S
            try:
                result = run_streaming(
                    cmd, cwd=impl_dir, log_path=log_path, timeout_s=remaining,
                    stall_event=stall_event, env=env, first_output_timeout_s=first_output_s,
                    blocked_seconds=blocked_seconds, wall_cap_s=wall_left,
                )
            except FileNotFoundError:
                return RunStats(
                    completed=False, termination_reason="error",
                    error_message="`claude` executable not found on PATH",
                )

            if getattr(result, "oom_killed", False):
                last_reason = "oom_killed"
                break

            res_event, sid, fb_usage, n_asst, last_api_error = self._scan(result)
            session_id = sid or session_id

            # The CLI can refuse the request outright and still exit 0, emitting a
            # single result event with is_error and no assistant turn at all. The
            # case that found this (2026-07-22, before any run of this generation)
            # was an unauthenticated machine: `{"is_error": true, "result": "Not
            # logged in · Please run /login", "total_cost_usd": 0, "num_turns": 1}`,
            # exit code 0.
            #
            # Nothing below catches that. returncode is 0, so the "produced nothing"
            # branch does not fire; a session_id is present, so the resume path is
            # taken — five more instant refusals, each with a full verify cycle
            # between them — and the run is finally filed `incomplete` with 0 turns
            # and 0 cost. That reads as a model that did not finish. It is a machine
            # that was never able to start, and the whole batch behind it would have
            # produced the same shape, uniformly, across every cell.
            #
            # So: fail closed, like the sandbox does. Do not resume, do not verify,
            # do not write a row that analysis has to guess about later.
            #
            # Second shape (found 2026-07-27, fixed in the released kit 2026-09-23):
            # on an API error (connection lost, HTTP 404 "no endpoints", 401, ...)
            # the CLI emits a synthetic assistant-role message carrying the error
            # text, so n_asst > 0 and the guard above alone does not fire. Such a
            # message has no usage: the model was never reached. So the rule is
            # "is_error and no model usage at all", which covers both shapes and
            # cannot misfile a run in which the model answered even once.
            model_used = (
                any(v for v in fb_usage.values())
                or any((res_event or {}).get("usage", {}).get(k) for k in
                       ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            )
            if res_event is not None and res_event.get("is_error") and not model_used:
                return RunStats(
                    completed=False,
                    termination_reason="harness_refused",
                    error_message=(
                        "the claude CLI ended in error without the model ever answering "
                        f"(is_error, {n_asst} assistant turns, no usage): "
                        f"{str(res_event.get('result'))[:300]}"
                    ),
                    raw_log_path=str(log_path),
                )

            if res_event is not None:
                # Authoritative cumulative usage/cost for this invocation.
                u = res_event.get("usage") or {}
                agg["cost"] += res_event.get("total_cost_usd") or 0
                agg["turns"] += res_event.get("num_turns") or n_asst
                if u:
                    got_tokens = True
                    agg["in"] += u.get("input_tokens") or 0
                    agg["out"] += u.get("output_tokens") or 0
                    agg["cr"] += u.get("cache_read_input_tokens") or 0
                    agg["cc"] += u.get("cache_creation_input_tokens") or 0
            else:
                # Abnormal end (e.g. a no_progress stall SIGKilled claude mid-stream, or
                # the stream stopped on a system/task_notification, with no result event).
                # Recover input + cache_read + cache_creation EXACTLY from the per-call
                # usage deduped by message id (see _scan) — that is the bulk of the
                # volume and cost. output_tokens is unrecoverable from the stream, so it
                # stays unknown and the record is flagged partial.
                agg["turns"] += n_asst
                if fb_usage.get("in") or fb_usage.get("cr") or fb_usage.get("cc"):
                    agg["in"] += fb_usage.get("in") or 0
                    agg["cr"] += fb_usage.get("cr") or 0
                    agg["cc"] += fb_usage.get("cc") or 0
                    tokens_partial = True

            if getattr(result, "stalled", False):
                # The VerifyBroker's no-progress detector fired: the acceptance suite
                # returned the identical failing set stall_limit times, so the model is
                # at a fixed point below full pass. This is a RESULT (base.py RunStats),
                # NOT an error — record it as such rather than letting a stalled
                # invocation (returncode None, no result event, no turns) fall through to
                # the returncode!=0 "produced nothing" branch below and be filed `error`.
                # This is exactly how a real Haiku fastapi run (67/69, 2 genuine
                # failures) was mislabelled before this branch existed.
                last_reason = "no_progress"
                break
            if getattr(result, "wall_capped", False):
                # The real-time backstop fired: verify dominated so heavily that wall hit
                # 2x the model budget while the model budget itself was not spent. Recorded
                # as `timeout` (a budget-bound outcome, admitted like any timeout) -- the
                # per-call log distinguishes it. Should be vanishingly rare; if it is not,
                # promote it to its own termination_reason + METHODOLOGY note.
                last_reason = "timeout"
                break
            if result.timed_out:
                last_reason = "no_output" if getattr(result, "no_output", False) else "timeout"
                break
            if result.returncode != 0 and res_event is None and n_asst == 0:
                last_reason = "error"  # produced nothing at all
                break
            if session_id is None:
                last_reason = "incomplete"  # can't resume without a session id
                break

            # Ground truth: run the acceptance suite ourselves before deciding to stop.
            # model_remaining() excludes verify time, so this ground-truth verify does not
            # eat into the budget it is measuring against.
            remaining = model_remaining()
            if remaining < self.MIN_CYCLE_S or wall_remaining() < self.MIN_CYCLE_S:
                last_reason = "incomplete"
                break
            green, verify_tail = self._run_verify(impl_dir, min(remaining, self.VERIFY_CAP_S), env, stall_event)
            if green:
                last_reason = "success"
                break
            if stall_event is not None and stall_event.is_set():
                # The broker already signalled a fixed point during this cycle. Don't
                # spend a `--resume` on it — that resume starts with the stall flag
                # already set and is killed with zero output the moment it begins, which
                # is what turned a clean no_progress into an `error` before.
                last_reason = "no_progress"
                break
            last_reason = "incomplete"  # not green yet -> loop and --resume

        # The last invocation ended on an API error the CLI gave up on (its own ten
        # retries exhausted): the inference server or provider stopped answering,
        # and whatever the loop concluded after that (`no_progress` from verifies of
        # unchanged code, `incomplete` from an exhausted budget) is about the
        # server, not the model. 2026-09-24 scan of the frozen corpus: 14 runs whose
        # every session was `Unable to connect to API (ConnectionRefused)` against a
        # dead node-local ollama, filed `no_progress` with the start point's score;
        # two runs cut the same way by timeouts / a 500 after real work. Routed to
        # invalid_runs.jsonl by the runner.
        if not green and last_api_error:
            last_reason = "provider_error"
        stats: RunStats = {
            "model_resolved": model,
            "session_id": session_id,
            "completed": green,
            "termination_reason": "success" if green else last_reason,
            "turns": agg["turns"],
            "resume_attempts": max(0, used_attempts - 1),
            "raw_log_path": str(last_log) if last_log else None,
        }
        if last_reason == "provider_error":
            stats["error_message"] = f"last session ended on an API error: {last_api_error}"
        # Cost is only ever authoritative (from a result event). If no attempt
        # produced one, leave cost_usd ABSENT rather than a misleading 0.0 — the run
        # did cost money we just can't read (base.py: absent != zero).
        if got_tokens or agg["cost"]:
            stats["cost_usd"] = agg["cost"]
        if got_tokens:
            stats["prompt_tokens"] = agg["in"]
            stats["completion_tokens"] = agg["out"]
            stats["cache_read_tokens"] = agg["cr"]
            stats["cache_creation_tokens"] = agg["cc"]
            stats["total_tokens"] = agg["in"] + agg["out"] + agg["cr"] + agg["cc"]
            if tokens_partial:
                stats["tokens_partial"] = True  # a mix: some attempt had no result event
        elif tokens_partial and (agg["in"] or agg["cr"] or agg["cc"]):
            # Every attempt ended abnormally (no result event) -> no authoritative
            # output/cost. Emit the tokens we CAN reconstruct exactly from the stream —
            # input + cache_read + cache_creation (deduped per-call usage) — and flag
            # the record partial so the absent output/cost read as "unknown", not zero
            # (base.py schema note). This is the bulk of the volume; only output (the
            # small component) is unrecoverable, and cost with it.
            stats["prompt_tokens"] = agg["in"]
            stats["cache_read_tokens"] = agg["cr"]
            stats["cache_creation_tokens"] = agg["cc"]
            stats["tokens_partial"] = True
        return stats

    def _scan(self, result) -> tuple[dict | None, str | None, dict, int, str | None]:
        """One pass over the stream-json output. Returns
        (final result event or None, session_id, recovered usage, turn count,
        infrastructure API error the invocation ended on or None).
        session_id comes from the EARLIEST event that carries it (the init `system`
        event), so `--resume` works even when the stream ends abnormally with no
        result event.

        The recovered usage is per-API-call usage DEDUPED BY message id. The stream
        repeats each assistant message several times, so a naive per-event sum
        double-counts; keyed by message.id it collapses to one entry per call, and
        input + cache_read + cache_creation then sum EXACTLY to the cumulative totals
        the result event would report (verified against clean runs to the token).
        output_tokens is deliberately NOT recovered: the streamed assistant events
        carry only a tiny placeholder for it (the real value lives solely in the
        result event), so a record built from this usage is flagged tokens_partial —
        input/cache are exact, only output (the small component) is unknown."""
        res_event = None
        session_id = None
        usage_by_msg: dict[str, dict] = {}
        last_api_error: str | None = None
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if session_id is None and obj.get("session_id"):
                session_id = obj["session_id"]
            t = obj.get("type")
            if t == "assistant":
                m = obj.get("message") or {}
                mid = m.get("id")
                if mid is not None:
                    usage_by_msg[mid] = m.get("usage") or {}
                text = " ".join(c.get("text", "") for c in m.get("content") or [] if isinstance(c, dict))
                if obj.get("isApiErrorMessage") or text.startswith("API Error"):
                    last_api_error = None if any(x in text for x in MODEL_CAUSED_API_ERRORS) else text[:300]
                else:
                    last_api_error = None
            elif t == "result":
                res_event = obj
        fb = {"in": 0, "cr": 0, "cc": 0}
        for u in usage_by_msg.values():
            fb["in"] += u.get("input_tokens") or 0
            fb["cr"] += u.get("cache_read_input_tokens") or 0
            fb["cc"] += u.get("cache_creation_input_tokens") or 0
        n_asst = len(usage_by_msg)
        if res_event is None and n_asst > 0:
            print(
                f"note: claude stream ended without a result event ({n_asst} turns) — "
                f"treating as incomplete and resuming from session {session_id}",
                file=sys.stderr,
            )
        return res_event, session_id, fb, n_asst, last_api_error

    def _run_verify(self, impl_dir: Path, timeout_s: int, env: dict, stall_event) -> tuple[bool, str]:
        """Run the worktree's ./verify.sh as ground truth. Returns (all_pass, tail)."""
        script = impl_dir / "verify.sh"
        if not script.exists():
            return (False, "(verify.sh not found; cannot confirm)")
        log_path = new_log_path(HARNESS_NAME + "-verify", "log")
        try:
            res = run_streaming(
                ["bash", str(script)], cwd=impl_dir, log_path=log_path,
                timeout_s=timeout_s, stall_event=stall_event, env=env,
            )
        except FileNotFoundError:
            return (False, "(could not execute verify.sh)")
        out = res.stdout or ""
        green = (VERIFY_PASS_MARKER in out) and not res.timed_out and res.returncode == 0
        return (green, out[-1500:])
