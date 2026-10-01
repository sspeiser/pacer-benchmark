# Reading the data

What a row means, what is in the release and what is not, and which properties of the
collected data change how a number must be read. Every number here was computed from the
release's own files (`results/*.jsonl`, `results/flat/*.csv`) on 2026-09-30 and can be
recomputed from them; the field or table to check is named each time. Nothing here prescribes
an analysis.

---

## 1. Rows, green, cells, arms

One row of `results/results.jsonl` is one admitted run: one agent, one model configuration,
one implementation, one specification, graded once against that specification's frozen suite.
`METHODOLOGY.md` describes how the row was produced and lists the fields.

**Green** (a solved run) is computed from `e2e`, never read off a stored verdict:

    e2e.fail == 0 and e2e.skipped == 0 and e2e.pass > 0

A skipped test is an unverified test (Playwright skips what depends on an earlier failure), and
`0/0/0` is a server that did not start, not a pass. `results/flat/runs.csv` has the computed
`solved` column.

A **cell** is (campaign, harness, model, implementation, specification); its runs are its
attempts, three by design. `results/flat/cells_long.csv` has one row per cell with `n` and
`green`. An **arm** is (campaign, harness, model configuration); `results/flat/arms.csv` has one
row per arm with its coverage and a note. The model string carries quantisation and, for the
local arms, the served window (`-ctx64k`); `params.context_window` carries the window as
declared for the run.

`mode` is `spec` for the measured runs (4,760) and `spec-fullaccess` for the reference builds
(45: one Opus 4.8 run per implementation × specification, with the suite visible, all green).
The references are the fallback start points (section 3.1); they are not an arm.

---

## 2. What is in the release

| | runs (`mode: spec`) | cells | arms |
|---|---|---|---|
| main campaign, `results/results.jsonl` | 4,085 | 1,361 | 31 |
| `results/pi087-ctxladder.jsonl` (pi 0.87.1, qwen3.6:27b-q4, windows 32k–256k) | 540 | 180 | 4 |
| `results/pi087-qwen38.jsonl` (pi 0.87.1, qwen3.8:27b-q4, 256k) | 135 | 45 | 1 |

Five implementations of one application: `pacer-django`, `pacer-django-untyped`,
`pacer-fastapi`, `pacer-go`, `pacer-java`. Nine specifications, 001 to 009.

**Not in the release**, with the reason:

- **The Next.js implementation** and every row, run tag and log of it. It was graded against
  `next dev`, which compiles each route on its first request. When that outlasts a test's
  expectation timeout, the test fails although the code is correct, and which test it hits
  depends on the machine (885 runs of the two harnesses, 2026-07-23 to 09-26): re-grades of
  recorded-green runs came back red with a different
  failing set each time, and a claude-code run that ended `success` (the agent's own last run of
  the same suite was green) was graded red in 24 of 263 cases on that stack against 2 of 1,243
  on the other five. Its grades do not reproduce, so the stack is not part of the analysis. Each
  stack climbs its own ladder, so leaving it out changes no row of the other five.
- **Arms stopped early on observed results**, **pilots** superseded by a later configuration,
  and **arms whose runs measured a harness or serving defect** rather than the model. The arms
  stopped on their results make the release's model list not missing at random: it is not a
  list of everything that was tried. What each withheld arm had produced (admitted runs on the
  five stacks, both harnesses where the arm ran under both):

  | arm | runs | green | specs reached | ran | why withheld |
  |---|---|---|---|---|---|
  | granite4.1:8b-q4 | 32 | 0 | 001 | 2026-08-07 to 08 | stopped on observed results |
  | north-mini-code-1.0:q4 | 62 | 0 | 001–003 | 2026-08-07 to 08 | stopped on observed results |
  | devstral-small-2:24b-q4 | 2 | 0 | 001 | 2026-08-07 to 08 | stopped on observed results |
  | pi + laguna-xs-2.1:q4 | 61 | 16 | 001–004 | 2026-08-06 to 07 | environment failures in the pi runs that could not be fixed without changing the harness |
  | pi + qwen3-coder:30b-a3b-q4 | 136 | 5 | 001–009 | 2026-08-07 to 21 | a pi + ollama + qwen3-coder stream defect ended about half of its runs (78 of 163 over all six stacks), recorded as success |
  | poolside/laguna-s-2.1 (free tier) | 157 | 74 | 001–009 | 2026-08-03 to 17 | claude-code: 12 cells across a mid-arm change of CPU architecture; pi: unfinished, rate-limited free tier |
  | claude-code qwen3.6:27b q4, q4-ctx64k, q8 pilots | 30 | 12 | 001–002 | 2026-07-25 | n=1 pilots at the server's default window, superseded by the windowed arms |
