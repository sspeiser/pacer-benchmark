# Methodology

How a run of this benchmark is produced and graded. Section 2 follows the stages of
`scripts/runner.py` in order; the field names in section 3 are the ones on every row of
`results/results.jsonl`.

---

## 1. What a run is

One run is one (implementation × harness × model × mode × specification) tuple. The agent is
given one specification and the codebase at the previous specification's state, and must
implement it. It never sees the acceptance tests. Afterwards the pipeline grades the result
against that specification's frozen suite and records what it cost.

**Modes.** `spec`: the agent gets the specification text, sandboxed away from the tests. This
is the primary condition. `tdd`: the agent gets the test files themselves as the prompt, an
upper-bound condition with nothing hidden and therefore no sandbox. `spec-fullaccess`: the
specification, but unsandboxed, so the agent can run and read the suite. This is how the
**reference** builds are produced.

---

## 2. Protocol (per run)

1. **Resolve the start point.** Each arm climbs its own ladder. Spec-001 starts from
   `baseline`; every later specification resumes from that arm's previous specification tag
   (`{branch}/spec-{prev}`), not from the branch's mutable tip, which would conflate
   "continue to the next specification" with "redo this one". A previous rung is classified
   **green** (`fail == 0 and skipped == 0 and pass > 0`), **failed**, or **missing**. Green
   resumes. Failed falls back to the same specification's rung on the reference arm, recorded
   as `start_point_fallback`. Missing refuses: an arm that never built that rung does not
   borrow someone else's.
2. **Create an isolated worktree** from the start point, outside the main checkout.
   `pacer-specifications` is pinned to an exact commit in its own worktree, and that commit is
   recorded as `specs_commit`.
3. **Build the database as a deployment would have it.** The schema is created and the
   fixtures are seeded in the baseline shape, then carried forward by the implementation's own
   migration.
4. **Seed first, then migrate.** The fixture loader refuses a database that is already past
   baseline rather than adapting to it. Fixtures that agree with the code under test could
   manufacture a passing migration test for a migration that never ran.
5. **Isolate the implementation directory** into a single-purpose directory with its own fresh
   git history and, in `spec` mode, run the agent inside a **filesystem sandbox** (bubblewrap)
   that hides the acceptance suite, the orchestration tree and other runs' transcripts. The
   runner fails closed: no sandbox, no run. Isolation by working directory alone is not
   enough, because agents read by absolute path. Before every spec run a self-check inside
   the exact sandbox confirms that no copy of the suite is reachable.
6. **Invoke the harness.** The agent's only feedback channel is `./verify.sh`, a
   **results-only** broker. It restores the seeded database, applies the migration, starts the
   app, runs the real suite and reports which tests pass and fail by name. The assertions
   never cross the boundary; handing them over would collapse `spec` mode into `tdd`.
7. **Bound the run by model time.** Under claude-code, `timeout_min` counts wall clock minus
   the time the agent spent blocked on the broker, and a separate hard wall backstop (twice the
   budget) catches verify-dominated runs and is recorded distinctly. Under pi, `timeout_min`
   is plain wall clock, verify time included: no released pi run exceeds 120 minutes, while 45
   claude-code rows run longer (up to 202). `max_turns` is a runaway backstop, not a work budget. The
   run also stops early as `no_progress` when the suite returns the identical failing set
   several times: a fixed point below full pass.
8. **Copy the result back and discard the isolated directory**, killing the whole process
   group. Agents leave servers running, and those collide with the next stage's ports.
9. **Check compilation.** If it fails, the e2e phase is skipped and that is recorded, rather
   than a misleading connection-refused failure.
10. **Apply the migration** if the specification requires one and compilation succeeded.
11. **Run the frozen suite** at `specs_ref` against the started server. If the server never
    becomes usable, the run records `server_did_not_start` with no score. The runner cannot
    tell "the agent's migration crashes the app" from "the environment is broken", so it
    records no number and leaves the triage to analysis.
12. **Collect codebase metrics** from the worktree's final state: SLOC, tokens, gzip size, and
    cyclomatic complexity via `lizard`, one tool for all languages so that the number is
    comparable across stacks.
13. **Archive.** Commit to the run's branch; tag `runs/{run_id}` (immutable); move the
    `{branch}/spec-{NNN}` milestone only if it is not already on a green rung.
