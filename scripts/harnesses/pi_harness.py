"""
Pi Minimal Coding Agent (https://github.com/earendil-works/pi), driven
headlessly via `pi --mode json`.

Token accounting verified against a live invocation on 2026-07-10
(OpenRouter, qwen/qwen3-coder-30b-a3b-instruct): the model itself failed to
call tools correctly, but pi's event stream and usage reporting behaved as
documented below.

Confirmed: `message_end` events carry the authoritative usage for that
message (earlier `message_update` events for the same message repeat a
partial/zero usage while streaming — only `message_end` is counted here, to
avoid double-counting or picking up zeros):

    {"type": "message_end", "message": {
        "role": "assistant", "provider": "openrouter",
        "model": "qwen/qwen3-coder-30b-a3b-instruct",
        "usage": {"input": N, "output": N, "totalTokens": N,
                   "cacheRead": N, "cacheWrite": N, "reasoning": N,
                   "cost": {"input": N, "output": N, "cacheRead": N,
                            "cacheWrite": N, "total": N}}}}

Pi DOES report cost directly (`usage.cost.total`) — the original stub's
assumption that it didn't was wrong; corrected now that a real response has
been seen.

Requires OPENROUTER_API_KEY (or another provider's key) in the environment,
or pi's own stored credentials (~/.pi/agent/auth.json).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from ._util import DEFAULT_TIMEOUT_S, PROVIDER_DEFAULT, new_log_path, run_streaming, sandbox_command
from .base import RunStats

HARNESS_NAME = "pi"

# This harness runs the agent under the bwrap sandbox, so runner.py may use it for
# `spec` mode. Declared rather than inferred: until 2026-08-04 this module did NOT
# wrap, PACER_SANDBOX_HIDE was silently ignored, and a spec run would have handed the
# agent the acceptance tests. Measured, not argued — with the variable set, the agent
# was asked to read a hidden file by absolute path and returned its contents.
SANDBOXES_SPEC_MODE = True


def per_run_config(model: str) -> tuple[dict, str, str] | None:
    """Build a throwaway pi config dir for ONE run, or None if not requested.

    WHY THIS EXISTS. pi reads its provider list from ~/.pi/agent/models.json, and that
    file declares the **context window**. For claude-code the context is recorded and not
    enforced (it just sends); pi actually obeys the declared window and compacts against
    it. So the window is a real experimental parameter that lived in a global config file
    the runner never saw, could not record, and could not keep in step with the
    `--param context_window=` written into the row. A row saying 1M while pi compacted at
    200k is not a wrong number, it is a different experiment.

    The runner passes the harness no endpoint and no context (`harness.run()` takes
    neither), so both arrive by environment, together, from one place:

        PACER_PI_BASE_URL   where to send — normally this run's llm_proxy, so the
                            provider and quantisation behind an OpenRouter name are
                            pinned and logged (an OpenRouter name is not one model)
        PACER_PI_CONTEXT    context window in tokens — MUST match --param context_window
        PACER_PI_MAX_OUTPUT optional max output tokens

    Three more exist ONLY for the Anthropic-subscription arm and each defaults to today's
    behaviour, so an unset environment produces a byte-identical config to before:

        PACER_PI_PROVIDER_ID  provider key in models.json (default "pacer-run"). Must be
                              "anthropic" for subscription auth: pi looks a credential up
                              BY PROVIDER ID, in auth.json and then in the per-provider
                              env vars, so a provider called "pacer-run" can never reach
                              the anthropic OAuth token however it is supplied.
        PACER_PI_API          wire protocol (default "openai-completions"). Anthropic's
                              own endpoint needs "anthropic-messages".
        PACER_PI_AUTH_MODE    "key" (default) writes apiKey into models.json, which is
                              what a proxied OpenRouter run needs. "store" omits the field
                              and copies ~/.pi/agent/auth.json in, so pi resolves the
                              credential itself — and, for OAuth, refreshes it mid-run.

    FAIL-CLOSED: a base URL without a context is refused rather than run against pi's
    global default, because that is exactly the silent drift this function exists to stop.
    Likewise auth_mode=store without a readable auth.json, which otherwise reaches the API
    unauthenticated and returns a 401 that looks like a model failure in the row.

    Returns (env-overlay, provider-name, model-id). The config dir is per-run, so pi's
    session store starts empty too — no foreign transcripts, the incident-57 shape that
    --no-session also guards.
    """
    base_url = os.environ.get("PACER_PI_BASE_URL")
    auth_mode = (os.environ.get("PACER_PI_AUTH_MODE") or "key").lower()
    if auth_mode not in ("key", "store"):
        raise RuntimeError(f"PACER_PI_AUTH_MODE must be 'key' or 'store', got {auth_mode!r}.")
    # A base URL is not the only reason to write a config. An OAuth provider pi already
    # knows (openai-codex, anthropic) carries its own endpoint, and declaring one would
    # be wrong — but its context window still has to be stated rather than inherited from
    # pi's bundled registry, which is exactly the unrecorded parameter this function
    # exists to eliminate. So store mode configures too, with no baseUrl field.
    if not base_url and auth_mode != "store":
        return None
    ctx = os.environ.get("PACER_PI_CONTEXT")
    if not ctx:
        raise RuntimeError(
            "This run configures pi (PACER_PI_BASE_URL and/or _AUTH_MODE=store) but "
            "PACER_PI_CONTEXT is not set. The context window is a recorded parameter of "
            "the run and pi enforces it, so it must be stated, not inherited from "
            "~/.pi/agent/models.json or from pi's own model registry. Set both "
            "(scripts/pi-openrouter-arm.sh does) and pass the same value as "
            "--param context_window=."
        )
    provider = os.environ.get("PACER_PI_PROVIDER_ID") or "pacer-run"
    # Read the credential store BEFORE creating anything, so a misconfigured subscription
    # run leaves no directory behind (the leak per_run_env was fixed for on 2026-08-04).
    auth_src = Path.home() / ".pi" / "agent" / "auth.json"
    if auth_mode == "store":
        # Existence of the file is NOT the check. It is there on any machine that ever
        # configured any provider — this one held an `openrouter` key and no `anthropic`
        # entry — and pi answers a missing credential by skipping the provider, so the run
        # starts, reaches the API unauthenticated and records a model failure. Require the
        # credential this run will actually ask for, by provider id.
        stored: set[str] = set()
        if auth_src.is_file():
            try:
                stored = set(json.loads(auth_src.read_text()).keys())
            except (ValueError, OSError) as exc:
                raise RuntimeError(f"{auth_src} is unreadable: {exc}") from exc
        env_fallback = any(os.environ.get(v) for v in
                           (f"{provider.upper()}_OAUTH_TOKEN", f"{provider.upper()}_API_KEY"))
        if provider not in stored and not env_fallback:
            raise RuntimeError(
                f"PACER_PI_AUTH_MODE=store needs a credential for provider {provider!r}, and "
                f"{auth_src} has {sorted(stored) or 'none'}. Log in first: run `pi`, then "
                "`/login`, and pick the provider ('Anthropic (Claude Pro/Max)', "
                "'OpenAI Codex', ...). Claude Code's own ~/.claude/.credentials.json is NOT "
                "a substitute — pi refreshes with its own OAuth client_id, so that file's "
                "refresh token is rejected and its access token expires roughly hourly, "
                "mid-batch."
            )
    # NOT under /tmp. The sandbox mounts a tmpfs over /tmp and binds back only the
    # agent's working directory (harnesses/_util.py), so a config dir left in the
    # default tempdir simply does not exist inside the namespace: measured 2026-08-04,
    # pi started, found no provider, emitted zero events and exited in one second, and
    # the run reached the e2e stage with an empty implementation. ~/.cache is on the
    # bound root and is not in the hide list, so it survives into the sandbox.
    cache_root = Path.home() / ".cache" / "pacer-pi"
    cache_root.mkdir(parents=True, exist_ok=True)
    cfg_dir = Path(tempfile.mkdtemp(prefix="cfg-", dir=cache_root))
    # PACER_PI_CONTEXT=provider-default leaves the window to the provider, which for a
    # hosted model is what the Anthropic arms have always done. It is a STATED choice, not
    # an omitted field: the run still records context_window=provider-default, so the row
    # says which regime it was in. Silently leaving the variable unset is still refused
    # above — "unset" and "deliberately the provider's" are different claims and the
    # dataset has already been burned once by not distinguishing them
    # (findings/2026-08-05-the-context-window-is-not-in-the-model-name.md).
    entry: dict = {"id": model}
    if ctx != PROVIDER_DEFAULT:
        entry["contextWindow"] = int(ctx)
    max_out = os.environ.get("PACER_PI_MAX_OUTPUT")
    if max_out and max_out != PROVIDER_DEFAULT:
        entry["maxTokens"] = int(max_out)
    # A model pi doesn't already know (any provider id other than its own bundled ones
    # -- "pacer-run" here always is) gets its "reasoning" capability from THIS entry
    # (provider-composer.js: modelFromJson sets `reasoning: definition.reasoning ??
    # false`), not inherited from anywhere. --thinking / PACER_PI_THINKING alone does
    # nothing without it: confirmed 2026-08-05 by two real cluster runs against
    # qwen3.6 on local ollama through this exact code path -- one with `reasoning`
    # unset produced zero "type":"thinking" blocks despite a passed --thinking level,
    # the other with it set produced dozens (findings/2026-08-05-pi-needs-reasoning-
    # true-for-custom-providers.md). This is why pi+OpenRouter arms measured real
    # reasoning without this flag (they override pi's OWN "openrouter" provider,
    # which already knows some models reason) while a from-scratch provider name like
    # "pacer-run" never could. Opt-in and scoped to what was actually verified: only
    # when the caller states a thinking level AND the request shape for it.
    thinking_level = os.environ.get("PACER_PI_THINKING")
    thinking_format = os.environ.get("PACER_PI_THINKING_FORMAT")
    if thinking_level and thinking_level != "off":
        entry["reasoning"] = True
    spec = {
        "api": os.environ.get("PACER_PI_API") or "openai-completions",
        "authHeader": True,
        "models": [entry],
    }
    if thinking_format:
        spec["compat"] = {"thinkingFormat": thinking_format}
    if base_url:
        # Omitted entirely for a provider pi already routes itself (openai-codex talks to
        # ChatGPT's backend, not to api.openai.com). An empty string is not the same as a
        # missing key here: it would be written into the config and used.
        spec["baseUrl"] = base_url
    if auth_mode == "key":
        spec["apiKey"] = os.environ.get("PACER_PI_API_KEY", "proxied")
    else:
        # No apiKey field at all: pi's lookup order is runtime override, then apiKey from
        # auth.json, then the OAuth token from auth.json (auto-refreshed under a lock),
        # then the env var. A literal apiKey here would short-circuit all of that.
        if auth_src.is_file():
            shutil.copy2(auth_src, cfg_dir / "auth.json")
    (cfg_dir / "models.json").write_text(json.dumps({"providers": {provider: spec}}, indent=2))
    # httpIdleTimeoutMs (pi default 300_000 = 5min): a slow node-local-ollama model can sit
    # quiet for well over 5 minutes producing its first token, especially a large dense
    # (non-MoE) model at a big context window with no thinking to stream early. pi then
    # calls the request "terminated" and the row records an infrastructure failure with
    # zero output, though the OLLAMA SERVER'S OWN log shows the request completed with 200
    # -- pi gave up before the (correct, if slow) response finished. Confirmed 2026-08-07:
    # devstral-small-2:24b, 4/4 turns "terminated" at 12-15 minutes each, all 4 matching
    # ollama GIN log lines are 200s. 1800000 (30min) comfortably covers what's been
    # observed and stays well inside a cell's own timeout_min budget (120min).
    (cfg_dir / "settings.json").write_text(json.dumps({
        "httpIdleTimeoutMs": int(os.environ.get("PACER_PI_HTTP_IDLE_TIMEOUT_MS", "1800000")),
    }, indent=2))
    print(f"pi: per-run config {cfg_dir} — {provider} -> "
          f"{base_url or 'provider default endpoint'}, "
          f"context {'provider default' if ctx == PROVIDER_DEFAULT else format(int(ctx), ',') + ' tokens'}, "
          f"model {model}, auth {auth_mode}, "
          f"thinking {os.environ.get('PACER_PI_THINKING') or 'pi default (medium)'}")
    return {"PI_CODING_AGENT_DIR": str(cfg_dir)}, provider, model


def _discard(cfg_dir: "Path | None") -> None:
    """Remove a per-run pi config dir. Small individually, unbounded over a campaign."""
    if cfg_dir is None or not cfg_dir.exists():
        return
    shutil.rmtree(cfg_dir, ignore_errors=True)


def _configured_providers() -> set[str]:
    """
    Provider names the operator has declared in pi's own models.json. Empty set if
    the file is absent, which is the default state and means "OpenRouter only".
    """
    path = Path.home() / ".pi" / "agent" / "models.json"
    try:
        return set((json.loads(path.read_text()).get("providers") or {}).keys())
    except (OSError, ValueError, AttributeError):
        return set()


class PiHarness:
    def run(
        self,
        impl_dir: Path,
        model: str,
        prompt: str,
        dry_run: bool,
        max_turns: int,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        stall_event=None,
        blocked_seconds=None,  # accepted for interface parity; pi keeps wall-clock timeout
    ) -> RunStats:
        # `--provider` used to be hardcoded to "openrouter", on the assumption that
        # `model` is always a bare OpenRouter slug. That assumption died with the
        # logging proxy (scripts/llm_proxy.py): a run can now be served by a local
        # provider declared in ~/.pi/agent/models.json, and hardcoding the provider
        # made it unreachable from the pipeline.
        #
        # The rule cannot simply be "split on the first /": OpenRouter slugs are
        # themselves slash-shaped ("qwen/qwen3-coder-next"), and treating "qwen" as
        # a provider name would break every existing run. So: split only when the
        # leading segment is the name of a provider actually declared in
        # models.json. That is self-describing — a provider exists precisely because
        # somebody configured it — and it leaves the OpenRouter path untouched.
        # A per-run config (PACER_PI_BASE_URL) wins over the global one: it is the only
        # form in which the endpoint and the context window are stated together.
        env_overlay: dict[str, str] = {}
        cfg_dir: "Path | None" = None
        per_run = per_run_config(model)
        if per_run:
            env_overlay, provider, model = per_run
            cfg_dir = Path(env_overlay["PI_CODING_AGENT_DIR"])
        else:
            provider = "openrouter"
            if "/" in model:
                head = model.split("/", 1)[0]
                if head in _configured_providers():
                    provider = head
        # --no-session: pi otherwise writes the transcript into ~/.pi/agent/sessions,
        # which the sandbox does NOT mask — PACER_SANDBOX_HIDE names the specs, arch and
        # orchestration trees, not a harness's own store. After one spec run that store
        # holds a transcript quoting the acceptance tests, and the next run's agent can
        # read it: incident 57, in pi's clothing. This harness makes exactly one call and
        # never resumes, so nothing needs the session to survive.
        cmd = ["pi", "--mode", "json", "--no-session",
               "--provider", provider, "--model", model, "--approve"]
        # THINKING LEVEL. On a reasoning model this is not a detail: measured on the first
        # gpt-5.6-terra cells, 33% and 32% of all output tokens were reasoning tokens —
        # billed at the output rate, and the level decides how many there are. pi's own
        # default is "medium" (core/defaults.js), opencode drives the same thing through a
        # different parameter (reasoningEffort) whose default need not agree. Comparing two
        # harnesses at two unstated levels measures the levels, not the harnesses.
        #
        # So it is stated here, or not used at all. Left unset the command is unchanged and
        # every existing arm behaves exactly as before — but then the row cannot say what
        # the level was, and by campaign rule (context window is recorded on every run) it must be reported alongside
        # the model, like the context window and a local model's quantisation.
        thinking = os.environ.get("PACER_PI_THINKING")
        if thinking:
            cmd += ["--thinking", thinking]
        cmd.append(prompt)
        # No documented working-directory flag — pi uses the process cwd.
        # No documented --max-turns CLI flag — enforced externally instead,
        # by counting turn_start events in the stream (see run_streaming's
        # docstring and _util.DEFAULT_TIMEOUT_S's comment for why this
        # matters: a single hung tool call inside one turn can otherwise
        # burn tens of millions of tokens before a wall-clock timeout alone
        # would catch it).

        if dry_run:
            print(f"[DRY RUN] Would run in {impl_dir} (cwd):\n  {' '.join(cmd)}")
            return RunStats(completed=False, termination_reason="unknown")

        # Run inside the filesystem sandbox that hides the acceptance tests and the
        # orchestration tree. No-op unless the runner set $PACER_SANDBOX_HIDE;
        # fail-closed if it did and bwrap is missing.
        cmd = sandbox_command(cmd, impl_dir)

        log_path = new_log_path(HARNESS_NAME, "jsonl")
        try:
            result = run_streaming(
                cmd, cwd=impl_dir, log_path=log_path, timeout_s=timeout_s,
                max_turns=max_turns, stall_event=stall_event, turn_marker=b'"type":"turn_start"',
                # message_update repeats the whole message on every streamed delta, so a
                # transcript grows quadratically: 99.6 % of a real 452 MB spec-001
                # transcript (36,135 events, 450.7 MB) was these, and this parser counts
                # only message_end. Dropped at write time — see _filter_lines.
                # Both spacings: pi emits compact JSON today, and a marker that silently
                # stops matching if it ever pretty-prints would quietly restore the 452 MB.
                drop_markers=[b'"type":"message_update"', b'"type": "message_update"'],
                env=({**os.environ, **env_overlay} if env_overlay else None),
            )
        except FileNotFoundError:
            _discard(cfg_dir)
            return RunStats(
                completed=False, termination_reason="error",
                error_message="`pi` executable not found on PATH",
            )
        finally:
            # The generated config is not evidence — what it contained is printed at
            # startup and its effect is on the row. Left behind it accumulates one
            # directory per run, quietly, for the whole campaign.
            _discard(cfg_dir)

        if result.exceeded_turns:
            print(
                f"warning: pi exceeded max_turns={max_turns} and was killed. Partial "
                f"transcript up to that point is at {log_path}.",
                file=sys.stderr,
            )
        elif getattr(result, "no_output", False):
            print(
                "ERROR: pi produced NO OUTPUT AT ALL. The model or provider is "
                "not answering. This is an infrastructure failure, not a result — "
                "the run must not be recorded as data.",
                file=sys.stderr,
            )
        elif result.timed_out:
            print(
                f"warning: pi exceeded the {timeout_s}s timeout and was killed "
                f"(process tree, including any child processes it spawned). Partial "
                f"transcript up to that point is at {log_path} — it was written live, "
                f"not just at the end, so it survives the kill.",
                file=sys.stderr,
            )

        events = []
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue

        turns = sum(1 for ev in events if ev.get("type") == "turn_start")
        tool_calls = sum(1 for ev in events if ev.get("type") == "tool_execution_start")
        retries = sum(1 for ev in events if ev.get("type") == "auto_retry_start")
        agent_ended = any(ev.get("type") == "agent_end" for ev in events)
        session_id = next((ev.get("id") for ev in events if ev.get("type") == "session"), None)

        prompt_tokens = completion_tokens = total_tokens = cache_read = cache_write = 0
        reasoning_tokens = 0
        cost_usd = 0.0
        model_resolved = None
        found_any_usage = False
        provider_errors: list[str] = []
        # The stop reason of the LAST assistant message. pi ends its loop on a message
        # that carries no tool call, and a message cut off at the output ceiling carries
        # none — so a truncation and a completion are indistinguishable in the exit code.
        # See the `truncated` branch below for what that cost.
        last_assistant_stop: str | None = None
        truncated_messages = 0
        for ev in events:
            if ev.get("type") != "message_end":
                continue
            message = ev.get("message") or {}
            if message.get("role") == "assistant":
                last_assistant_stop = message.get("stopReason")
                if message.get("stopReason") == "length":
                    truncated_messages += 1
            # A message the PROVIDER refused carries a full usage block of zeros, and
            # pi exits 0 regardless. Measured 2026-08-04 against the Anthropic
            # subscription: a 400 "You're out of extra usage" produced stopReason
            # "error", usage all zeros, exit code 0 — which this parser would have
            # recorded as termination_reason "success" at a cost of $0.00. Invariant 10
            # is explicit that an absent cost is unknown while a zero cost is a claim,
            # so a refused message must contribute NEITHER a number nor a success.
            if message.get("errorMessage") or message.get("stopReason") == "error":
                provider_errors.append(str(message.get("errorMessage") or "stopReason=error"))
                continue
            usage = message.get("usage")
            if not usage:
                continue
            found_any_usage = True
            model_resolved = message.get("model") or model_resolved
            prompt_tokens += usage.get("input", 0) or 0
            completion_tokens += usage.get("output", 0) or 0
            total_tokens += usage.get("totalTokens", 0) or 0
            cache_read += usage.get("cacheRead", 0) or 0
            cache_write += usage.get("cacheWrite", 0) or 0
            # Subset of output, not an addend — see RunStats.reasoning_tokens.
            reasoning_tokens += usage.get("reasoning", 0) or 0
            cost = usage.get("cost") or {}
            cost_usd += cost.get("total", 0) or 0

        if not found_any_usage:
            print(
                f"warning: no message_end usage data found in {len(events)} pi events — "
                f"either the run produced no completed assistant messages, or pi's "
                f"schema has changed since 2026-07-10 and pi_harness.py needs "
                f"updating. Raw events at {log_path}",
                file=sys.stderr,
            )

        if getattr(result, "stalled", False):
            # The acceptance suite stopped moving — the agent reached a fixed point
            # below full pass and was churning. A real result (the e2e score stands),
            # just cut short of the budget it would otherwise have burned.
            termination_reason = "no_progress"
        elif getattr(result, "killed_externally", False):
            # SIGKILLed by something that was not us and not the OOM killer. We do
            # not know what, so we do not claim to — but the run measured nothing.
            termination_reason = "killed_externally"
        elif getattr(result, "oom_killed", False):
            # The machine ran out of memory mid-run. Not a result — the box died
            # under us. Takes priority over timeout/error below, because it is the
            # *cause* of whatever they would otherwise have reported.
            termination_reason = "oom_killed"
        elif getattr(result, "no_output", False):
            # The provider never answered. Not a result — an outage.
            termination_reason = "no_output"
        elif result.exceeded_turns:
            termination_reason = "max_turns"
        elif result.timed_out:
            termination_reason = "timeout"
        elif result.returncode != 0:
            termination_reason = "error"
        elif provider_errors and not found_any_usage:
            # Every assistant message was refused by the provider and nothing was
            # produced: an outage or a quota wall, not a model result. Same class as
            # no_output — the provider did answer, but with a refusal, and the run
            # measured nothing. Routed to invalid_runs.jsonl, never counted as a red cell.
            termination_reason = "no_output"
        elif last_assistant_stop == "error":
            # THE PROVIDER ENDED THE RUN, NOT THE MODEL. pi auto-retries a failed
            # message (maxAttempts 3); when every retry fails it emits agent_end and
            # exits 0 — so without this branch the run falls through to `success`
            # below. 2026-09-24 scan of the frozen corpus: 78 of 163 pi +
            # qwen3-coder:30b-a3b rows ended exactly so ("Stream ended without
            # finish_reason", median 104 s, none green), plus a handful of other
            # local arms on "Request timed out." / "terminated". Routed to
            # invalid_runs.jsonl by the runner.
            termination_reason = "provider_error"
        elif last_assistant_stop == "length":
            # THE RUN WAS CUT OFF, NOT FINISHED. pi's loop ends on an assistant message
            # with no tool call — and a message truncated at the provider's output
            # ceiling has none, because the model never got as far as emitting one. pi
            # then reports agent_end and exits 0, so without this branch the run is
            # recorded as `success` and its half-written code is graded as a capability
            # result.
            #
            # Measured 2026-08-07, pi + poolside/laguna-s-2.1:free: 14 of 20 cells red,
            # every one of them ending on a single `thinking` block of exactly 16,384
            # output tokens, 100 % reasoning, no text and no tool call. Thirteen never
            # called ./verify.sh at all. The cause was ours — pi sends no `max_tokens`
            # unless PACER_PI_MAX_OUTPUT is set, so the provider default applied, while
            # claude-code sends 32,000 explicitly and never hit the wall on the same
            # model over 28 cells. A model that spends 85 % of its output on reasoning
            # fills 16k in one message.
            #
            # Named rather than folded into `no_progress` or `error`: the agent was
            # working and the provider was healthy. What failed is the output budget,
            # and the fix is to raise it — which the name has to say, or the next
            # campaign quietly repeats it.
            termination_reason = "truncated"
        elif agent_ended:
            termination_reason = "success"
        else:
            termination_reason = "unknown"

        stats: RunStats = {
            "turns": turns,
            "tool_calls": tool_calls,
            "retries": retries,
            "session_id": session_id,
            "completed": ((not result.timed_out) and (not result.exceeded_turns)
                          and result.returncode == 0 and agent_ended
                          # pi reports agent_end and exits 0 even when every message was
                          # refused; that is not a completed run.
                          and not (provider_errors and not found_any_usage)),
            "termination_reason": termination_reason,
            "exit_code": result.returncode,
            "raw_log_path": str(log_path),
        }
        if truncated_messages:
            # Not only the final one: a run can be truncated mid-way, recover, and finish
            # normally. That is a different thing from ending on a truncation, and the two
            # are worth telling apart without re-reading the transcript.
            stats["truncated_messages"] = truncated_messages
        if model_resolved:
            stats["model_resolved"] = model_resolved
        if found_any_usage:
            stats["prompt_tokens"] = prompt_tokens
            stats["completion_tokens"] = completion_tokens
            stats["cache_read_tokens"] = cache_read
            stats["cache_creation_tokens"] = cache_write
            stats["total_tokens"] = total_tokens or (prompt_tokens + completion_tokens)
            # Only when the provider actually reported thinking. A model that did
            # not think and a provider that does not say are both "0" on the wire,
            # so record the figure only where some turn reported one.
            if reasoning_tokens:
                stats["reasoning_tokens"] = reasoning_tokens
            # Only record a cost the provider actually priced. A local ollama model has
            # no pricing table, so pi reports cost.total = 0.0 for a run that really did
            # consume tokens — measured 2026-08-04, qwen3:1.7b, 2056 tokens, "cost" 0.0.
            # Writing that through would put a literal 0 into the cost column next to
            # OpenRouter rows that cost real money, and invariant 10 is explicit: an
            # absent cost is unknown, a zero cost is a claim. Tokens are still recorded —
            # they are the honest measure for a self-hosted arm.
            if cost_usd > 0:
                stats["cost_usd"] = cost_usd

        if result.exceeded_turns:
            stats["error_message"] = f"pi exceeded max_turns={max_turns} and was killed"
        elif result.timed_out:
            stats["error_message"] = f"pi exceeded {timeout_s}s and was killed"
        elif getattr(result, "stalled", False):
            # The harness stopped pi itself (run_streaming returns returncode None for
            # its own kill paths). Before 2026-09-24 this fell through to the branch
            # below and every no_progress row read "pi exited None:" — which was then
            # mistaken for 239 heap deaths (ANALYSIS-PLAN (l)).
            stats["error_message"] = ("no progress: the acceptance suite returned the identical "
                                      "failing set repeatedly; the harness stopped pi")
        elif result.returncode != 0:
            stats["error_message"] = f"pi exited {result.returncode}: {result.stderr[:500]}"
        elif provider_errors:
            # Recorded even when some usage WAS found: a partially refused run is a fact
            # about the provider that the row must carry, not something to smooth over.
            stats["error_message"] = (f"{len(provider_errors)} provider error(s), first: "
                                      f"{provider_errors[0][:400]}")

        return stats
