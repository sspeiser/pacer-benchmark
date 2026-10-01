#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.12"
# dependencies = ["pyyaml"]
# ///
"""
scripts/regrade_sample.py
=========================
Agent-free check of the recorded outcomes: re-grade a stratified random sample
of frozen runs from their immutable tags and compare pass/fail/skip with the
row. No model, no API, no proxy; only git, the app runtimes, and Playwright.

    uv run scripts/regrade_sample.py sample --size 36        # -> results/regrade-plan.jsonl
    uv run scripts/regrade_sample.py run                     # grade_tag.py per run -> results/regrade-sample.jsonl
    uv run scripts/regrade_sample.py compare                 # recorded vs re-graded, per run + agreement

Why this exists: the campaign's orchestration evolved while it ran. The
grading half (seed baseline shape, migrate with the implementation's own
migration, start, run the frozen suite) is what every row's outcome rests on.
Re-grading the archived code with the released kit and getting the recorded
outcome back shows that the kit grades the way the campaign graded, without
anyone having to audit the campaign's history.

Expectations: grading is deterministic up to suite flakiness. A run whose
pass/fail/skip counts reproduce exactly is a match; a one-test difference on a
test known to be flaky (DATA-GUIDE.md) is reported as such; anything larger is
a finding to inspect (the tag, the suite commit, the server log).
"""
from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RESULTS = ROOT / "results" / "results.jsonl"
PLAN = ROOT / "results" / "regrade-plan.jsonl"
OUT = ROOT / "results" / "regrade-sample.jsonl"
from analysis_policy import ADMITTED_TERMINATIONS as ADMITTED  # one definition (ANALYSIS-PLAN (n))

sys.path.insert(0, str(HERE))
from replicate import HARNESSES  # noqa: E402


def load_rows(path: Path) -> list[dict]:
    rows = [json.loads(l) for l in path.open() if l.strip()]
    return [r for r in rows if r.get("mode") == "spec"
            and r.get("harness") in HARNESSES and not r.get("campaign")
            and not str(r.get("specs_ref", "")).startswith("injection/")
            and (r.get("agent") or {}).get("termination_reason") in ADMITTED
            and r.get("commit") and r.get("run_tag")]