14. **Record one JSON line** in `results/results.jsonl`. No verdict is computed; green is
    computed at read time from `e2e` (DATA-GUIDE.md, section 1).

---

## 3. Data schema

One JSON object per run in `results/results.jsonl`.

**Identity and provenance:** `run_id`, `impl`, `harness`, `model`, `mode`, `spec`, `spec_dir`,
`params` (free-form `--param key=value`, declared, not enforced), `branch`, `tag`, `run_tag`,
`commit`, `specs_ref`, `specs_commit`, `experiments_commit`, `host`, `harness_version`,
`campaign` (absent on the frozen dataset; `replication` on the validation runs).

**Start point:** `start_point`, `start_point_fallback`, `start_point_reason`.

**Prompt note:** `prompt_addendum` is the per-implementation note this run's prompt carried
(`impl`, the note `text`, its `sha256`), or `null`. See 3.2. It makes one stack's prompt differ
from the others' on the same specification, so two rows are prompt-comparable only if this
field matches. `null` means the run had no note.

**Budget as applied:** `max_turns`, `timeout_min`. They come from `specs.yaml` unless
overridden per run, and a comparison across runs is sound only if they match, so they are
recorded on the row.

**Routing:** `upstream` and `proxy` are the logging proxy's account of what the wire carried
(api_calls, providers, resolved models, tokens, cost, sampling) and the pinning in force
(`upstream`, `provider_order`, `quantizations`, `only_model`). Both are `null` for a run that
talked to its vendor directly. They matter wherever a model name is not one model, which is
every OpenRouter arm, including the Claude Code arms that drove OpenRouter-hosted models
through the same proxy from 2026-08-01. `only_model` records that the proxy refused every
model but the one on the row: a CLI reaches for a second model for side jobs and subagents,
and without that guard those calls would be counted under this model or fail unobserved.

Where both exist, `upstream.cost_usd` is the measurement and `agent.cost_usd` is the
harness's belief about it. They diverge by more than an order of magnitude when the harness
and the model come from different vendors: Claude Code prices any model at Anthropic rates
(measured once: a factor of 43 over the wire figure). The flat tables therefore carry
`agent_cost_usd_not_comparable`; USD is only meaningful within one vendor.

**Agent behaviour (`agent`):** `turns`, `duration_s`, `start_time`/`end_time`, token counts
(`prompt_tokens`, `completion_tokens`, `cache_read_tokens`, `cache_creation_tokens`,
`total_tokens`, `reasoning_tokens`), `cost_usd`, `model_resolved`, `session_id`, `completed`,
`termination_reason`, `raw_log_path`, `resume_attempts` (how many `--resume` continuations the
harness needed after the first call; 0 means it finished in one).

*Reading the token counts.* With prompt caching the bulk of the volume lands in
`cache_read_tokens`, and `prompt_tokens` can be a two-digit number on a run that consumed over
a million tokens. `total_tokens` is the sum of all four and is the figure to compare.
`reasoning_tokens` is a subset of `completion_tokens`, not a fifth addend. It exists because
every arm ran at the model's own default thinking setting (campaign rule of 2026-08-05),
so the tokens the model actually spent thinking are the record of what that default amounted
to. It is absent, not zero, wherever the harness cannot report it. That includes every
claude-code row: the Anthropic API folds thinking into `output_tokens`. For those arms the
evidence that thinking happened is the `thinking` content blocks in the transcript.

**Outcome:** `compiled`, `compile_error`, `migration_required`, `migration_applied`,
`migration_error`, `empty_diff`, `diff` (files/insertions/deletions of the working tree against
the start point, taken before new files are staged: **files the agent created are not
counted**, so `diff` understates a change that adds files, and `empty_diff` can be true for a
run that only added files; the committed change is `git diff <start_point> <run_tag>`), `e2e`
(`pass`/`fail`/`skipped`/`pass_rate`/`failed_tests`/per-test detail/`server_did_not_start`),
`verify_calls`, `verify_seconds`, `codebase`, `archive_error` (non-null if the run completed
but its git archival did not; the row is still real, its tags may not exist).

**Infrastructure evidence (rows written from 2026-09-30):**
- `oom_victims`: present when the kernel OOM killer fired during the run *and* the kernel log
  could be read. It lists every process killed in the run's time window (`pid`, `name`, memory
  cgroup `memcg`, `uid`, `own_uid`). Routing is unchanged: any OOM kill during a run sends the
  row to `invalid_runs.jsonl`. The list says what was hit, for example the agent's own runaway
  script, or another user's process on a shared node.