- **The opencode harness**: 117 runs on the five stacks (22 green, specs 001–005, 2026-08-04 to 05). Its
  reasoning-effort default was never established, so its rows are not configuration-comparable
  with the other two.
- **Runs of a prompt-injection sub-study** graded on modified suites.
- **Discarded runs** (section 5): counted, not released, and neither are their logs or code.

**Harnesses are not pooled.** claude-code is the main harness; pi is the comparison harness.
The same model runs under them with different context handling, reasoning defaults (3.5) and
failure modes (3.2). The two pi 0.87.1 campaigns carry `campaign` on every row and a prefix on
their refs; they measure that pi version and are never pooled with the 0.80.6/0.83.0 rows of
the same model. The flat tables key cells and arms by `campaign`.

---

## 3. Properties that change a value

### 3.1 A third of the runs were built on the reference's code

`start_point_fallback` is true on 1,386 of 4,085 main-campaign runs (34 %) and 171 of 675 in
the two pi 0.87.1 campaigns. Such a run began from the reference build of the previous
specification because the arm's own previous rung was not green. The share is near zero for the
strongest arms and above 85 % for the 9B arms and the 32k-window arms (`arms.csv`,
`fallback_start_share`).

"Model X passed spec-N" therefore means, for such a run, "from a correct base it did not
build". Split green rates by `start_point_fallback`, or restrict to own-rung rows; a claim about
climbing the whole ladder uses own-rung rows only. Raw green rates across arms reward early
failure, because a weak arm is handed a sound base more often. All attempts of a cell share one
start point (`cells_long.csv`, `fallback_start`).

### 3.2 pi: `pi exited None` is a stall label, and one output defect

202 of the 203 pi rows terminated `no_progress` carry `agent.error_message = "pi exited None:"`.
It is the harness's own stall stop (four identical failing verify results in a row; the harness
stops pi and records `returncode: None`), not a process death: every such row has at least four
`verify_calls`, empty stderr, and a transcript that ends on the agent's verify call. Count them
as ordinary red results; there is no "runs the harness survived" subset.

pi's JSON output mode in 0.80.6 and 0.83.0 re-serialised the whole message on every streaming
event (fixed upstream in 0.84.0). One run died of it at the Node heap ceiling and was repeated
with 0.83.0 plus only the delta-event part of the fix (`harness_version` `0.83.0-pr7394.2`;
`tools/pi-0.83.0-pr7394.2/`). Elsewhere it cost time, not outcomes: on pi +
deepseek-v4-flash, `duration_s` overstates the agent's work, so leave that arm out of time
comparisons. Tokens are unaffected.

### 3.3 Cost and tokens

`agent.cost_usd` is absent on 2,232 of 4,085 main-campaign runs (55 %) and on every pi 0.87.1
row: subscription-billed and local arms report none, and a run cut short before its final usage
event reports none. Absent is never zero, and absence is not at random (a run that died before
reporting is almost always red). Where it is present on a non-Anthropic model under claude-code
it is Anthropic's price table applied to another vendor's model (on the deepseek arm about ten
times the wire figure). The flat tables therefore call it `agent_cost_usd_not_comparable`. The
270 runs that went through the wire-level proxy carry `upstream.*` tokens and cost, measured on
the wire.