def cmd_sample(a: argparse.Namespace) -> None:
    rows = load_rows(Path(a.results))
    # Only arms the release publishes: a withheld arm is not a cell a reader can check
    # (ANALYSIS-PLAN (s) item 10; the 2026-09-30 draw sampled one, pi granite4.1).
    import yaml
    from analysis_policy import withheld_arm
    prof = yaml.safe_load(Path(a.version).read_text())
    rows = [r for r in rows if not withheld_arm(r, prof)]
    if a.specs:
        keep = set(a.specs.split(","))
        rows = [r for r in rows if r["spec"] in keep]
    strata: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        strata[(r["harness"], r["impl"])].append(r)
    rng = random.Random(a.seed)
    per = max(1, a.size // len(strata))
    plan = []
    for key in sorted(strata):
        rs = strata[key]
        rng.shuffle(rs)
        # half green, half not, where the stratum allows: both directions of error matter
        greens = [r for r in rs if (r.get("e2e") or {}).get("fail") == 0 and (r.get("e2e") or {}).get("skipped") == 0]
        others = [r for r in rs if r not in greens]
        pick = greens[: (per + 1) // 2] + others[: per // 2]
        pick += [r for r in rs if r not in pick][: per - len(pick)]
        for r in pick:
            e = r.get("e2e") or {}
            plan.append({"run_id": r["run_id"], "harness": r["harness"], "model": r["model"], "impl": r["impl"],
                         "spec": r["spec"], "run_tag": r["run_tag"], "commit": r["commit"],
                         "specs_ref": r.get("specs_ref"), "specs_commit": r.get("specs_commit"),
                         "recorded": {"pass": e.get("pass"), "fail": e.get("fail"), "skipped": e.get("skipped"),
                                      "failed_tests": e.get("failed_tests") or []}})
    with Path(a.plan).open("w") as f:
        for p in plan:
            f.write(json.dumps(p) + "\n")
    print(f"Plan: {len(plan)} runs over {len(strata)} (harness, stack) strata -> {a.plan}")


def cmd_run(a: argparse.Namespace) -> None:
    plan = [json.loads(l) for l in Path(a.plan).open() if l.strip()]
    if a.impl:
        plan = [p for p in plan if p["impl"] in a.impl]
    if a.limit:
        plan = plan[: a.limit]
    done = set()
    if Path(a.out).exists():
        done = {json.loads(l).get("tag") for l in Path(a.out).open() if l.strip()}
    for p in plan:
        if p["run_tag"] in done:
            print(f"skip {p['run_tag']} (already graded)")
            continue
        cmd = ["uv", "run", str(HERE / "grade_tag.py"), "--impl", p["impl"], "--tag", p["run_tag"],
               "--spec", p["spec"], "--out", a.out]
        if p.get("specs_ref"):
            cmd += ["--specs-ref", p["specs_ref"]]
        if a.arch_root:
            cmd += ["--arch-root", a.arch_root]
        if a.specs_root:
            cmd += ["--specs-root", a.specs_root]
        print("\n$ " + " ".join(cmd))
        if a.print_only:
            continue
        rc = subprocess.run(cmd, cwd=ROOT).returncode
        if rc != 0:
            print(f"grade_tag exited {rc} for {p['run_tag']}", file=sys.stderr)
            if a.stop_on_error:
                sys.exit(rc)


def cmd_compare(a: argparse.Namespace) -> None:
    plan = {p["run_tag"]: p for p in (json.loads(l) for l in Path(a.plan).open() if l.strip())}
    if not Path(a.out).exists():
        sys.exit(f"{a.out} does not exist; nothing to compare")
    graded = {}
    for l in Path(a.out).open():
        if l.strip():
            g = json.loads(l)
            graded[g["tag"]] = g  # last grade of a tag wins
    # A run quarantined after the sample was drawn is no longer part of the dataset: its
    # re-grade still says something about the grader, but it is not counted (and named).
    admitted = None
    if Path(a.results).exists():
        admitted = {r["run_id"] for r in (json.loads(l) for l in Path(a.results).open() if l.strip())
                    if (r.get("agent") or {}).get("termination_reason") in ADMITTED}
    left_out = []
    exact = flaky = differ = 0
    print("| harness | stack | model | spec | recorded p/f/s | re-graded p/f/s | suite commit same | result |")
    print("|---|---|---|---|---|---|---|---|")
    for tag, p in sorted(plan.items(), key=lambda kv: (kv[1]["harness"], kv[1]["impl"], kv[1]["spec"])):
        g = graded.get(tag)
        if not g:
            continue
        rid = tag.split("/", 1)[-1]
        if admitted is not None and rid not in admitted:
            left_out.append(f"{p['harness']} {p['model']} {p['impl']} {p['spec']} ({rid}, no longer admitted)")
            continue
        r, e = p["recorded"], g.get("e2e") or {}
        same_suite = (g.get("specs_commit") == p.get("specs_commit"))
        rec = (r["pass"], r["fail"], r["skipped"])
        new = (e.get("pass"), e.get("fail"), e.get("skipped"))
        if rec == new:
            res = "exact"; exact += 1
        elif abs((r["fail"] or 0) - (e.get("fail") or 0)) + abs((r["skipped"] or 0) - (e.get("skipped") or 0)) <= a.flaky_tolerance:
            res = f"within {a.flaky_tolerance} test"; flaky += 1
        else:
            res = "DIFFERS"; differ += 1
        print(f"| {p['harness']} | {p['impl'].replace('pacer-', '')} | {p['model']} | {p['spec']} | {rec[0]}/{rec[1]}/{rec[2]} | {new[0]}/{new[1]}/{new[2]} | {'yes' if same_suite else 'NO'} | {res} |")
    for x in left_out:
        print(f"\nleft out: {x}")
    n = exact + flaky + differ
    if n:
        print(f"\n{n} re-graded: {exact} exact, {flaky} within tolerance, {differ} differ.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sample"); s.add_argument("--results", default=str(RESULTS)); s.add_argument("--plan", default=str(PLAN))
    s.add_argument("--size", type=int, default=36, help="target sample size, spread over (harness, stack) strata")
    s.add_argument("--seed", type=int, default=20260922)
    s.add_argument("--version", default=str(HERE.parent / "release" / "versions" / "v1.1.0.yaml"),
                   help="release profile whose withheld arms are left out")
    s.add_argument("--specs", help="restrict to these spec ids, comma-separated (e.g. the public specs of a release)")
    s.set_defaults(fn=cmd_sample)
    r = sub.add_parser("run"); r.add_argument("--plan", default=str(PLAN)); r.add_argument("--out", default=str(OUT))
    r.add_argument("--impl", action="append"); r.add_argument("--limit", type=int)
    r.add_argument("--arch-root"); r.add_argument("--specs-root")
    r.add_argument("--print-only", action="store_true"); r.add_argument("--stop-on-error", action="store_true"); r.set_defaults(fn=cmd_run)
    c = sub.add_parser("compare"); c.add_argument("--plan", default=str(PLAN)); c.add_argument("--out", default=str(OUT))
    c.add_argument("--results", default=str(RESULTS), help="runs no longer admitted here are left out")
    c.add_argument("--flaky-tolerance", type=int, default=1, help="tests of fail+skip difference still counted as flaky, not differing")
    c.set_defaults(fn=cmd_compare)
    a = ap.parse_args(); a.fn(a)


if __name__ == "__main__":
    main()