- `model_server_hangs`: present when the cell provides the model server's log
  (`PACER_MODEL_SERVER_LOG`; `scripts/hpc/array_task.sh` does so for node-local ollama). It
  counts the requests the server answered with a 5xx after at least 29 min 50 s during the run.
  A count above 0 routes the row to `invalid_runs.jsonl` whatever the harness's termination
  says, because the harness cannot tell a dead server from a slow model.
- Both are absent, not zero, where they cannot be observed (invariant 10): every row before
  2026-09-30, and every hosted-provider run.

**Milestones:** from 2026-09-30 a spec's milestone tag moves only after the run is graded and
routed, and only for a run that went to the dataset. Before that the tag moved at archival,
before grading, so an infrastructure failure could become a later spec's start point. Those
tags were set back by hand before the release.

**Log paths.** `agent.raw_log_path`, `e2e.raw_log_path` and `e2e.server_log_path` name the
file as it was written on the machine that produced the run. On the frozen dataset these are
absolute paths that exist only there. Retrieval is by `run_id` through
`results/log-manifest.jsonl`, whose `archive_path` is the file's location inside the released
log archive. Rows written by the released kit record these paths relative to the kit's root.

### 3.1 `e2e.tests` stores only what did not pass

A row's `e2e.tests` carries the tests that failed or were skipped and is marked
`e2e.tests_form: "non-passing-only"`. The passing set is reconstructed on read:

    passed = universe(spec, specs_commit) - failed - skipped

`results/e2e-test-universe.json` holds the test names per frozen suite commit. This is exact,
not an approximation: the suite is frozen per specification, so the set of test names is
identical across every run of a given (spec, specs_commit). That was verified over all 37
such groups before the shape was changed (identical name sets, not merely identical counts),
and every row was reconstructed and compared against what was about to be discarded before
it was rewritten. What is lost is `duration_ms` for passing tests; failures keep theirs. The
change was made on 2026-08-12 because the file had outgrown what a git host accepts; no row
was removed, added or re-judged.

### 3.2 Per-implementation prompt notes

`scripts/specs.yaml` may declare an `impl_notes:` block per specification, mapping an
implementation to a note appended to that stack's prompt under a header that marks it as not
part of the specification. It exists for one situation: `baseline` carries a latent defect
that only one stack has, and a later specification makes it observable.

The one case is `pacer-go` at spec-006. `baseline`'s template helper `isNil`
(`func(v interface{}) bool { return v == nil }`) is wrong for pointers, because a typed nil
boxed in an `interface{}` does not compare equal to `nil`. Nothing before spec-006 inspects a
three-valued field, so it never fired. From spec-006 it pre-selects *Fail* on the
record-results form, an earlier test file submits that form, and the database is wrong by the
time a later file reads it. The full-access reference build, which sees the acceptance tests,
failed the identical three cells that Haiku did, which rules out the capability reading.

Three rules govern a note:

1. It names the inherited defect, never the graded requirement. "`isNil` is wrong for
   pointers" is a remark about the starting material; "an ungraded test must not count as
   failed" is the requirement under measurement, and stating it would measure something else.
2. It is declared, not patched. Repairing the previous rung would make the start point a
   silent mixture of the arm's own work and ours, and would have to be redone by hand for
   every future arm. Declaring it versions the asymmetry and applies it to any later model.
3. It is recorded on every row it touched, with its hash, so that analysis can see the
   inequality between stacks rather than infer it.

Correcting `baseline` retroactively was rejected: real codebases carry latent defects, and
rewriting the starting point would invalidate the comparability of every Go run already
measured against it.

### 3.3 Termination reasons

Results: `success`, `no_progress` (a fixed point below full pass, a real outcome), `max_turns`,
`timeout`, `incomplete`, `truncated` (the final message was cut at the context or output
limit and the code was graded; the label exists from 2026-08-07, earlier runs that ended so
carry `success` or `no_progress`). These, and only these, count toward a cell's n
(`scripts/analysis_policy.py`). Not results, quarantined as infrastructure: `no_output`, `oom_killed`,
`killed_externally`, `harness_refused`, `provider_error`.

