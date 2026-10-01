# pi 0.83.0-pr7394.2 — pi 0.83.0 with only the JSON delta-event fix

Why it exists: ANALYSIS-PLAN (l). pi 0.80.6/0.83.0 in `--mode json` re-serialise the whole
cumulative assistant message in every `message_update` event (pi issue #7290), so output grows
with the square of a message's length; one benchmark run died of it at Node's heap ceiling.
This build is pi 0.83.0 with exactly one change: `message_update` carries the delta
(`toJsonEvent`, the first half of upstream PR #7394). Agent logic, prompts, compaction, tools
and providers are untouched. The PR's second half, stdout backpressure, is left out: in 0.83.0
it makes the internal EventStream queue drain quadratically (pi #9055, fixed only in 0.86.0),
and a run with it span at full CPU without reading the model's stream.

The benchmark harness drops `message_update` lines and reads only `message_end`, so the change
is invisible to it.

## Artifact

- Tarball: `earendil-works-pi-coding-agent-0.83.0-pr7394.2.tgz` (hosted with the log archive; rebuild it
  with the steps below and compare against `SHA256SUMS`)
- `SHA256SUMS` next to this file.
- Patch: `pr7394-delta-events-only.patch` (against tag `v0.83.0` of
  https://github.com/earendil-works/pi, formerly badlogic/pi-mono).
- It ships the published package's `npm-shrinkwrap.json`, so its dependencies — including
  `@earendil-works/pi-ai`, `pi-agent-core`, `pi-tui` at exactly 0.83.0 — install identically.

## Rebuild

    git clone https://github.com/earendil-works/pi && cd pi && git checkout v0.83.0
    git apply <this dir>/pr7394-delta-events-only.patch
    npm ci --ignore-scripts
    # use the PUBLISHED sibling packages, not the workspace ones: building pi-ai from source
    # re-generates its model catalog from the network and would not be 0.83.0
    for p in pi-ai pi-agent-core pi-tui; do
      rm -rf node_modules/@earendil-works/$p
      mkdir -p node_modules/@earendil-works/$p
      npm pack @earendil-works/$p@0.83.0 && tar xzf earendil-works-$p-0.83.0.tgz \
        -C node_modules/@earendil-works/$p --strip-components=1
    done
    cd packages/coding-agent
    npm pack @earendil-works/pi-coding-agent@0.83.0   # for its npm-shrinkwrap.json
    tar xzf earendil-works-pi-coding-agent-0.83.0.tgz package/npm-shrinkwrap.json --strip-components=1
    # set "version" to 0.83.0-pr7394.2 in package.json and npm-shrinkwrap.json
    npm run build && npm pack

Verification done on 2026-09-25: built WITHOUT the patch, `dist/` is byte-identical (every
.js and .d.ts) to the published 0.83.0 package; with the patch only `modes/json-event.*`,
`modes/print-mode.js`, `modes/rpc/rpc-mode.js` and three `.d.ts` files differ. A 34 KB single
write: published 0.83.0 emitted 309 MB of stdout in 522 s; this build 2.3 MB (over a pipe,
gpt-5.6-sol via Codex), same file written.

## Install (cluster pattern)

    npm i -g --prefix ~/.local/pacer-vendor/pi-0.83.0-pr7394.2 earendil-works-pi-coding-agent-0.83.0-pr7394.2.tgz
    # put ~/.local/pacer-vendor/pi-0.83.0-pr7394.2/bin first on PATH for the run;
    # `pi --version` prints 0.83.0-pr7394.2, which the runner records as harness_version
