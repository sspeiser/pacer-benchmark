# Pacer benchmark: data, grading contract, and run kit

A benchmark and a dataset for research on specification-driven maintenance by coding agents.
One production web application in five behaviorally equivalent implementations (Django, Django
without type annotations, FastAPI, Go, Java/Spring), nine cumulative specifications derived from
the application's development after its first course run, and hidden, frozen end-to-end
acceptance suites. An agent receives one
specification and the codebase at the previous specification's state; it never sees the tests.
The dataset holds every admitted run of the campaign that measured this ladder across model
configurations and two agent harnesses (Claude Code, pi), with provenance down to the commit.

The campaign also ran a sixth implementation, in Next.js. Its grades did not reproduce: it was
graded against the development server, whose on-demand compilation made the outcome depend on
the machine, and recorded-green runs re-graded red. It is therefore not part of the analysis,
and its rows, code and logs are not in this release (DATA-GUIDE 2).

`DATA-GUIDE.md` says what is in the release, how to read a row, and which properties of the
data change a number. `METHODOLOGY.md` says how a row was produced.

## What is here

| Path | What it is |
|---|---|
| `results/results.jsonl` | one row per admitted run of the main campaign: configuration, provenance (suite commit, code commit, immutable run tag), tokens, timing, per-test outcome |
| `results/pi087-ctxladder.jsonl`, `results/pi087-qwen38.jsonl` | two later campaigns under pi 0.87.1, same schema, separate arms (DATA-GUIDE 2) |
| `results/flat/` | the same rows as CSV: `runs.csv` (one row per run, with the token profile and transcript endings as columns), `cells_long.csv` (one row per cell: n, green), `arms.csv` (one row per arm: coverage and a note) |
| `results/e2e-test-universe.json` | the test names per suite commit; a row stores only the tests that did not pass, and its passing set is the universe minus those |
| `results/log-manifest.jsonl` | one line per log file of a released run (`agent.json` transcript, `e2e.log`, `server.log`): `run_id`, size, sha256 of the original, `archive_path` in the log archive. The archive (`pacer-logs-<version>.tar`, in the same record, https://doi.org/10.5281/zenodo.23085494) is redacted (credentials, the operator's paths and network addresses); unpacked, it is one directory per `run_id` plus `log-manifest.redacted.jsonl`, which gives each published file's hash next to the original's |
| `results/regrade-plan.jsonl`, `results/replication-plan.jsonl` | the two validation samples, drawn before the release (below) |
| `results/regrade-sample.jsonl`, `results/replication.jsonl` | their outcomes, run from this export (Validation, below) |
| `companions/` | the specifications (with the frozen suite tags) and the implementations (baseline, every released run's tag, every start point) as git bundles |
| `scripts/runner.py` and its closure (`telemetry.py`, `measure.py`, `llm_proxy.py`, `analysis_policy.py`, `harnesses/`, `specs.yaml`, `impls.yaml`) | one run end to end |
| `scripts/grade_tag.py`, `scripts/regrade_sample.py`, `scripts/replicate.py` | re-grade an archived run without an agent; the two validation checks |
| `tools/pi-0.83.0-pr7394.2/` | patch and build recipe of the one patched pi build a released row names |

Discarded runs (infrastructure failures, runs graded at a superseded suite commit, and others)
are not released; DATA-GUIDE section 5 counts them by reason.

## Using the data

Most uses need no kit, only the flat tables:

```python
import pandas as pd
runs = pd.read_csv("results/flat/runs.csv")
runs = runs[runs["mode"] == "spec"]                    # 4,760 measured runs (45 are references)
cells = (runs.groupby(["campaign", "harness", "model", "impl", "spec"])
             .agg(n=("solved", "size"), green=("solved", "sum")))   # `solved` is green
print(cells.groupby(["campaign", "harness", "model"]).agg(n_min=("n", "min"), green=("green", "sum")))
```

Before comparing arms, read DATA-GUIDE 3: fallback starts (`start_point_fallback`), uneven n,
the context window, cost coverage and the per-harness differences all change a number. Columns
to filter on: `start_point_fallback`, `reasoning_setting_known` (3.5),
`only_failure_material_link` (4.6), `transcript_cut` (3.4).

## Setting up

The companion repositories go next to this directory:

```bash
(cd companions && sha256sum -c SHA256SUMS)
git clone companions/pacer-specifications.bundle ../pacer-specifications
git clone companions/pacer-architectures.bundle ../pacer-architectures   # every run tag comes with it
```

The same two repositories are public on GitHub, with the same refs and commit ids (the copy of this export on GitHub has no `companions/`; clone from there instead):

```bash
git clone https://github.com/sspeiser/pacer-benchmark-specifications.git ../pacer-specifications
git clone https://github.com/sspeiser/pacer-benchmark-implementations.git ../pacer-architectures
git -C ../pacer-architectures fetch --tags origin   # run tags not reachable from main
```

In these clones `origin` is the bundle file. After each run the runner tries to push its refs
there and prints three harmless `failed to push some refs to …bundle` lines; the refs are in the
clone. `git -C ../pacer-architectures remote remove origin` silences them.

A machine that runs cells needs, once:

- **Linux** with `git`, `uv`, `curl` and `bwrap` (bubblewrap) on PATH. The sandbox that hides
  the tests from the agent is bubblewrap; macOS cannot run `spec` mode.
- **Node.js** with `npx`, and the Playwright browser once:
  `npx playwright install --with-deps chromium` inside `../pacer-specifications/playwright/`.
- **The stacks' toolchains**: Python via `uv` (both Django variants, FastAPI), `go`, a JDK for
  `./mvnw` (Spring). `scripts/impls.yaml` has every command the kit runs per stack.
- **About 1.5 GB of scratch space** per run.
- **No other copy** of `pacer-specifications` or `pacer-architectures` readable on the machine:
  the sandbox refuses to start while one is and prints the `PACER_SANDBOX_EXTRA_HIDE=...` line
  that masks it.
- **The harness CLI at the version on the rows** (`harness_version`): Claude Code 2.1.220 for
  almost every claude-code row, pi 0.83.0, 0.80.6 or 0.87.1 (the patched build is in `tools/`).
  A newer CLI is a different configuration (METHODOLOGY.md, 4.1). To keep several versions,
  install each into its own prefix and point `PACER_CLI_ROOT` at their parent:
  `$PACER_CLI_ROOT/claude-code/<version>/bin/claude` and `$PACER_CLI_ROOT/pi/<version>/bin/pi`,
  e.g. `npm install --prefix "$PACER_CLI_ROOT/claude-code/2.1.220" @anthropic-ai/claude-code@2.1.220`
  and `ln -s node_modules/.bin "$PACER_CLI_ROOT/claude-code/2.1.220/bin"`.
  `replicate.py` puts the version each cell's original ran first on PATH, and preflight checks
  that same CLI. Set `DISABLE_AUTOUPDATER=1`, or Claude Code replaces itself.

Smoke test without a model:

```bash
uv run scripts/runner.py --impl pacer-go --harness claude-code --model x --mode spec --spec 001 --dry-run
```

It must end with a `[DRY RUN] Would commit ...` line.

**Per provider** (the routing a row names is in its `proxy` and `params` fields;
`scripts/replicate.py` sets the harness variables per routing itself):

- *Claude Code on Anthropic*: `claude login` once, or `ANTHROPIC_API_KEY`.
- *OpenRouter* (deepseek-v4-flash, both harnesses): `OPENROUTER_API_KEY`. The runner starts
  `scripts/llm_proxy.py` on port 8787 per run, which pins the recorded provider and quantisation
  and records wire-level usage; the key never reaches a row. If OpenRouter no longer offers
  that provider, the run fails closed.
- *ollama* (every local model): a reachable server (`OLLAMA_HOST`) with each tag the rows name
  created with its window baked in, e.g.
  `printf 'FROM qwen3.6:27b-q4_K_M\nPARAMETER num_ctx 262144\n' | ollama create qwen3.6:27b-q4_K_M-ctx256k -f -`.
  `uv run scripts/replicate.py preflight --setup` prints these lines for the plan and checks the
  served window of every cell. Alternatively, serve the window as the campaign did, without new
  tags: start the server with `OLLAMA_CONTEXT_LENGTH=<window>` and export the same value as
  `PACER_OLLAMA_CONTEXT_LENGTH`, which tells preflight the window is set server-side. Then use one
  server per window. The campaign's ollama versions are in DATA-GUIDE 3.6.
- *pi on the OpenAI login* (gpt-5.6-luna/-terra/-sol): run `pi`, then `/login`, OpenAI (Codex).

## Running

One run:

```bash
uv run scripts/runner.py --impl pacer-go --harness claude-code --model claude-sonnet-5 --mode spec --spec 003
```

That is the whole pipeline for one cell: worktree at the start point, database seeded in the
baseline shape and migrated by the implementation's own migration, sandboxed agent with a
results-only verify channel, frozen suite, archive, one row appended to your
`results/results.jsonl` (an infrastructure failure goes to `results/invalid_runs.jsonl`
instead). `--start-point` and `--param` pin what a frozen row pinned. `--campaign NAME` writes
anything new (a new model, stack or specification) to its own results file and ref namespace.
A new stack is an entry in `scripts/impls.yaml` plus a directory that follows the same
contract.

Re-grading one archived run, no agent involved:

```bash
uv run scripts/grade_tag.py --impl pacer-java --spec 004 --tag runs/<run_id>
```

## Validation

The campaign ran from a private orchestration repository whose scripts were fixed while it
ran. What is released is their consolidated end state, not the byte-identical script behind
every row. Whether this kit measures what the campaign measured is tested on two stratified
random samples, drawn on 2026-09-30 over the five released stacks (METHODOLOGY.md, 6):

- **Re-grading** (deterministic): 29 archived runs (19 recorded green), re-graded from
  their `runs/<run_id>` tags against their own suite commit. Expected: the recorded
  pass/fail/skip counts, exactly.
- **Replication** (stochastic): 30 cells, one per stratum of harness × provider routing × stack,
  re-run once from the recorded start point with the recorded parameters. Expected: another
  draw from the same cell: per cell, whether the best-of verdicts agree; in aggregate, the green
  replications against the number expected under the recorded rates, with a 95 %
  Poisson-binomial band.

```bash
uv run scripts/regrade_sample.py run && uv run scripts/regrade_sample.py compare
uv run scripts/replicate.py preflight --setup
uv run scripts/replicate.py run --routing anthropic      # one routing class at a time
uv run scripts/replicate.py compare
```

Both checks ran from this export on 2026-10-01: export v1.1.0 cloned, its companions cloned
from the bundles, and the scripts run as shown above, on Linux compute nodes.

**Results**

- **Re-grading, 29 runs (19 recorded green):** 28 match the recorded pass/fail/skip counts
  exactly. One differs by one test: pi + gpt-5.6-sol on fastapi spec-009 was recorded 119/1/0
  and re-graded 120/0/0, and its one recorded failure is the implementation-independent
  material-link test (DATA-GUIDE 4.6). None differs beyond that. (`results/regrade-sample.jsonl`)
- **Replication, 30 cells:** all 30 cells are decisive (recorded 0/n or n/n), and the replicated
  verdict agrees with the recorded one in **30 of 30**.
  - Green replications: 20, against 17.9 expected under the recorded rates (95 % band [14, 22]):
    consistent.
  - Effort: median replicated/recorded input-side tokens over the 20 green cells is 1.01.
  - Rows: `results/replication.jsonl`, `replicate.py compare` for the table.

**Deviations from the recorded configuration**, on the rows where they apply:

- **Provider.** The OpenRouter cells' originals pinned the provider DeepSeek (fp8), which no
  longer serves `deepseek/deepseek-v4-flash-0731`: the kit's proxy failed closed with 404 "No
  endpoints found". Nine cells therefore ran on DeepInfra (fp8, the same model and quantisation)
  with `replicate.py run --provider-override DeepInfra`, and their rows carry
  `params.replication_provider_override = "DeepSeek->DeepInfra"`. The tenth original was already a
  DeepInfra run. The weights are the same; the serving stack is not.
- **Sandbox.** Every replication ran in the kit's sandbox with its own PID namespace. The
  originals of the claude-code arms on local models ran without one (METHODOLOGY 5.2): five of
  the 30 cells here. For those cells, agreement covers the sandbox change as well.
- **Missing code for two rows.** Two replication rows carry `archive_error` and have no commit or
  run tag: claude-code + qwen3.6:27b-q4 ctx256k on django-untyped spec-004 (89/89) and
  claude-code + Opus 4.8 on go spec-007 (105/105). Their run's git metadata was removed by an
  operator error during the run. Both are graded, and both agree with their originals.
- **Runs not counted.** Three replication attempts ended as infrastructure failures and were
  repeated once from the same start point; the repeats are the rows above.
  - One pi Codex cell: the OAuth login had expired.
  - Two claude-code OpenRouter cells: the retired provider.

**Unchanged:**
- Every row ran the harness version its original recorded (claude-code 2.1.218, 2.1.220 and
  2.1.221; pi 0.80.6 and 0.83.0), at the recorded start point, budget and parameters.
- Local models were served by the ollama versions the originals used (DATA-GUIDE 3.6).

## Provenance and AI use

This export is cut from a recorded commit of the private campaign repository
(`RELEASE-PROVENANCE.txt`); every row carries the `experiments_commit` that produced it. The
implementations' history in `companions/` was rewritten to leave out the Next.js
implementation, so commit ids in the rows refer to the rewritten history; run tags and
milestone names are unchanged. The pipeline and table code were written with LLM assistance
under the maintainer's direction. The FastAPI, Go and Java ports were produced by translating
the production Django codebase with a coding agent and iterating until they passed the identical
baseline suite; that origin is a declared design fact and a threat to validity.

## License and citation

Everything in this release (code, specifications and suites, data, logs) is under the MIT
license (`LICENSE`). Cite it as given in `CITATION.cff`. This release and its log archive: https://doi.org/10.5281/zenodo.23085494.