`incomplete` covers two different situations. The harness runs up to six cycles (the initial
call and five `--resume` continuations), grading with its own `./verify.sh` after each; green
ends the run as `success`. `incomplete` is what remains when the loop ends without green,
either because all six cycles ran with budget left (the arm needed more attempts) or because
too little model time was left to start another cycle (the arm needed more time). Only
`resume_attempts` against `duration_s − verify_seconds` separates them. Neither is a
`timeout`: a `timeout` was cut off mid-cycle, whereas an `incomplete` completed its last cycle
and was graded.

`harness_refused` means the CLI answered without ever running the model: not authenticated,
no credit, an unusable model name. It is separated because it does not look like an error
from the outside; the claude CLI exits 0 and emits a well-formed result event carrying
`is_error`, which without this check would file the run as `incomplete` with zero turns and
zero cost.

`provider_error` means the agent's last session ended on an API error the harness had given
up on (retries exhausted): the model server or provider stopped answering mid-run, and the
code was graded where the outage left it. Under claude-code the CLI reports it as a
synthetic "API Error" message; under pi as a final assistant message with
`stopReason: error`, after which pi exits 0 and would otherwise be filed `success`. Errors the
model causes itself (an output past the token cap, a malformed content block) are not
included. Runs through the wire-level proxy are also quarantined when half or more of their
upstream calls were refused (rate limit, server error, timeout) or no token was served. The
case was added after a transcript scan found such runs in the dataset filed as results
(DATA-GUIDE.md, 5).

Two rules about fields. Anything a harness cannot report is absent, not zero: an absent cost
is unknown, a zero cost is a claim. And `verify_seconds` is subtracted from `duration_s`
before wall clock is read as model effort.

---

## 4. Provenance: tags and SHAs

- A run's identity is its `run_id`, joined to an immutable `runs/{run_id}` tag in the
  implementations repository. Branch names are human-readable
  (`{impl}/{harness}/{model}/{mode}`) and do not carry the parameter space; extra parameters
  are recorded with `--param`.
- A specification is graded only at its own frozen `specs_ref`. The suite tags were not frozen
  from the start: specifications and suites were re-cut during the campaign, on nine days from
  2026-07-22 to 2026-08-03, mostly after graded runs showed a test or a specification text that did not
  say what was meant (`pacer-specifications/TAG-HISTORY.md` lists every re-cut).
  Every run graded at a superseded commit was re-run, not re-graded, because the suite steers
  the agent through the verify channel (section 5). Every released row is graded at the final
  commit of its specification's tag.
- Comparability is defined by the resolved SHA, not the tag name. Join on `specs_commit` and
  `commit`.

### 4.1 Harness versions

Every row records the agent CLI that produced it (`harness_version`). Versions were not
upgraded deliberately during the campaign, but they were not uniform either: of the released
claude-code rows, 93 % ran on 2.1.220 and the rest on 2.1.218, 2.1.221, 2.1.226 and 2.1.227,
which the CLI's auto-update installed (six rows record none); pi ran as 0.83.0 on the cluster
arms and 0.80.6 on the arms driven from a workstation (gpt-5.6-luna, gpt-5.6-terra, the sonnet
probe, part of deepseek-v4-flash), and as 0.87.1 in the two later pi campaigns. A result is a statement about the versions on its rows, not about a
harness in general: by the time a paper appears, all of them are superseded.

Properties of these versions that shape numbers are recorded where they apply rather than
patched away: pi 0.80.6/0.83.0 do not compact the context inside a single long turn (fixed
upstream later), and their JSON output mode, which this benchmark drives, re-serialised
every streamed message (DATA-GUIDE.md, 3.2); claude-code compacts reactively rather than
at a cap, so a turn can overrun the configured window before it compacts. One deviation was made on purpose and is recorded
on its row: a run re-done after the JSON-output defect killed it used pi 0.83.0 with only
the delta-event part of the upstream output fix applied (`harness_version`
`0.83.0-pr7394.2`).

What changed between the versions in the dataset, from the upstream changelogs (checked
2026-09-29):
- **claude-code 2.1.218–2.1.227.** Every non-Anthropic arm ran on 2.1.222 or earlier; only
  claude-fable-5 ran 2.1.226/2.1.227. From 2.1.223, auto-compaction keeps an unrecognised model
  ID inside its assumed window; that reached no non-Anthropic row. Subagents (Task/Explore),
  which the local-model arms used often, addressed the same model: in the transcripts every
  subagent message names the run's model, none an Anthropic one.