**Input-side tokens** (`prompt + cache_read + cache_creation`, column `input_side_tokens`) are
every prompt token sent to the model, summed over the run's calls, in both harnesses: pi on
OpenAI-style endpoints reports the cached part as `cache_read_tokens` (its sum with
`prompt_tokens` equals the wire's `prompt_tokens` on the proxied runs); claude-code on
Anthropic-style endpoints keeps `cache_read_input_tokens` separate, so nothing is counted twice;
ollama reports the whole prompt and no cache, so `cache_read_tokens` is 0 on every local arm. 12
claude-code rows carry no agent token counts (a killed run never emits the final result event);
all 12 went through the proxy, where `upstream.*` holds the count.

The same quantity differs between harnesses for reasons of the harness. For qwen3.8:27b on
ollama, the median run reads 3.98 M input-side tokens under claude-code and 1.62 M under pi: the
first call carries 28.8 k tokens under claude-code (system prompt, tool definitions, task) and
6.1 k under pi, every later call repeats it, claude-code takes 58.5 turns in the median and pi
41, and claude-code's row also counts its own background calls. A cross-harness effort
statement is a statement about the harness with its overhead. Input-side tokens also count
cached context on every call, and how much was cached depends on the provider and its load, so
the cache share is not comparable either.

**A cache-independent profile** is joined into `runs.csv`, derived from the transcripts:
`model_calls`; `first_input_tokens` (the first prompt: fixed prompt plus task);
`peak_context_tokens`; `new_input_tokens` (the first prompt plus the growth from each call to
the next, i.e. what the model had to read at least once; after a compaction, the part beyond the
first prompt); `compactions` (drops of the per-call prompt by more than 10 %);
`calls_at_window` (3.4); `token_profile_source` (`stream`, the harness's per-call usage, or
`proxy`, the wire record, which also sees claude-code's background calls). For qwen3.8:27b the
medians are 113 k (claude-code) and 61 k (pi) new input tokens. `cells_long.csv` has the median
over green runs per cell. The profile is empty on 134 of the 135 claude-code +
deepseek-v4-flash runs: through OpenRouter the stream carries zero usage, and the proxy's
per-call log of those runs was lost.

### 3.4 The context window, and what happens at its edge

410 runs, all `claude-*` models under claude-code, record no window: they ran at the client's
default, which changed on 2026-08-01 when `CLAUDE_CODE_MAX_CONTEXT_TOKENS` started being set.
Name them `unrecorded`; never assume the advertised number. Elsewhere the window is in the model
name, in `params.context_window`, or `provider-default` for the hosted OpenAI models (`arms.csv`,
`context_window`).

When a conversation outgrows the window, the local model server (ollama; checked in its source
at v0.32.14) cuts in one of two places:

- **The input, silently.** Before the model sees a request, whole messages are dropped from the
  front of the conversation until it fits, keeping the system messages and the latest one; if
  it still does not fit, the context is shifted. The request is answered normally, neither
  harness is told, and nothing reaches the row. In both harnesses the specification is the
  first user message, so the task is among the first things dropped. The trace in the
  transcript is `calls_at_window`: calls whose reported prompt is at 97 % of the window or more.
  It is an indicator, not a count of cut requests.
- **The output, visibly.** When the window fills while the model is answering, the answer stops
  mid-message and the run ends there. A tool call runs only once it has arrived in full, so the
  graded code is what the earlier, complete steps wrote. This is `termination_reason:
  truncated`, and `transcript_cut` in `runs.csv` for every run (the label arrived on
  2026-08-07; section 4.3).

| arm (main campaign unless named) | runs | runs with calls at the window; median share of their calls | output cut (runs) |
|---|---|---|---|
| claude-code, local 256k arms | 1,220 | 75: qwen3.5:9b q4 33, bf16 31; gemma4 5; others 6 | 0 |
| pi, local 256k arms | 893 | 1 | 1 |
| claude-code qwen3.6:27b ctx32k-managed | 135 | 135; 0.89 | 0 |
| claude-code qwen3.6:27b ctx64k-managed | 135 | 130; 0.85 | 0 |
| claude-code qwen3.6:27b ctx128k-managed | 135 | 41; 0.33 | 0 |
| pi qwen3.6:27b ctx32k-managed | 135 | 120; 0.12 | 109 (1 green) |
| pi qwen3.6:27b ctx64k-managed | 135 | 88; 0.06 | 80 (6 green) |
| pi qwen3.6:27b ctx128k-managed | 135 | 6; 0.03 | 3 |
| pi 0.87.1 ctx32k / 64k / 128k / 256k | 135 each | 11 / 0 / 0 / 0 | 10 / 0 / 0 / 0 |

The harnesses fail differently. claude-code does not compact early enough under
`CLAUDE_CODE_MAX_CONTEXT_TOKENS`: once its conversation crosses the window, every later request
is cut at the front, so most of such a run is spent without the specification. pi 0.83.0
touches the edge once, compacts and continues, but does not compact inside a single long
answer, so the run ends on a cut message; pi 0.87.1 mostly avoids both. What follows:

- **The context ladder measures this.** Its small-window rows are results, but of "this
  harness at this window, truncation included", not "the model with less memory".
- **At 256k, a claude-code qwen3.5:9b figure includes silent input truncation** (a quarter of
  its runs; none of them green, so no verdict hangs on it).

### 3.5 Thinking is not comparable across harnesses by its label

claude-code sent `thinking: {"type": "adaptive"}` on every call, to every provider. pi sends
reasoning `effort=medium` when nothing is set (its own default, not the provider's) and clamps
unsupported levels silently; against ollama that setting took effect only from 2026-08-05, and
110 pi rows of local arms from 2026-08-04/05 carry no `thinking_level`, so whether they reasoned
is unknown (`reasoning_setting_known` false in `runs.csv`). Two arms labelled
"default" therefore ran two different explicit settings. `reasoning_tokens` is reported by pi
only (552 of 2,524 pi rows); Opus and Sonnet encrypt their reasoning. Report "blocks only" where
the content is encrypted, and never 0 %.

### 3.6 Model serving versions are not on the rows

The local arms were served by ollama 0.32.1 (the cluster image) except laguna-xs-2.1 (0.32.5)
and qwen3.8:27b (0.32.14). No released row records the version. The truncation mechanism of 3.4
was read in the 0.32.14 source.

---

## 4. Properties that change the interpretation

### 4.1 `incomplete` is two situations under one label

96 main-campaign runs. The claude-code harness runs up to six sessions (the first plus five
resumes) and `incomplete` is what remains when the loop ends without green: either all ran with
budget left, or too little model time was left for another. `resume_attempts` against
`duration_s − verify_seconds` separates them. Neither is a `timeout` (METHODOLOGY.md, 3.3).

### 4.2 Uneven n

A run counts toward its cell if its termination is a result (`success`, `no_progress`,
`max_turns`, `timeout`, `incomplete`, `truncated`; METHODOLOGY.md, 3.3). Every cell of the two
pi 0.87.1 campaigns is n=3. In the main campaign 1,270 of 1,361 cells are; the rest:

- n=1 and n=2: the claude-fable-5 comparison point (32 and 5 cells, a budget decision) and the
  pi + claude-sonnet-5 probe (11 cells, single runs);
- n=4: one spec-001 run made before its arm's batch and kept (18 cells: claude-code Haiku 4.5
  and qwen3.8, pi qwen3.8 on every stack; pi gemma4, qwen3.5:9b-q4 and qwen3.6:35b-a3b on
  `pacer-django`);
- n=6: pi + qwen3.5:9b-q4, specifications 002 to 006 on every stack, whose batches ran twice
  (25 cells); all six runs count.

Print the actual n, and compute per-cell rates before pooling, or the n=6 cells weigh double.

### 4.3 The output cut is under-labelled on older pi rows

pi learned the label `truncated` on 2026-08-07; the main campaign's pi 32k and 64k rows ran
before that. Their 189 runs that end on a cut message (3.4) are labelled `success` or
`no_progress`. For those arms take the classification from `transcript_cut` and
`transcript_cut_kind` (`context_exhausted`, `output_ceiling`, `unclear`) in `runs.csv`, not
from `termination_reason`. The 13 rows labelled `truncated` are pi + ctx128k (3) and pi 0.87.1
+ ctx32k (10).

### 4.4 pi's 128k rung was completed seven weeks after its siblings

The main campaign's pi ctx128k-managed arm stopped at spec-001 on 2026-08-05; specifications
002–009 ran from 2026-09-24 to 26 on the same pi version, cluster and serving. It is complete,
but its later specifications are weeks younger than the neighbouring windows' runs.

### 4.5 The `diff` field does not count new files

`diff.files_changed`, `lines_added` and `lines_removed` (and `empty_diff`) are taken from the
working tree before new files are staged, so a file the agent created is not in them. The
committed change of a run is `git diff <start_point> <run_tag>` in the implementations bundle.

### 4.6 One baseline test fails independently of the implementation

`clicking a material link logs an activity and processes without error`, a baseline test in
every suite since `v0.2.0`, is the only failure of 49 runs in 31 cells, on all five stacks and
under both harnesses: a run one test short of green for a reason that is not its own change. A
re-grade of such a run during validation came back green. Report green rates with and without
runs whose only failure is this test, or say which one is reported: `only_failure_material_link` in `runs.csv` marks them, and
`e2e_failed_tests` lists every run's failing tests. Any single-run claim that turns on this test needs a repeat.

---

## 5. Discarded runs

A run that did not measure the model under the recorded configuration was moved out of the
dataset with a documented reason and re-run where its cell needed it. Discarded runs are not
results and are not part of this release: no rows, no logs, no code. Of the arms, stacks and
harnesses in this release, 1,179 runs were discarded:

| runs | reason |
|---|---|
| 550 | graded at a suite or specification commit that a later re-cut superseded (all claude-code; the cells were re-run at the final commit) |
| 300 | started from the wrong point: a batch script submitted a cumulative chain with the wrong start point, a run was built on a run that was itself discarded, or a reference start was used although the own rung was green |
| 137 | never collected: finished on the cluster, but the batch was resubmitted or never written back; the cells have n=3 from other batches |
| 136 | output ceiling not controlled: the pi arm ran with a missing or uncontrolled max-output setting |
| 53 | infrastructure: the model server or provider stopped answering, an expired login, a quota or session limit, a harness crash |
| 3 | the agent read acceptance-suite information outside its sandbox (METHODOLOGY.md, 5.3); the cells were re-run in the hardened sandbox, no verdict changed |

---

## 6. What is folded in and needs no footnote

- Green is recomputed from `e2e` at read time (section 1).
- Every released row is graded at the final commit of its specification's suite tag; rows are
  comparable only if their `specs_commit` matches.
- Infrastructure endings (`no_output`, `oom_killed`, `killed_externally`, `harness_refused`,
  `provider_error`) are discarded, not in the release.
- `verify_seconds` is recorded so that claude-code's wall clock can be corrected to model time
  (`model_seconds` in `runs.csv`); `duration_s` alone overstates the agent's effort.
- Every archived transcript was audited before release: for a sight of the acceptance suite,
  for a dead model server, and for an infrastructure ending filed as a result. A claude-code run
  that needed `--resume` continuations has one transcript per session. 1,903 of the 1,916 earlier
  sessions were audited; the other 13 were never archived (runs from two workstations that no
  longer exist), so for those runs only the last session was checked.

---

## 7. Checklist before a number leaves the data

- Is the scope a row selection over `arms.csv`, with each arm's coverage printed?
- Are fallback-started and own-rung runs separated?
- Is the per-cell n printed?
- Does every model figure carry its context window, `unrecorded` where it is?
- Is cost computed from tokens for any proxied arm, and is coverage stated?
- Does a cross-harness effort comparison say it includes each harness's own prompt and calls?
- Are pi arms reported as run (no "survived" subset), and is `duration_s` of pi +
  deepseek-v4-flash left out of time comparisons?
- Do all pooled rows share `harness`, `campaign` and `specs_commit`?
- Is a context-ladder figure stated as "harness at this window, truncation included", with the
  output cut taken from `transcript_cut`, not from `termination_reason`?
- Is it said how runs whose only failure is the material-link test (4.6) are counted?
