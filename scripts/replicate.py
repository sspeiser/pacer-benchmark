#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.12"
# dependencies = ["pyyaml"]
# ///
"""
scripts/replicate.py
====================
Independent replication of a stratified random sample of frozen cells.

The frozen dataset (results/results.jsonl) is what the papers cite. It is never
appended to. A replication re-runs a cell (implementation x harness x model x
specification) from the SAME recorded start point, with the SAME declared
parameters and provider routing, and records the outcome in
results/replication.jsonl (the campaign "replication") next to the run it replicates. Comparing the
two files is the evidence that the recorded outcomes reproduce independently of
the campaign infrastructure's history.

Three sub-commands:

  sample   draw the stratified plan (harness x provider-routing x stack), write
           results/replication-plan.jsonl. Deterministic given --seed.
  run      execute the plan (or a filtered part of it) through scripts/runner.py
           with --replicate-of; skips strata whose provider you cannot reach.
  compare  join replication rows to their frozen cells and print a table:
           recorded green k/n vs replicated green k/m per cell.

Provider routing classes (derived from each row's own fields, nothing guessed):

  anthropic                 claude-code driving an Anthropic model through its own login
                            (the campaign used a Claude subscription; an API key works the
                            same way). Rows carry no proxy and no measured cost. Whether the
                            row also DECLARED params.upstream=anthropic-subscription changes
                            nothing about the route, so both are one class.
  anthropic-extra-usage     pi driving an Anthropic model on the Anthropic OAuth login; billed
                            per token from the account's extra-usage balance. Used only for the
                            n=1 pi+sonnet probe, which is not a frozen arm and is never sampled.
  openai-codex-subscription pi declaring params.upstream=openai-codex-subscription (stored login)
  openrouter                proxy.upstream is OpenRouter (wire-level accounting available)
  ollama-local              params.cluster set, or a quantised local model tag, no proxy

Only FROZEN arms are sampled (the arm lists fixed by the analysis plan on
2026-08-13, copied below): pilots, early-stopped arms, probes and comparison
points are not cells the papers report, so they are not cells to replicate.

  preflight  per stratum: is everything this machine needs in place (CLI on
             PATH, key or login present, ollama serving the model at the declared
             window)? Prints ready / missing with the reason. Run this first.

`run` sets the harness environment per stratum itself, exactly as the campaign's
launch wrappers did (recipes in harness_recipe() below, documented in
release/provider-profiles.example.yaml), and SKIPS a cell whose prerequisites
are missing instead of producing a row that looks like a model failure.
What it does not do: stage models or log a harness in.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import urllib.request
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RESULTS = ROOT / "results" / "results.jsonl"
REPLICATION = ROOT / "results" / "replication.jsonl"
PLAN = ROOT / "results" / "replication-plan.jsonl"

from analysis_policy import ADMITTED_TERMINATIONS as ADMITTED, load_profile, withheld_arm  # one definition (ANALYSIS-PLAN (n))
HARNESSES = ("claude-code", "pi")  # opencode is excluded harness-level (not comparably configurable)

# Which cells are worth replicating is a property of the data, not a list: the
# sampler draws from cells with at least --min-n admitted runs (default 3) of a
# harness the kit can drive. Arm coverage is tabulated in results/flat/arms.csv.


def solved(row: dict) -> bool:
    e = row.get("e2e") or {}
    return e.get("fail") == 0 and e.get("skipped") == 0 and (e.get("pass") or 0) > 0


def routing(row: dict) -> str:
    params = row.get("params") or {}
    proxy = row.get("proxy") or {}
    up = str(params.get("upstream") or "")
    if row["model"].startswith("claude-") and not proxy:
        return "anthropic" if row["harness"] == "claude-code" else "anthropic-extra-usage"
    if up.startswith("openai"):
        return "openai-codex-subscription"
    if "openrouter" in str(proxy.get("upstream") or ""):
        return "openrouter"
    if params.get("cluster") or (":" in row["model"] and not proxy):
        return "ollama-local"
    return "other"


def load_frozen(path: Path) -> list[dict]:
    rows = [json.loads(l) for l in path.open() if l.strip()]
    return [
        r for r in rows
        if r.get("mode") == "spec"
        and r.get("harness") in HARNESSES
        and not r.get("campaign")  # the frozen campaign only, never earlier replications
        and not str(r.get("specs_ref", "")).startswith("injection/")  # P4 treatments are not the frozen corpus
        and (r.get("agent") or {}).get("termination_reason") in ADMITTED
    ]


def cells_of(rows: list[dict]) -> dict[tuple, list[dict]]:
    cells: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        cells[(r["harness"], r["model"], r["impl"], r["spec"])].append(r)
    return cells


# ---------------------------------------------------------------- sample ----
def cmd_sample(args: argparse.Namespace) -> None:
    rows = load_frozen(Path(args.results))
    if args.specs:
        keep = set(args.specs.split(","))
        rows = [r for r in rows if r["spec"] in keep]
    prof = load_profile(args.version)
    rows = [r for r in rows if not withheld_arm(r, prof)]
    cells = cells_of(rows)
    strata: dict[tuple, list[tuple]] = defaultdict(list)
    for key, runs in cells.items():
        if len(runs) < args.min_n:
            continue
        # Cells with mixed start points (own rung in one attempt, reference in
        # another) are not replicable as one cell; the campaign kept cells
        # homogeneous, this guards the invariant.
        if len({r["start_point"] for r in runs}) != 1:
            continue
        strata[(key[0], routing(runs[0]), key[2])].append(key)

    rng = random.Random(args.seed)
    plan = []
    for stratum in sorted(strata):
        keys = sorted(strata[stratum])
        rng.shuffle(keys)
        if args.prefer_decisive:
            # A single replication of a 1/3 cell can never disagree with the
            # record; a 0/3 or 3/3 cell can. Put the decisive cells first so
            # n=1 buys evidence, and keep a mixed cell only if nothing else exists.
            dec = [k for k in keys if sum(map(solved, cells[k])) in (0, len(cells[k]))]
            keys = dec + [k for k in keys if k not in dec]
        for key in keys[: args.per_stratum]:
            runs = cells[key]
            rep = runs[0]
            plan.append({
                "stratum": {"harness": stratum[0], "routing": stratum[1], "impl": stratum[2]},
                "cell": {"harness": key[0], "model": key[1], "impl": key[2], "spec": key[3]},
                "original_run_ids": [r["run_id"] for r in runs],
                "recorded_green": sum(map(solved, runs)),
                "recorded_n": len(runs),
                "start_point": rep["start_point"],
                "start_point_fallback": rep.get("start_point_fallback"),
                "specs_ref": rep.get("specs_ref"),
                "params": rep.get("params") or {},
                "proxy": rep.get("proxy"),
                # what the client sent upstream (output ceiling, reasoning): a replication must send
                # the same, and pi sends an output ceiling only when told (status doc F25)
                "sampling": (rep.get("upstream") or {}).get("sampling"),
                "harness_version": rep.get("harness_version"),
                "replicates": rep["run_id"],
            })
    out = Path(args.plan)
    with out.open("w") as f:
        for p in plan:
            f.write(json.dumps(p) + "\n")
    by = defaultdict(int)
    for p in plan:
        by[(p["stratum"]["harness"], p["stratum"]["routing"])] += 1
    print(f"Plan: {len(plan)} cells -> {out}")
    for k, n in sorted(by.items()):
        print(f"  {k[0]:12s} {k[1]:26s} {n} cells")


# ------------------------------------------------------- environment recipes ----
DEFAULT_PROXY_PORT = 8787


def pinned_cli_dir(harness: str, version: str) -> Path | None:
    """`$PACER_CLI_ROOT/<harness>/<version>/bin` when that directory exists: every recorded CLI
    version in its own prefix (README, "Setting up"). Used by `run` to put the version a cell's
    original ran first on PATH, and by preflight to check that same CLI."""
    root = os.environ.get("PACER_CLI_ROOT")
    if not (root and version and harness in ("claude-code", "pi")):
        return None
    d = Path(root) / harness / version / "bin"
    return d if d.is_dir() else None


def harness_recipe(cell: dict, params: dict, proxy: dict | None, routing_class: str,
                   proxy_port: int = DEFAULT_PROXY_PORT,
                   sampling: dict | None = None) -> tuple[dict, list[str], list[str]]:
    """
    (env overlay, extra runner flags, prerequisite problems) for one cell, mirroring
    the campaign's launch wrappers (openrouter-env.sh, array_task.sh, pi-openrouter-arm.sh,
    pi_terra_production.sh). Nothing here is invented: every variable was validated
    against the harness in the campaign and is documented in the harness adapters.
    """
    h, model = cell["harness"], cell["model"]
    ctx = str(params.get("context_window") or "")
    env: dict[str, str] = {}
    flags: list[str] = []
    problems: list[str] = []
    ollama = os.environ.get("OLLAMA_HOST", "127.0.0.1:11434").replace("http://", "")

    want = str(cell.get("harness_version") or "").split(" ")[0]
    cli = {"claude-code": "claude", "pi": "pi"}.get(h, h)
    # The CLI `run` will use: the pinned version under PACER_CLI_ROOT if it is installed there,
    # else whatever is on PATH (see pinned_cli_dir()).
    pinned = pinned_cli_dir(h, want)
    exe = str(pinned / cli) if pinned else shutil.which(cli)
    if exe is None:
        problems.append(f"`{cli}` CLI not on PATH" + (f" and {h} {want} not under PACER_CLI_ROOT"
                                                      if os.environ.get("PACER_CLI_ROOT") else ""))
    elif want:
        have = subprocess.run([exe, "--version"], capture_output=True, text=True).stdout.strip().split(" ")[0]
        if have and have != want:
            # a deviation, not a blocker: say it, and it lands on the row as harness_version
            print(f"note: {h} {exe} is {have}, the original ran {want} (install {want} under "
                  f"PACER_CLI_ROOT/{h}/{want}/bin, or put it first on PATH; claude-code: "
                  f"DISABLE_AUTOUPDATER=1)", file=sys.stderr)

    if routing_class == "anthropic":
        pass  # claude-code uses its own login; nothing to point anywhere

    elif routing_class == "openrouter":
        if not os.environ.get("OPENROUTER_API_KEY"):
            problems.append("OPENROUTER_API_KEY not set (the proxy substitutes it upstream)")
        flags += ["--proxy-port", str(proxy_port)]
        if h == "claude-code":
            env.update({"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{proxy_port}",
                        "ANTHROPIC_AUTH_TOKEN": "proxied", "ANTHROPIC_API_KEY": "",
                        "ANTHROPIC_SMALL_FAST_MODEL": model, "ANTHROPIC_DEFAULT_HAIKU_MODEL": model})
            if ctx.isdigit():
                env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = ctx
        else:
            env.update({"PACER_PI_BASE_URL": f"http://127.0.0.1:{proxy_port}/v1",
                        "PACER_PI_CONTEXT": ctx or "provider-default"})
            # pi sends max_tokens only when PACER_PI_MAX_OUTPUT is set; unset, OpenRouter's
            # default of 16,384 applies (findings 2026-08-07, status doc F25). Use the ceiling
            # the original sent; refuse to guess one.
            max_out = str(params.get("max_output") or (sampling or {}).get("max_completion_tokens")
                          or (sampling or {}).get("max_tokens") or "")
            if max_out.isdigit():
                env["PACER_PI_MAX_OUTPUT"] = max_out
            else:
                problems.append("output ceiling of the original unknown (no params.max_output, no "
                                "sampling in the plan): re-draw the plan with this version of replicate.py")

    elif routing_class == "ollama-local":
        # A row's `model` is an exact ollama tag. The campaign served each cell on a
        # node-local server with OLLAMA_CONTEXT_LENGTH pinned and aliased the tag
        # with `ollama cp`. The equivalent that works on ONE server, local or remote,
        # is a tag that carries its window itself: `ollama create <tag> -f Modelfile`
        # with `PARAMETER num_ctx <window>`. preflight verifies the window from the
        # server (/api/show); a server-side OLLAMA_CONTEXT_LENGTH confirmed through
        # PACER_OLLAMA_CONTEXT_LENGTH is accepted as the alternative.
        problems += ollama_check(ollama, model, ctx)
        if h == "claude-code":
            env.update({"ANTHROPIC_BASE_URL": f"http://{ollama}", "ANTHROPIC_AUTH_TOKEN": "ollama-local",
                        "ANTHROPIC_API_KEY": ""})
            if str(params.get("claude_context_tokens") or "").isdigit():
                env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(params["claude_context_tokens"])
            if params.get("thinking_level"):
                env["PACER_CLAUDE_EFFORT"] = str(params["thinking_level"])
        else:
            env.update({"PACER_PI_BASE_URL": f"http://{ollama}/v1", "PACER_PI_CONTEXT": ctx or "provider-default",
                        "PACER_PI_API_KEY": "ollama-local-unused"})
            if params.get("thinking_level"):
                env["PACER_PI_THINKING"] = str(params["thinking_level"])
                if model.startswith("qwen"):
                    env["PACER_PI_THINKING_FORMAT"] = "qwen"

    elif routing_class == "openai-codex-subscription":
        auth = Path.home() / ".pi" / "agent" / "auth.json"
        if not auth.exists() or "openai-codex" not in auth.read_text():
            problems.append("pi is not logged in to OpenAI (run `pi`, then /login; expects ~/.pi/agent/auth.json)")
        env.update({"PACER_PI_AUTH_MODE": "store", "PACER_PI_PROVIDER_ID": "openai-codex",
                    "PACER_PI_API": "openai-codex-responses", "PACER_PI_CONTEXT": "provider-default",
                    "PACER_PI_MAX_OUTPUT": "provider-default"})
    else:
        problems.append(f"routing class {routing_class!r} is not a replication target")
    return env, flags, problems


def ollama_check(host: str, tag: str, ctx: str) -> list[str]:
    try:
        with urllib.request.urlopen(f"http://{host}/api/tags", timeout=5) as r:
            tags = {m["name"] for m in json.load(r).get("models", [])}
    except Exception as e:  # noqa: BLE001
        return [f"ollama not reachable at {host} ({e.__class__.__name__}); set OLLAMA_HOST=host:port"]
    if tag not in tags:
        return [f"ollama at {host} has no tag {tag!r}; create it with the Modelfile from `preflight --setup`"]
    if not ctx.isdigit():
        return []
    try:
        req = urllib.request.Request(f"http://{host}/api/show", data=json.dumps({"model": tag}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            params = (json.load(r).get("parameters") or "")
        m = [l.split()[-1] for l in params.splitlines() if l.strip().startswith("num_ctx")]
        num_ctx = m[-1] if m else None
    except Exception as e:  # noqa: BLE001
        num_ctx = None
    if num_ctx == ctx:
        return []
    if os.environ.get("PACER_OLLAMA_CONTEXT_LENGTH") == ctx:
        return []  # server started with OLLAMA_CONTEXT_LENGTH=<ctx>, operator confirmed
    return [f"tag {tag!r} serves num_ctx={num_ctx or 'default'}, row declares {ctx}; recreate the tag "
            f"with `PARAMETER num_ctx {ctx}` (see `preflight --setup`)"]


def cmd_preflight(args: argparse.Namespace) -> None:
    plan = [json.loads(l) for l in Path(args.plan).open() if l.strip()]
    seen: dict[tuple, tuple[list[str], int]] = {}
    for p in plan:
        key = (p["cell"]["harness"], p["stratum"]["routing"])
        # the same cell `run` passes, harness_version included, so both check the same CLI
        _, _, problems = harness_recipe({**p["cell"], "harness_version": p.get("harness_version")},
                                        p.get("params") or {}, p.get("proxy"), key[1], args.proxy_port,
                                        p.get("sampling"))
        prev = seen.get(key, ([], 0))
        seen[key] = (sorted(set(prev[0]) | set(problems)), prev[1] + 1)
    print(f"{'harness':12s} {'routing':26s} cells  status")
    for (h, r), (problems, n) in sorted(seen.items()):
        status = "READY" if not problems else "missing: " + "; ".join(problems)
        print(f"{h:12s} {r:26s} {n:5d}  {status}")
    print("\nRun the ready strata with `replicate.py run` (unready cells are skipped and listed).")
    if args.setup:
        print_setup(plan, args.proxy_port)


def ollama_source_tag(tag: str) -> str:
    """qwen3.6:27b-q4_K_M-ctx256k -> qwen3.6:27b-q4_K_M (the campaign aliased with `ollama cp`)."""
    base = tag.split("-ctx")[0]
    return base


def print_setup(plan: list[dict], proxy_port: int) -> None:
    """Concrete setup commands for every stratum in THIS plan, derived from its cells."""
    print("\n== setup checklist for this plan (copy the lines you need) ==")
    strata = {(p["cell"]["harness"], p["stratum"]["routing"]) for p in plan}
    if ("claude-code", "anthropic") in strata:
        print("\n# Claude Code on Anthropic")
        print("claude login            # once; subscription or API account. ANTHROPIC_API_KEY also works.")
    if any(r == "openrouter" for _, r in strata):
        print("\n# OpenRouter (Claude Code and/or pi) through the kit's proxy")
        print("export OPENROUTER_API_KEY=sk-or-...    # the proxy substitutes it upstream; never written to rows")
        print(f"# the runner starts llm_proxy.py on port {proxy_port} per run; nothing else to start")
    ollama_cells = [p for p in plan if p["stratum"]["routing"] == "ollama-local"]
    if ollama_cells:
        print("\n# Local or remote ollama (Claude Code and/or pi). ONE server; each tag carries its own window.")
        print("export OLLAMA_HOST=127.0.0.1:11434          # or the remote host:port; every command below talks to it")
        need: dict[str, str] = {}
        for p in ollama_cells:
            need[p["cell"]["model"]] = str((p.get("params") or {}).get("context_window") or "")
        sources = sorted({ollama_source_tag(t) for t in need})
        for src in sources:
            print(f"ollama pull {src}")
        print("# The rows name tags that carry the serving window. Create each one from its source with the")
        print("# window baked in (this replaces the campaign's per-node OLLAMA_CONTEXT_LENGTH + `ollama cp`):")
        for tag in sorted(need):
            src, win = ollama_source_tag(tag), need[tag]
            if not win.isdigit():
                continue
            if tag != src:
                print(f"printf 'FROM {src}\\nPARAMETER num_ctx {win}\\n' | ollama create {tag} -f -")
            else:
                # same name as its source: extend the model's own Modelfile (the documented
                # way to change a parameter without renaming the model)
                safe = tag.replace(":", "_").replace("/", "_")
                print(f"ollama show --modelfile {tag} > /tmp/{safe}.Modelfile && "
                      f"printf 'PARAMETER num_ctx {win}\\n' >> /tmp/{safe}.Modelfile && "
                      f"ollama create {tag} -f /tmp/{safe}.Modelfile")
        print("# Verify any tag: ollama show <tag> | grep num_ctx   (preflight does this for every cell)")
        print("# Or serve the window the way the campaign did, without new tags: one server per window, started")
        print("# with OLLAMA_CONTEXT_LENGTH=<window>, and the same value in PACER_OLLAMA_CONTEXT_LENGTH so that")
        print("# preflight accepts it, e.g. for the 256k cells:")
        print("#   OLLAMA_CONTEXT_LENGTH=262144 ollama serve &  export PACER_OLLAMA_CONTEXT_LENGTH=262144")
        print("uv run scripts/replicate.py run --routing ollama-local    # all ollama cells; preflight checks each tag's num_ctx")
    if ("pi", "openai-codex-subscription") in strata:
        print("\n# pi on the OpenAI login")
        print("pi                      # then /login, choose OpenAI (Codex) -> ~/.pi/agent/auth.json")
    print("\n# Then: uv run scripts/replicate.py preflight ; uv run scripts/replicate.py run ; uv run scripts/replicate.py compare")


# ------------------------------------------------------------------- run ----
# Declared params that describe the ORIGINAL machine, not the model: carrying
# them into a replication would record a false declaration about your setup.
NON_PORTABLE_PARAMS = {"vm", "sif", "cluster", "replicate", "campaign", "hypothesis"}


def runner_command(p: dict, arch_root: str | None, specs_root: str | None,
                   provider_override: str | None = None) -> list[str]:
    c = p["cell"]
    cmd = ["uv", "run", str(HERE / "runner.py"),
           "--impl", c["impl"], "--harness", c["harness"], "--model", c["model"],
           "--mode", "spec", "--spec", c["spec"],
           "--start-point", p["start_point"], "--replicate-of", p["replicates"],
           "--campaign", "replication"]
    if p.get("specs_ref"):
        cmd += ["--specs-ref", p["specs_ref"]]
    for k, v in (p.get("params") or {}).items():
        if k in NON_PORTABLE_PARAMS:
            continue
        cmd += ["--param", f"{k}={v}"]
    cmd += ["--param", f"replicates={p['replicates']}"]
    proxy = p.get("proxy") or {}
    if proxy.get("upstream"):
        cmd += ["--proxy-upstream", proxy["upstream"]]
        if provider_override and proxy.get("provider_order"):
            # The recorded provider no longer serves the model: run on another
            # provider at the SAME quantisation and say so on the row.
            cmd += ["--proxy-provider-order", provider_override,
                    "--param", f"replication_provider_override={proxy['provider_order']}->{provider_override}"]
        elif proxy.get("provider_order"):
            cmd += ["--proxy-provider-order", proxy["provider_order"]]
        if proxy.get("quantizations"):
            cmd += ["--proxy-quantizations", proxy["quantizations"]]
        if proxy.get("only_model") is not None:
            cmd += ["--proxy-only-model", proxy["only_model"]]
    if arch_root:
        cmd += ["--arch-root", arch_root]
    if specs_root:
        cmd += ["--specs-root", specs_root]
    return cmd


def cmd_run(args: argparse.Namespace) -> None:
    plan = [json.loads(l) for l in Path(args.plan).open() if l.strip()]
    if args.harness:
        plan = [p for p in plan if p["cell"]["harness"] in args.harness]
    if args.routing:
        plan = [p for p in plan if p["stratum"]["routing"] in args.routing]
    if args.impl:
        plan = [p for p in plan if p["cell"]["impl"] in args.impl]
    if args.model:
        plan = [p for p in plan if any(m in p["cell"]["model"] for m in args.model)]
    if args.limit:
        plan = plan[: args.limit]
    # Cells already replicated are not run again: count the rows in the campaign
    # file that replicate each planned run (invalid rows do not count as done).
    done: dict[str, int] = defaultdict(int)
    rep_path = ROOT / "results" / "replication.jsonl"
    if rep_path.exists():
        for l in rep_path.open():
            if l.strip():
                done[json.loads(l).get("replicates")] += 1
    inv_path = ROOT / "results" / "replication-invalid.jsonl"
    invalid: dict[str, int] = defaultdict(int)
    if inv_path.exists():
        for l in inv_path.open():
            if l.strip():
                invalid[json.loads(l).get("replicates")] += 1
    already = [p for p in plan if done[p["replicates"]] >= args.replications]
    if already and not args.redo:
        print(f"{len(already)} cell(s) already have {args.replications} replication(s) in {rep_path.name}; "
              f"skipping them (--redo to run again)")
        plan = [p for p in plan if p not in already]
    print(f"{len(plan)} cells x {args.replications} replication(s)")
    failures = 0
    skipped = []
    for p in plan:
        if invalid[p["replicates"]] and not args.redo:
            print(f"note: {invalid[p['replicates']]} earlier attempt(s) at this cell ended as infrastructure "
                  f"failure ({inv_path.name}); running it again")
        env_overlay, extra_flags, problems = harness_recipe(
            {**p["cell"], "harness_version": p.get("harness_version")}, p.get("params") or {}, p.get("proxy"), p["stratum"]["routing"], args.proxy_port,
            p.get("sampling"))
        if problems and not args.force:
            skipped.append((p["cell"], problems))
            print(f"\nSKIP {p['cell']['harness']}/{p['stratum']['routing']} {p['cell']['model']} "
                  f"{p['cell']['impl']} {p['cell']['spec']}: " + "; ".join(problems))
            continue
        for i in range(args.replications - (0 if args.redo else done[p["replicates"]])):
            cmd = runner_command(p, args.arch_root, args.specs_root, args.provider_override) + extra_flags
            if args.dry_run:
                cmd.append("--dry-run")
            shown = " ".join(f"{k}={v or '<unset>'}" for k, v in env_overlay.items())
            print("\n" + (f"env: {shown}\n" if shown else "") + "$ " + " ".join(cmd))
            if args.print_only:
                continue
            # Launched from inside a Claude Code session, the agent would inherit that session's
            # variables (CLAUDECODE, CLAUDE_EFFORT, CLAUDE_CODE_EXECPATH, a messaging socket ...);
            # the campaign ran from a plain shell (status doc F26).
            base = {k: v for k, v in os.environ.items()
                    if not (k.startswith(("CLAUDE", "PACER_PI_")) or k in ("AI_AGENT", "GIT_EDITOR", "COREPACK_ENABLE_AUTO_PIN"))}
            env = {**base, **{k: v for k, v in env_overlay.items() if v}}
            # Every recorded CLI version can sit in its own prefix under PACER_CLI_ROOT
            # (README, "Setting up"): put the one this cell's original ran first on PATH.
            cli_root, want = os.environ.get("PACER_CLI_ROOT"), str(p.get("harness_version") or "").split(" ")[0]
            bin_dir = pinned_cli_dir(p["cell"]["harness"], want)
            if bin_dir:
                env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            elif cli_root and want:
                print(f"note: {p['cell']['harness']} {want} is not in {cli_root}; running the CLI on PATH "
                      f"(a version deviation, recorded as harness_version)", file=sys.stderr)
            for k, v in env_overlay.items():
                if not v:
                    env.pop(k, None)  # e.g. ANTHROPIC_API_KEY must be ABSENT when proxied
            rc = subprocess.run(cmd, cwd=ROOT, env=env).returncode
            if rc != 0:
                failures += 1
                print(f"runner exited {rc} for {p['cell']}", file=sys.stderr)
                if args.stop_on_error:
                    sys.exit(rc)
    if skipped:
        print(f"\n{len(skipped)} cell(s) skipped for missing prerequisites (see `replicate.py preflight`).", file=sys.stderr)
    if failures:
        print(f"\n{failures} runner invocation(s) failed", file=sys.stderr)


# ------------------------------------------------------------ quarantine ----
def cmd_quarantine(args: argparse.Namespace) -> None:
    """Move replication rows that are not measurements (an API error filed as a
    result, a run against the wrong endpoint) from results/replication.jsonl to
    results/replication-invalid.jsonl, with a `quarantine` field. Append-only on
    the invalid side; the row keeps its run_id and tag."""
    import datetime as _dt
    src = ROOT / "results" / "replication.jsonl"
    dst = ROOT / "results" / "replication-invalid.jsonl"
    rows = [json.loads(l) for l in src.open() if l.strip()]
    ids = set(args.run_id or [])

    def hit(r: dict) -> bool:
        if r["run_id"] in ids:
            return True
        if args.error_contains:
            return args.error_contains in json.dumps(r.get("agent") or {})
        return False

    move = [r for r in rows if hit(r)]
    keep = [r for r in rows if not hit(r)]
    if not move:
        sys.exit("no row matched; nothing moved")
    for r in move:
        e = r.get("agent") or {}
        print(f"  {r['run_id']}  {r['harness']} {r['model']} {r['impl']} {r['spec']}  "
              f"{e.get('termination_reason')}  {str(e.get('error_message') or '')[:80]}")
    if args.dry_run:
        print(f"{len(move)} row(s) would move to {dst.name} (dry run)")
        return
    stamp = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    with dst.open("a") as f:
        for r in move:
            r["quarantine"] = {"reason": args.reason, "date": stamp, "by": "replicate.py quarantine"}
            f.write(json.dumps(r) + "\n")
    src.write_text("".join(json.dumps(r) + "\n" for r in keep))
    print(f"{len(move)} row(s) moved to {dst.name}; {len(keep)} remain in {src.name}")


# --------------------------------------------------------------- compare ----
def _median(xs):
    xs = sorted(x for x in xs if x)
    return xs[len(xs) // 2] if xs else None


def cmd_compare(args: argparse.Namespace) -> None:
    """
    Outcomes are stochastic, so a replication is not expected to reproduce the
    recorded k/n; it is expected to look like ANOTHER DRAW from the same cell.
    Three readings, from strict to lenient, all printed:

      per cell   recorded k/n, replicated r/m, and whether the best-of verdicts
                 (any green vs none) agree. Disagreement in a decisive cell
                 (0/n or n/n) is a finding to inspect; in a mixed cell it is noise.
      aggregate  observed green replications vs the number expected if every
                 cell kept its recorded rate. Expected = sum of smoothed rates
                 (k+1)/(n+2); the 95% band is the Poisson-binomial interval
                 obtained by simulation. Inside the band = consistent.
      effort     per cell, replicated input-side tokens / recorded green median.
                 A kit that measures the same thing lands near 1 in the middle.
    """
    plan = {p["replicates"]: p for p in (json.loads(l) for l in Path(args.plan).open() if l.strip())}
    rep_path = Path(args.replication)
    if not rep_path.exists():
        sys.exit(f"{rep_path} does not exist; nothing to compare")
    reps = [json.loads(l) for l in rep_path.open() if l.strip()]
    reps = [r for r in reps if (r.get("agent") or {}).get("termination_reason") in ADMITTED]
    by_orig: dict[str, list[dict]] = defaultdict(list)
    for r in reps:
        by_orig[r.get("replicates")].append(r)

    frozen = {r["run_id"]: r for r in load_frozen(Path(args.results))} if Path(args.results).exists() else {}
    # The plan froze each cell's k/n when it was drawn. Quarantines and re-runs since then change
    # cells, so the recorded side is recomputed from the current dataset; a cell whose replicated
    # run is no longer admitted leaves the comparison (status doc F27).
    current = cells_of(list(frozen.values())) if frozen else {}
    dropped = []
    prof = load_profile(args.version)

    rows_out = []
    print("| harness | routing | impl | model | spec | recorded k/n | replicated r/m | verdicts | tokens x |")
    print("|---|---|---|---|---|---|---|---|---|")
    for orig, p in sorted(plan.items(), key=lambda kv: (kv[1]["cell"]["harness"], kv[1]["cell"]["model"], kv[1]["cell"]["impl"], kv[1]["cell"]["spec"])):
        rs = by_orig.get(orig, [])
        if not rs:
            continue
        c = p["cell"]
        if args.exclude_impl and c["impl"] in args.exclude_impl:
            continue
        if prof and withheld_arm({"harness": c["harness"], "model": c["model"], "impl": c["impl"]}, prof):
            dropped.append(f"{c['harness']} {c['model']} {c['impl']} {c['spec']} (arm withheld by {Path(args.version).name})")
            continue
        k, n = p["recorded_green"], p["recorded_n"]
        if frozen:
            if orig not in frozen:
                dropped.append(f"{c['harness']} {c['model']} {c['impl']} {c['spec']} (replicates {orig}, no longer admitted)")
                continue
            cur = current.get((c["harness"], c["model"], c["impl"], c["spec"]), [])
            k, n = sum(map(solved, cur)), len(cur)
        rk, rm = sum(map(solved, rs)), len(rs)
        decisive = k in (0, n)
        agree = (k > 0) == (rk > 0)
        rec_tok = _median([sum((frozen[i].get("agent") or {}).get(t) or 0 for t in ("prompt_tokens", "cache_read_tokens", "cache_creation_tokens"))
                           for i in p["original_run_ids"] if i in frozen and solved(frozen[i])])
        rep_tok = _median([sum((r.get("agent") or {}).get(t) or 0 for t in ("prompt_tokens", "cache_read_tokens", "cache_creation_tokens")) for r in rs if solved(r)])
        ratio = (rep_tok / rec_tok) if (rec_tok and rep_tok) else None
        mark = "agree" if agree else ("DISAGREE" if decisive else "differ (mixed cell)")
        print(f"| {c['harness']} | {p['stratum']['routing']} | {c['impl'].replace('pacer-', '')} | {c['model']} | {c['spec']} | {k}/{n} | {rk}/{rm} | {mark} | {f'{ratio:.2f}' if ratio else '-'} |")
        rows_out.append((k, n, rk, rm, decisive, agree, ratio))

    for d in dropped:
        print(f"\nleft out: {d}")
    if not rows_out:
        print("\nNo replicated cells found for this plan.")
        return
    dec = [r for r in rows_out if r[4]]
    print(f"\nDecisive cells (recorded 0/n or n/n): {sum(1 for r in dec if r[5])}/{len(dec)} verdicts agree.")
    # Aggregate: observed greens vs Poisson-binomial expectation under recorded (smoothed) rates.
    ps = [((k + 1) / (n + 2)) for (k, n, rk, rm, *_ ) in rows_out for _ in range(rm)]
    observed = sum(rk for (_, _, rk, *_ ) in rows_out)
    expected = sum(ps)
    rng = random.Random(1)
    sims = sorted(sum(1 for q in ps if rng.random() < q) for _ in range(20000))
    lo, hi = sims[int(0.025 * len(sims))], sims[int(0.975 * len(sims))]
    verdict = "CONSISTENT" if lo <= observed <= hi else "OUTSIDE the 95% band"
    print(f"Green replications: observed {observed} of {len(ps)}; expected {expected:.1f} under recorded rates, 95% band [{lo}, {hi}] -> {verdict}.")
    ratios = [r[6] for r in rows_out if r[6]]
    if ratios:
        print(f"Effort: median replicated/recorded input-side tokens over {len(ratios)} green cells = {_median(ratios):.2f}.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sample", help="draw the stratified replication plan")
    s.add_argument("--results", default=str(RESULTS))
    s.add_argument("--plan", default=str(PLAN))
    s.add_argument("--per-stratum", type=int, default=1, help="cells per (harness, routing, stack) stratum")
    s.add_argument("--min-n", type=int, default=3, help="only cells with at least this many admitted runs")
    s.add_argument("--seed", type=int, default=20260916)
    s.add_argument("--version", default=str(HERE.parent / "release" / "versions" / "v1.1.0.yaml"),
                   help="release profile: arms it withholds are not sampled ('' to sample every arm)")
    s.add_argument("--specs", help="restrict to these spec ids, comma-separated (e.g. the public specs of a release)")
    s.add_argument("--prefer-decisive", action=argparse.BooleanOptionalAction, default=True,
                   help="prefer cells recorded 0/n or n/n (default on)")
    s.set_defaults(fn=cmd_sample)

    r = sub.add_parser("run", help="execute the plan through runner.py --replicate-of")
    r.add_argument("--plan", default=str(PLAN))
    r.add_argument("--harness", action="append", help="restrict to harness (repeatable)")
    r.add_argument("--routing", action="append", help="restrict to routing class (repeatable)")
    r.add_argument("--impl", action="append", help="restrict to implementation (repeatable)")
    r.add_argument("--model", action="append", help="restrict to models containing this substring (repeatable); "
                   "use it to run the ollama cells of one serving window at a time")
    r.add_argument("--limit", type=int)
    r.add_argument("--replications", type=int, default=1, help="runs per cell")
    r.add_argument("--arch-root")
    r.add_argument("--specs-root")
    r.add_argument("--dry-run", action="store_true", help="pass --dry-run to runner.py")
    r.add_argument("--print-only", action="store_true", help="print the commands, run nothing")
    r.add_argument("--stop-on-error", action="store_true")
    r.add_argument("--proxy-port", type=int, default=DEFAULT_PROXY_PORT)
    r.add_argument("--force", action="store_true", help="run cells even if preflight finds problems")
    r.add_argument("--provider-override", metavar="PROVIDER",
                   help="OpenRouter cells only: pin this provider instead of the recorded one (same quantisation "
                        "still enforced). Use when the recorded provider no longer serves the model; the row records "
                        "params.replication_provider_override. Combine with --model to limit it to that model.")
    r.add_argument("--redo", action="store_true", help="run cells again even if results/replication.jsonl already has their replication(s)")
    r.set_defaults(fn=cmd_run)

    f = sub.add_parser("preflight", help="which strata this machine can replicate right now")
    f.add_argument("--plan", default=str(PLAN))
    f.add_argument("--proxy-port", type=int, default=DEFAULT_PROXY_PORT)
    f.add_argument("--setup", action="store_true", help="also print the concrete setup commands for this plan")
    f.set_defaults(fn=cmd_preflight)

    q = sub.add_parser("quarantine", help="move replication rows that are not measurements to replication-invalid.jsonl")
    q.add_argument("--run-id", action="append", help="row(s) to move; repeatable")
    q.add_argument("--error-contains", metavar="TEXT", help="move every row whose agent block contains TEXT (e.g. 'No endpoints found')")
    q.add_argument("--reason", required=True, help="why these rows are not measurements (recorded on each row)")
    q.add_argument("--dry-run", action="store_true")
    q.set_defaults(fn=cmd_quarantine)
    c = sub.add_parser("compare", help="recorded vs replicated outcomes per cell")
    c.add_argument("--plan", default=str(PLAN))
    c.add_argument("--replication", default=str(REPLICATION))
    c.add_argument("--results", default=str(RESULTS))
    c.add_argument("--version", default=str(HERE.parent / "release" / "versions" / "v1.1.0.yaml"),
                   help="release profile: cells of arms it withholds are left out ('' to keep every arm)")
    c.add_argument("--exclude-impl", action="append", metavar="IMPL",
                   help="leave these implementations out (repeatable), e.g. pacer-next for the primary scope")
    c.set_defaults(fn=cmd_compare)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