- **pi 0.80.6 → 0.83.0.** For the OpenAI Codex arms that ran on 0.80.6 (gpt-5.6-luna,
  gpt-5.6-terra), 0.81.0 set GPT-5.6's default context window to 272 k and retries an early
  end of the Responses stream instead of ending the run. Also from 0.81.0, compaction and
  summary calls count in the session's token totals. From 0.83.0, a provider stop reason pi
  does not know is an error rather than a normal stop, and OpenAI-compatible tool calls no
  longer lose their arguments on a malformed stream delta. Rows on 0.80.6 and 0.83.0 are
  therefore not the same configuration, which is why the version is on every row and a
  replication runs the recorded one.
- **Replicating on a newer claude-code is a material change**, not a footnote. Between
  2.1.220 and 2.1.284 the tool set for non-Anthropic models, auto-compaction on
  unrecognised model IDs, retry and stream handling behind proxies (auto-continue of cut-off
  responses, gateway prompt caching), resume semantics and the result event's token totals
  all changed. A replication therefore installs the recorded version (`harness_version` on
  the row; README).

---

## 5. Threats to validity, and what is done about each

Each of these was, in the first-generation benchmark, a wrong result that was believed for a
while. They are listed as live threats because the mechanisms that produce them still exist.

| Threat | Control |
|---|---|
| **The suite encodes the reference implementation's markup**, failing correct implementations for cosmetic reasons | The specifications repository's decoupling rule: controls are located by specification-mandated accessible name across link-or-button, never by element type, URL or CSS. If a test must name a control, the specification states it. The full-access reference build is the detector: if a frontier model with the suite in sight cannot pass, the defect is in the test |
| **The agent reads the hidden tests** | Filesystem sandbox, fail-closed, self-checked before each run; feedback only through the results-only broker |
| **Verify time charged to the agent's budget**, so a slow-suite stack looks like a model that cannot converge | Budget bounds model time (`wall − verify_seconds`); a verify-dominated timeout is recorded as such |
| **A broken rung becomes the base of the next specification** | Greenness gate (`pass > 0` included: a `0/0/0` is a server that never started, not a pass), reference fallback recorded, missing rung refuses |
| **A flaky run displaces a good rung** | Milestone tags move only onto a better rung; every run keeps its immutable `runs/` tag |
| **Changing the suite silently re-grades history** | Frozen `specs_ref` per specification; a re-cut forces re-running |
| **Uneven instructions across implementations** | Baselines carry equivalent agent-facing documentation, checked before the campaign; the one declared exception is recorded on every row (3.2) |
| **Cross-language metrics that are not comparable** | One complexity tool (`lizard`) across all languages |
| **Infrastructure failures recorded as capability results** | `server_did_not_start` records no score; infrastructure terminations, including a provider or model server that stopped answering mid-run (`provider_error`, 3.3), are quarantined. The classification itself can fail, see 5.1 |
| **Recorded outcomes that do not reproduce**, from a grader, stack or pipeline change that the record cannot show | Sampled re-grading and replication with the released kit (section 6); a stack whose grades do not reproduce leaves the primary analyses |
| **Silent context truncation on the local-model arms, read as "the model gave up"** | The harness cannot detect this. It was measured out of band from the model server's `truncated` counters in the cell logs (DATA-GUIDE.md, 3.4) |

### 5.1 When the termination label itself is wrong (2026-07-23, found 2026-07-27)

The controls above assume the label is trustworthy. One run showed it can be wrong in the
dangerous direction, infrastructure wearing a result's name. Run `20260723-062451-4ef654`
(pacer-java, spec-001, Haiku) was recorded `no_progress`, 39 turns, 68/1/0, an ordinary
near-miss. The machine had lost external connectivity mid-run; all three CLI invocations of
that attempt ended with `api_error` after ten exhausted retries each. The first call had done
37 genuine turns before the outage; the two `--resume` calls never reached the API. The
number measured the network, not the model.

The harness guard missed it because on a pure connection failure the CLI still emits a
synthetic assistant-role message carrying the error text, so the "error without any assistant
turn" condition did not fire, and the run fell through to the ordinary path, where "the suite
returned the identical failing set repeatedly" is indistinguishable from "the agent never got
an answer". No automated check downstream caught it either. A person reading the raw CLI log
did.

