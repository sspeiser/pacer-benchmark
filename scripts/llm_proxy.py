#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.12"
# ///
"""
scripts/llm_proxy.py
=====================
An OpenAI-compatible proxy that makes the model a **known quantity**.

Why this exists
---------------
"qwen/qwen3-coder-next" is not a model. Sent to OpenRouter it is a name that a
load balancer resolves, per request, to one of many upstream providers at
different quantisations (fp4 / fp8 / bf16 / "unknown") and with context windows
that have been observed to differ by 16x between endpoints serving the same name.
Nothing in the request pins any of that, and nothing in either harness's
transcript records it.

That is not a footnote for an experiment whose next question is **how small a
model can get away with the task**. Quantisation *is* model size. Assigned at
random by a load balancer, it is the independent variable, unmeasured — and a
cell that scored badly may simply have been served by a more aggressively
quantised endpoint, or a degraded one, and we would have written it down as a
fact about the model, or worse, about the technology stack.

`resolve_providers.py` recovers *some* of this after the fact, from OpenRouter's
generation endpoint. This closes the loop from the other side: it **pins** the
routing before the request leaves, and **records** what actually served it.

What it does
------------
1. **Pins provider routing.** Injects OpenRouter's `provider` block into every
   request: an explicit `order`, `allow_fallbacks: false` (so a request either
   gets the endpoint you asked for or fails loudly — it never silently lands
   somewhere else), and an explicit `quantizations` allow-list. A run that cannot
   be served by the pinned endpoint is a run that does not happen, which is the
   correct outcome: no data beats wrong data.

2. **Counts tokens, always.** Ensures `stream_options.include_usage` is set, then
   reads usage out of the stream. Both harnesses happen to send that flag today;
   relying on them to keep doing so would be relying on a detail of somebody
   else's tool. Cost in dollars is recorded when the upstream reports it and is
   nice to have; **tokens are the measurement** and are never optional.

3. **Records what actually answered.** Upstream provider, resolved model,
   generation id, finish reason, latency, and the full token breakdown — one JSON
   line per API call, joinable to a run.

4. **Serves one model, when told to.** `--only-model` refuses a request for any
   other model string rather than relaying it. A coding CLI may reach for a second,
   cheaper model for side jobs (titles, summaries) or for a subagent it spawns; the
   run record names only the model on the command line, so those calls would be
   measured as if they were it.

5. **Streams without buffering.** SSE chunks are forwarded the instant they
   arrive and parsed on the way past. A proxy that accumulates the response and
   forwards it at the end would silently destroy the interactivity of every
   agent behind it and inflate every latency measurement taken through it.

It is deliberately not OpenRouter-specific: point `--upstream` at an ollama or
vLLM server and the provider-pinning simply becomes a no-op, while the token
accounting keeps working. That is the local-model arm of the experiment.

Usage
-----
    # OpenRouter, pinned to one provider at one quantisation
    uv run scripts/llm_proxy.py --port 8787 \
        --upstream https://openrouter.ai/api/v1 \
        --provider-order DeepInfra --quantizations fp8

    # A local model: no routing to pin, same accounting
    uv run scripts/llm_proxy.py --port 8787 --upstream http://localhost:11434/v1

The runner points the harnesses at it by environment (ANTHROPIC_BASE_URL for
claude-code, PACER_PI_BASE_URL for pi); see scripts/replicate.py for the
per-routing recipes.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOG = ROOT / "logs" / "proxy" / "calls.jsonl"


class Config:
    def __init__(self, args: argparse.Namespace) -> None:
        self.upstream: str = args.upstream.rstrip("/")
        self.api_key: str | None = args.api_key or _discover_key(self.upstream)
        self.order: list[str] = [p for p in (args.provider_order or "").split(",") if p]
        self.quantizations: list[str] = [q for q in (args.quantizations or "").split(",") if q]
        self.allow_fallbacks: bool = args.allow_fallbacks
        self.require_parameters: bool = args.require_parameters
        self.log_path: Path = Path(args.log)
        self.run_id: str | None = args.run_id
        self.trace: bool = args.trace
        self.only_model: str | None = args.only_model
        self.lock = threading.Lock()

    @property
    def is_openrouter(self) -> bool:
        return "openrouter.ai" in self.upstream


def _discover_key(upstream: str) -> str | None:
    """
    A local model needs no key. OpenRouter does — reuse the one the harnesses
    already authenticated with rather than inventing a second place to keep it.

    $OPENROUTER_API_KEY comes first. The auth.json files below belong to `pi` and
    `opencode`; reading a key out of a tool's config is fine as a fallback but must
    not be the only way in, or uninstalling that tool takes the OpenRouter arm with it.
    """
    if "openrouter.ai" not in upstream:
        return None
    env_key = os.environ.get("OPENROUTER_API_KEY")
    if env_key:
        return env_key
    for path, keys in (
        (Path.home() / ".pi/agent/auth.json", ("openrouter", "key")),
        (Path.home() / ".local/share/opencode/auth.json", ("openrouter", "key")),
    ):
        if not path.exists():
            continue
        try:
            node = json.loads(path.read_text())
            for k in keys:
                node = node[k]
            if isinstance(node, str) and node.startswith("sk-or-"):
                return node
        except (KeyError, TypeError, ValueError):
            continue
    return None


def pin_routing(body: dict, cfg: Config, anthropic: bool = False) -> dict:
    """
    Force the request onto a known endpoint, and make it count its own tokens.

    `allow_fallbacks: false` is the load-bearing line. With fallbacks on, an
    unavailable pinned provider means OpenRouter quietly serves the request from
    somewhere else — which is precisely the silent substitution this whole file
    exists to prevent. Failing the request is the correct behaviour: a run that
    cannot be served by the endpoint under test must not happen at all, because
    its result would be attributed to the endpoint it never touched.
    """
    if cfg.is_openrouter and (cfg.order or cfg.quantizations):
        provider: dict = dict(body.get("provider") or {})
        if cfg.order:
            provider["order"] = cfg.order
        if cfg.quantizations:
            provider["quantizations"] = cfg.quantizations
        provider["allow_fallbacks"] = cfg.allow_fallbacks
        if cfg.require_parameters:
            provider["require_parameters"] = True
        body["provider"] = provider

    # Tokens are the measurement; never let them be optional. Both harnesses set
    # this today, but that is their choice, not our guarantee.
    #
    # Anthropic's Messages API is exempt: it has no `stream_options`, and reports
    # usage unconditionally in `message_start`/`message_delta`. There is nothing to
    # force, and injecting an unknown field into a request we don't own is how you
    # earn a 400 from a strict endpoint.
    if body.get("stream") and not anthropic:
        opts = dict(body.get("stream_options") or {})
        opts["include_usage"] = True
        body["stream_options"] = opts

    return body


class Call:
    """What we learn about one API call as its response goes past."""

    # Sampling settings change what a model produces, and they arrive from places
    # nobody is watching: an ollama model ships its own defaults in the manifest
    # (qwen3.6 carries temperature 1, top_p 0.95, top_k 20, presence_penalty 1.5),
    # and each harness has opinions of its own. None of it was ever recorded. If the
    # standard is "every parameter is known", these are parameters.
    SAMPLING_KEYS = (
        "temperature", "top_p", "top_k", "min_p", "presence_penalty",
        "frequency_penalty", "repetition_penalty", "seed", "max_tokens",
        "max_completion_tokens", "reasoning", "reasoning_effort",
        # Anthropic's name for the reasoning switch, and the one that decides
        # whether a thinking arm is actually thinking. Recorded verbatim: whether
        # the endpoint honours it is exactly the thing we cannot take on trust.
        "thinking",
    )

    def __init__(self, model_requested: str | None, stream: bool, body: dict | None = None,
                 anthropic: bool = False) -> None:
        self.started = time.monotonic()
        self.model_requested = model_requested
        self.stream = stream
        self.anthropic = anthropic
        self.sampling = {
            k: body[k] for k in self.SAMPLING_KEYS if body and k in body
        } if body else {}
        self.generation_id: str | None = None
        self.model_resolved: str | None = None
        self.provider: str | None = None
        self.finish_reason: str | None = None
        self.usage: dict = {}
        self.error: str | None = None

    def observe(self, obj: dict) -> None:
        """Pull identity/usage out of a chunk or a whole response. Never raises."""
        self.generation_id = obj.get("id") or self.generation_id
        self.model_resolved = obj.get("model") or self.model_resolved
        # OpenRouter names the upstream that actually served the request right in
        # the payload. This is the answer to "which model really ran".
        self.provider = obj.get("provider") or self.provider
        if isinstance(obj.get("usage"), dict):
            # Anthropic splits one call's usage across two events — `message_start`
            # carries input/cache counts, `message_delta` the final output count —
            # so its usage accumulates. OpenAI sends one complete usage object and
            # must not: a later chunk replacing an earlier one is the point.
            if self.anthropic:
                self.usage = {**self.usage, **obj["usage"]}
            else:
                self.usage = obj["usage"]
        for choice in obj.get("choices") or []:
            if isinstance(choice, dict) and choice.get("finish_reason"):
                self.finish_reason = choice["finish_reason"]

        if not self.anthropic:
            return

        # Streaming Messages nests identity+usage one level down, in `message_start`;
        # a non-streaming response carries them at the top level, which the generic
        # code above already handled.
        message = obj.get("message")
        if isinstance(message, dict):
            self.generation_id = message.get("id") or self.generation_id
            self.model_resolved = message.get("model") or self.model_resolved
            # OpenRouter names the upstream inside `message` on this API, not beside
            # it. Read only at the top level (as the OpenAI path does) it is never
            # found, and every Anthropic-API call records provider=null — the one
            # field the pinning exists to confirm.
            self.provider = message.get("provider") or self.provider
            if isinstance(message.get("usage"), dict):
                self.usage = {**self.usage, **message["usage"]}
        # `stop_reason` is Anthropic's `finish_reason`: top-level when the response
        # is whole, inside `delta` on the `message_delta` event when it is streamed.
        delta = obj.get("delta")
        stop = obj.get("stop_reason") or (delta.get("stop_reason") if isinstance(delta, dict) else None)
        if stop:
            self.finish_reason = stop

    def canonical_usage(self) -> dict:
        """
        One token vocabulary for the dataset, whichever API produced the call.

        Anthropic and OpenAI disagree on names for the same quantities
        (`input_tokens`/`prompt_tokens`, `output_tokens`/`completion_tokens`) and
        Anthropic reports no total at all. Normalising here rather than at analysis
        time keeps `logs/proxy/calls.jsonl` one schema; the alternative is every
        reader of the file having to know which arm wrote each line.

        `total_tokens` is summed only when both halves are present. A sum of one
        known and one missing number is a wrong number, and a wrong token count is
        worse than an absent one — the whole file exists to be trusted.
        """
        u = self.usage or {}
        if not self.anthropic:
            return {
                "prompt_tokens": u.get("prompt_tokens"),
                "completion_tokens": u.get("completion_tokens"),
                "total_tokens": u.get("total_tokens"),
                "cost_usd": u.get("cost"),
                "cache_read_tokens": None,
                "cache_creation_tokens": None,
            }
        prompt, completion = u.get("input_tokens"), u.get("output_tokens")
        return {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": (prompt + completion) if prompt is not None and completion is not None else None,
            # Local endpoints price nothing; a missing cost is not a $0 cost.
            "cost_usd": u.get("cost"),
            "cache_read_tokens": u.get("cache_read_input_tokens"),
            "cache_creation_tokens": u.get("cache_creation_input_tokens"),
        }

    def record(self, cfg: Config) -> None:
        u = self.canonical_usage()
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "run_id": cfg.run_id,
            "model_requested": self.model_requested,
            "model_resolved": self.model_resolved,
            "provider": self.provider,
            "generation_id": self.generation_id,
            "finish_reason": self.finish_reason,
            "latency_s": round(time.monotonic() - self.started, 3),
            "stream": self.stream,
            # Absent, not zero, when the upstream did not say — a missing count is
            # not a measured zero, and pooling the two would understate real usage.
            "prompt_tokens": u["prompt_tokens"],
            "completion_tokens": u["completion_tokens"],
            "total_tokens": u["total_tokens"],
            "cost_usd": u["cost_usd"],
            "cache_read_tokens": u["cache_read_tokens"],
            "cache_creation_tokens": u["cache_creation_tokens"],
            "api": "anthropic" if self.anthropic else "openai",
            # Whatever the client actually asked for, verbatim. See SAMPLING_KEYS.
            "sampling": self.sampling or None,
            "pinned_order": cfg.order or None,
            "pinned_quantizations": cfg.quantizations or None,
            "allow_fallbacks": cfg.allow_fallbacks if cfg.is_openrouter else None,
            "error": self.error,
        }
        with cfg.lock:
            cfg.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(cfg.log_path, "a") as f:
                f.write(json.dumps(rec) + "\n")

        tok = rec["total_tokens"]
        print(
            f"  {rec['model_resolved'] or rec['model_requested']}"
            f"  via {rec['provider'] or '?'}"
            f"  {tok if tok is not None else '?'} tok"
            f"  {rec['latency_s']}s"
            f"{'  ERROR: ' + self.error if self.error else ''}",
            flush=True,
        )


def make_handler(cfg: Config):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _upstream_request(self, body: bytes) -> urllib.request.Request:
            req = urllib.request.Request(
                f"{cfg.upstream}{self.path.replace('/v1', '', 1) if self.path.startswith('/v1') else self.path}",
                data=body,
                method="POST",
            )
            req.add_header("Content-Type", "application/json")
            if cfg.api_key:
                req.add_header("Authorization", f"Bearer {cfg.api_key}")
            # OpenRouter attributes traffic with these; harmless elsewhere.
            req.add_header("HTTP-Referer", "https://github.com/pacer-experiments")
            req.add_header("X-Title", "pacer-experiments")
            return req

        def do_GET(self):  # noqa: N802 — /v1/models, health checks
            if cfg.trace:
                print(f"  <- GET {self.path}", flush=True)
            try:
                req = urllib.request.Request(
                    f"{cfg.upstream}{self.path.replace('/v1', '', 1)}", method="GET"
                )
                if cfg.api_key:
                    req.add_header("Authorization", f"Bearer {cfg.api_key}")
                with urllib.request.urlopen(req, timeout=30) as r:
                    payload = r.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except Exception as e:
                self._fail(502, f"upstream GET failed: {e}")

        def do_POST(self):  # noqa: N802
            if cfg.trace:
                print(f"  <- POST {self.path}", flush=True)
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n)
            try:
                body = json.loads(raw)
            except ValueError:
                return self._fail(400, "request body is not JSON")

            # Which API this is, decided per request by the path the client chose:
            # `/v1/messages` is Anthropic, `/v1/chat/completions` is OpenAI. ollama
            # serves both, and Claude Code can only speak the former while pi and
            # opencode only speak the latter — so the proxy has to sit in front of
            # both to keep one token ledger across arms. Nothing else distinguishes
            # them reliably; both carry `model` and `stream`.
            #
            # Match on the PATH ONLY, with the query string stripped: Claude Code
            # (2.1.220) posts to `/v1/messages?beta=true`, so an endswith() on the
            # raw request target silently classified every one of its calls as
            # OpenAI. Nothing failed loudly — the call was relayed and logged — but
            # it was read with the wrong usage vocabulary, so `prompt_tokens`,
            # `completion_tokens`, `provider` and `model_resolved` all came back
            # null, and `stream_options` was injected into an Anthropic request the
            # comment in pin_routing() explicitly exempts. Found 2026-08-01 wiring
            # claude-code to OpenRouter; the ollama claude-code arm never hit it
            # because it bypasses the proxy entirely (hpc/array_task.sh).
            anthropic = self.path.split("?", 1)[0].rstrip("/").endswith("/messages")
            call = Call(body.get("model"), bool(body.get("stream")), body, anthropic=anthropic)

            # One run, one model. `--only-model` refuses anything else instead of
            # relaying it, and records the refusal.
            #
            # The measurement names ONE model, but the agent under test is a whole
            # CLI, and a CLI has its own opinions about which model to use for which
            # job: a cheap side model for titles and summaries, a different one for a
            # subagent it decides to spawn. None of that appears in the run record —
            # the row would still say it measured the model named on the command line.
            # Pointing $ANTHROPIC_BASE_URL at an upstream that does not serve those
            # other names makes them fail, but it fails them at the far end, as an
            # upstream 400, which reads like a provider problem. Refuse here, where
            # the reason is unambiguous and lands in the same ledger as everything
            # else about the run.
            if cfg.only_model and call.model_requested != cfg.only_model:
                call.error = (
                    f"refused: this proxy serves only {cfg.only_model!r}, "
                    f"the client asked for {call.model_requested!r}"
                )
                call.record(cfg)
                return self._fail(400, call.error)

            body = pin_routing(body, cfg, anthropic=anthropic)
            payload = json.dumps(body).encode()

            try:
                resp = urllib.request.urlopen(self._upstream_request(payload), timeout=600)
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")[:800]
                call.error = f"HTTP {e.code}: {detail}"
                call.record(cfg)
                # Pass the upstream's own error through verbatim. When routing is
                # pinned with allow_fallbacks=false, "no allowed provider can serve
                # this" arrives here — and the caller must see it, not a synthetic
                # 502 that hides which constraint could not be met.
                return self._fail(e.code, detail, raw=True)
            except Exception as e:
                call.error = f"{type(e).__name__}: {e}"
                call.record(cfg)
                return self._fail(502, f"upstream unreachable: {e}")

            if call.stream:
                self._relay_stream(resp, call)
            else:
                self._relay_once(resp, call)
            call.record(cfg)

        def _relay_stream(self, resp, call: Call) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            # An SSE body has no Content-Length, so under HTTP/1.1 it MUST be
            # framed — otherwise the client has no way to know the response ended
            # and simply waits forever. The whole response arrives, is parsed and
            # is logged, and the client still hangs: a failure that looks exactly
            # like a slow model. (Which is how it presented: the proxy logged a
            # complete 17-token answer in 0.954s while curl sat there until it was
            # killed.) Frame it explicitly.
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            # Forward every chunk the instant it arrives and parse it on the way
            # past. Accumulating and forwarding at the end would work, and would
            # destroy the interactivity of every agent behind this proxy while
            # inflating every latency it measures.
            pending = b""
            try:
                while True:
                    chunk = resp.read1(8192) if hasattr(resp, "read1") else resp.read(8192)
                    if not chunk:
                        break
                    try:
                        self.wfile.write(b"%X\r\n" % len(chunk) + chunk + b"\r\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        call.error = "client disconnected mid-stream"
                        return

                    pending += chunk
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        line = line.strip()
                        if not line.startswith(b"data:"):
                            continue
                        data = line[5:].strip()
                        if data in (b"[DONE]", b""):
                            continue
                        try:
                            call.observe(json.loads(data))
                        except ValueError:
                            pass  # a partial or non-JSON keepalive; the client still got it
            except Exception as e:
                call.error = f"{type(e).__name__}: {e}"

            # The terminating zero-length chunk. Without it the client waits for a
            # body that has, as far as it can tell, not finished arriving.
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _relay_once(self, resp, call: Call) -> None:
            payload = resp.read()
            try:
                call.observe(json.loads(payload))
            except ValueError:
                pass
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _fail(self, code: int, message: str, raw: bool = False) -> None:
            payload = (
                message.encode()
                if raw
                else json.dumps({"error": {"message": message, "type": "proxy_error"}}).encode()
            )
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):  # our own logging is the point; silence the default
            pass

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--upstream", default="https://openrouter.ai/api/v1")
    ap.add_argument("--api-key", help="defaults to the key the harnesses already use (OpenRouter only)")
    ap.add_argument("--provider-order", help="comma-separated OpenRouter provider names, e.g. 'DeepInfra,Novita'")
    ap.add_argument("--quantizations", help="comma-separated allow-list, e.g. 'fp8' or 'bf16'")
    ap.add_argument(
        "--allow-fallbacks", action="store_true",
        help="permit OpenRouter to serve from an unpinned provider if the pinned one cannot. "
             "OFF by default and should stay off: a silent substitution is exactly the thing "
             "this proxy exists to prevent.",
    )
    ap.add_argument(
        "--require-parameters", action="store_true",
        help="only route to providers that support every parameter sent (e.g. tool calling)",
    )
    ap.add_argument(
        "--only-model",
        help="Serve exactly this model string and refuse (HTTP 400, logged) any request "
             "for another. The guard against a harness quietly using a second model for "
             "side jobs or subagents while the run record names only one.",
    )
    ap.add_argument("--log", default=str(DEFAULT_LOG))
    ap.add_argument("--run-id", help="stamp every logged call with this run_id, to join against results.jsonl")
    ap.add_argument("--trace", action="store_true", help="log every inbound request line (debugging a client that will not connect)")
    args = ap.parse_args()

    cfg = Config(args)
    if cfg.is_openrouter and not cfg.api_key:
        sys.exit("No OpenRouter API key (looked in pi's and opencode's auth.json). Pass --api-key.")
    if cfg.is_openrouter and not cfg.order and not cfg.quantizations:
        print(
            "WARNING: talking to OpenRouter with no --provider-order and no --quantizations.\n"
            "         The upstream provider and quantisation are then chosen per request by a\n"
            "         load balancer, which is the thing this proxy exists to stop. Calls will\n"
            "         still be RECORDED, so you will at least know what ran — but they are not\n"
            "         PINNED, so the model is not held constant across the batch.",
            file=sys.stderr,
        )

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(cfg))
    srv.daemon_threads = True
    print(f"llm_proxy on http://127.0.0.1:{args.port}/v1  ->  {cfg.upstream}")
    if cfg.order or cfg.quantizations:
        print(
            f"  pinned: order={cfg.order or 'any'} quantizations={cfg.quantizations or 'any'} "
            f"allow_fallbacks={cfg.allow_fallbacks}"
        )
    print(f"  logging every call to {cfg.log_path}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")


if __name__ == "__main__":
    main()