The row is quarantined by `run_id` with the evidence in its `quarantine` field. The harness
was deliberately not patched mid-campaign, because changing a harness changes what the
numbers mean. The released kit closes the gap (2026-09-23): a result event with `is_error`
and no model usage at all is filed `harness_refused` and goes to the invalid file, whatever
the count of synthetic assistant messages. Frozen rows are unaffected; the one case found in
the campaign is the quarantined run above. Two consequences carry: an `api_error` in the raw log is authoritative over any
label derived from message counts, and a `no_progress` with an unusually low cost per turn
deserves a look at the log before it is believed.

### 5.2 The sandbox isolated the filesystem but not the process table (fixed 2026-08-03, not on every branch)

The sandbox gave the agent a mount namespace, which is what hiding the tests requires, while
`/proc` still ran in the host's PID namespace. The agent could therefore see and signal every
process on the machine, including the runner grading it, and it did: 72 of 324 transcripts in
one campaign use `pkill -f <pattern>` to restart the agent's own dev server, `pkill -f` matches
full command lines, and the runner's command line contained `--impl pacer-next`, so
`pkill -f next` terminated the orchestrator. That is the "killed by unidentified external
signal" the runner had recorded since the first generation.

The fix is `--unshare-pid`. Measured before and after with the same bwrap arguments, the
sandbox saw 238 processes and killed a target outside it; with the flag it sees 5 and the
target survives. No dataset row was affected directly: a killed runner writes no row at all.

The fix did not reach every run. It landed on the main branch; the cluster branches that ran
the claude-code arms on local models had split off earlier and never received it, so those
arms (about 2,000 rows: qwen3.6:27b in its window and quantisation variants, qwen3.5:9b,
qwen3.6:35b-a3b, laguna-xs-2.1) ran without a PID namespace throughout. The pi arms on the
cluster and the qwen3.8 arms had it. Consequences, audited on the archived transcripts: 139
of those runs call `pkill`, almost always against the agent's own app server, and a broad
pattern can match the runner and the model server; a killed runner writes no row, and the
cluster script's automatic retry against a killed model server produced the 14 rows
quarantined as `server_unreachable` (DATA-GUIDE.md, 5). No transcript reads another
process's files through `/proc` (`root`, `cwd`, `environ`, `fd`: zero calls), and the five
runs that searched for the acceptance suite found nothing, so the hiding of the tests held. What
changed for the agent is that a background server it starts no longer outlives its `claude`
invocation, because the namespace dies with bwrap, so a server started before a `--resume` is
gone after it. The flag landed between spec-006 and spec-007 of the deepseek arm; runs of
specs 001–006 of that arm ran without it and 007 onward with it.

### 5.3 The sandbox hid the run's own clones, not every clone (found 2026-09-26)

The sandbox masks the paths the runner knows: the run's specifications worktree, the
specifications and implementations repositories it was given, and the orchestration tree it
runs from. Other copies on the same machine stayed readable: a second clone of the
orchestration repository and its per-batch logs on the cluster's shared file system, and the
log archive on the workstations, both holding other runs' per-test results and Playwright
output. A scan of every archived transcript (6,140) found 67 runs that looked for such paths;
most saw only masked, empty directories. **Four spec-mode runs read acceptance-suite
information** (test titles with outcomes for their own specification, or other runs' e2e
logs) and were discarded as `test_information_leak` (three of them on the released stacks);
the cluster's audit of the remaining transcripts found two more, in an arm this release
withholds. All four cells were re-run from their recorded start points under the hardened sandbox, and the ladder that had
built two further specifications on one of them was re-climbed from a clean sibling (six runs):
**no cell changed its verdict**. The re-runs record `params.reruns` (the replaced run) and ran
on another provider for the same model (`params.rerun_provider_override`). The mode
`spec-fullaccess` reads the suite by design and is not affected.

The sandbox now finds the places to mask itself: before each run it searches the home
directory, the parents of its own repositories and any configured roots for every file or clone
that holds suite information (suite files by name, results and ledger rows, log manifests, e2e
logs, log archives, every clone of the three repositories by its git remote), masks each, and
re-probes the same roots from inside the sandbox, aborting the run if anything is still
readable. The release audit (run in the campaign repository, not released) scans every archived session (1,903 of 1,916 earlier
claude-code sessions; the rest were lost with two workstations) for tool output that carries
suite information (check 25), and follows every run's git history to the run it actually built
on, which must be an admitted green run of the previous specification (check 26): a green
sibling in the previous cell does not cover a run built on a quarantined one.

### 5.4 The local model server truncates at the window, and says so only in its log

When a conversation outgrows the window, ollama drops the oldest messages without an error,
and the specification, being the first user message, goes first; when the window fills during
an answer, the answer is cut and the run ends. The first is on no row; the second is
`termination_reason: truncated` on rows written after 2026-08-07 and, for every run with a
transcript, `transcript_cut` in `results/flat/runs.csv`. The first leaves a trace in the
transcript, calls whose reported prompt sticks at the window (`calls_at_window` in
`runs.csv`). On the local 256k arms of the main campaign it appears under pi in 1 of 893 runs
and under claude-code in 75 of 1,220, 64 of them on qwen3.5:9b (a quarter of that model's
runs, none green); the output cut appears in one pi run. The context-ladder arms measure a harness at a window, truncation included,
not a model with less memory (`DATA-GUIDE.md` 3.4).

---

## 6. Validation: re-grading and replication on a sample

The campaign ran from a private orchestration repository whose scripts were fixed while it
ran; what is released is their consolidated end state, not the byte-identical script behind
every row. Whether that kit measures what the campaign measured is therefore tested, not
assumed, by two checks on stratified random samples. They are part of the method: their
outcome decides what may carry a primary claim.

**Re-grading (deterministic).** A sample of frozen runs, stratified by harness × stack and
half of them recorded green, is re-graded with no agent: each run's immutable `runs/<run_id>`
tag is checked out, the database is seeded in the baseline shape and migrated by the
implementation's own migration, and the run's own frozen suite commit is executed
(`scripts/regrade_sample.py`, built on `scripts/grade_tag.py`). The expectation is the
recorded pass/fail/skip counts, exactly; any difference is a finding.

**Replication (stochastic).** One cell per stratum of harness × provider routing × stack is
re-run with the released kit from the cell's recorded start point, with its recorded declared
parameters and provider routing, one replication per cell (`scripts/replicate.py`). The
sampler prefers cells recorded 0/n or n/n, where a single run can contradict the record.
Replications are written under the campaign `replication` (`results/replication.jsonl`) and
never touch the frozen dataset. A replication attempt that measured nothing (a provider that
no longer serves the model, a rate limit, a server that never answered) goes to
`results/replication-invalid.jsonl` with its reason and the cell is run again; a deviation that
cannot be avoided, such as pinning another provider at the recorded quantisation when the
recorded one no longer serves the model, is recorded on the row
(`params.replication_provider_override`). A run is not expected to reproduce the recorded k/n,
only to look like another draw from the same cell. Three readings: per cell, whether the
best-of verdicts agree (a disagreement in a decisive cell is inspected); in aggregate, the
number of green replications against the number expected under the recorded rates, with a 95%
band from the Poisson-binomial distribution over smoothed rates (k+1)/(n+2); and effort, the
median ratio of replicated to recorded input-side tokens over green cells.

**What follows from the outcome.** A deviation is inspected until it is attributed to the
model (a real draw), to the kit, or to the grader. Targeted re-grades of the ORIGINAL tags
separate the last two: if a recorded-green original no longer grades green, the grade itself
does not reproduce. A stack or arm whose grades do not reproduce is reported outside the
primary analyses. This happened once, on samples drawn before the release: a sixth
implementation, Next.js, was graded against `next dev`, which compiles each route on its first
request, so its grades depended on the machine (recorded-green runs re-graded red, with a
different failing set each time). It is not part of this release (DATA-GUIDE.md, 2). The
release's own samples are drawn over the five released stacks; their results, and every
deviation from the recorded configuration, are in the README: both ran from the export on
2026-10-01; re-grading 28 of 29 exact and 1 within the material-link test, replication 30 of 30
decisive cells in agreement.

---

## 7. The first-generation record

This benchmark is a clean restart. Its predecessor is frozen, with an incident log of
sixty-seven entries (every artifact found, how it was found, and what it had cost before it
was), retained by the author and not part of this release. That log is the source of every
control in section 5. Results measured
in the archived generation are not poolable with results measured here: different acceptance
suite, different pipeline.
