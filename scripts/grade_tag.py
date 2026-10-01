#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "pyyaml",
# ]
# ///
"""
Grade an already-built implementation tag against a frozen suite, with no agent.

The runner builds code and grades it in one pass; there was no way to re-grade an
EXISTING build against a different (e.g. fixed) suite without paying for a fresh
agent run. This is that: it reuses the runner's own seed/migrate/e2e building
blocks — NOT a hand-rolled copy, which is exactly how the seed-first-migrate-second
discipline gets silently broken — starting from a git tag instead of running a model.

It does not archive and does not touch results/results.jsonl. The result is printed
and appended to a separate file (default: logs/grade-only.jsonl), so a grade-only
measurement can never be mistaken for a real run in the trusted dataset.

Example — re-grade the django spec-003 build against the fixed v0.4.0 suite:

    uv run scripts/grade_tag.py \
        --impl pacer-django \
        --tag pacer-django/claude-code/claude-opus-4-8/spec/spec-003 \
        --spec 003
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import runner
from runner import (
    DEFAULT_ARCH_ROOT,
    DEFAULT_PORTS,
    DEFAULT_SPECS_ROOT,
    LOGS_ROOT,
    apply_migration,
    check_compiles,
    create_specs_worktree,
    create_worktree,
    load_specs,
    pipeline_lock,
    portable_paths,
    prepare_and_seed,
    repo_commit,
    run_e2e_tests,
    start_server,
    stop_server,
)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--impl", required=True)
    ap.add_argument("--tag", required=True,
                    help="git tag/ref in pacer-architectures holding the built code to grade")
    ap.add_argument("--spec", required=True,
                    help="spec id (specs.yaml) — supplies requires_migration and the default suite")
    ap.add_argument("--specs-ref", default=None,
                    help="pacer-specifications ref to grade against. Default: the spec's own specs_ref in specs.yaml.")
    ap.add_argument("--arch-root", default=str(DEFAULT_ARCH_ROOT))
    ap.add_argument("--specs-root", default=str(DEFAULT_SPECS_ROOT))
    ap.add_argument("--out", default=str(LOGS_ROOT / "grade-only.jsonl"))
    args = ap.parse_args()

    arch_root = Path(args.arch_root)
    specs_root = Path(args.specs_root)

    specs = {str(e["id"]): e for e in load_specs()}
    if args.spec not in specs:
        sys.exit(f"unknown spec {args.spec!r}; known: {sorted(specs)}")
    entry = specs[args.spec]
    specs_ref = args.specs_ref or entry.get("specs_ref")
    if not specs_ref:
        sys.exit(f"spec {args.spec} has no specs_ref and none was passed")
    migration_required = bool(entry.get("requires_migration", False))
    port = DEFAULT_PORTS.get(args.impl, 8000)

    grade_id = f"grade-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
    print(f"=== grade-only: {args.impl} @ {args.tag}  vs  {specs_ref} ===")

    # Same machine-wide lock a real run takes: this binds the app's fixed ports and
    # would collide with a concurrent pipeline exactly as one run collides with
    # another.
    with pipeline_lock(), tempfile.TemporaryDirectory(prefix="pacer-grade-") as tmpdir:
        print(f"Worktree from {args.tag} ...")
        worktree = create_worktree(args.impl, arch_root, args.tag, tmpdir)

        print(f"Pinning pacer-specifications to {specs_ref!r} ...")
        specs_worktree = create_specs_worktree(specs_root, specs_ref, tmpdir)
        specs_commit = repo_commit(specs_worktree)
        code_commit = repo_commit(worktree)
        print(f"  suite   {specs_ref} -> {specs_commit}")
        print(f"  code    {args.tag} -> {code_commit}")

        # Baseline-seeded DB carried forward by the BUILD's own migrations — the
        # runner's cumulative path, exercised here against the tag we are grading.
        # Code whose own migrations cannot carry the seeded baseline forward (a syntax error in a
        # migration, a module that does not import) is a red result the run recorded as such
        # (`migration_applied: false`, 0/0/0). Record it as the outcome instead of aborting, so the
        # re-grade can say whether it reproduces.
        seed_error = None
        try:
            prepare_and_seed(worktree, args.impl, arch_root, specs_worktree, port, args.tag, tmpdir)
        except RuntimeError as e:
            seed_error = str(e)
            print(f"Seeded baseline could not be migrated to this code: {seed_error[:300]}", file=sys.stderr)

        compiled, compile_error = check_compiles(worktree, args.impl)
        if seed_error:
            e2e = {"pass": 0, "fail": 0, "skipped": 0, "pass_rate": 0.0,
                   "failed_tests": ["(skipped: the seeded baseline could not be migrated to this code)"]}
        elif not compiled:
            print(f"Does not compile: {compile_error[:300]}", file=sys.stderr)
            e2e = {"pass": 0, "fail": 0, "skipped": 0, "pass_rate": 0.0,
                   "failed_tests": ["(skipped: code does not compile)"]}
        else:
            if migration_required:
                print("Applying migration to seeded pre-change data ...")
                ok, err = apply_migration(worktree, args.impl)
                if not ok:
                    print(f"Migration did not apply: {err[:300]}", file=sys.stderr)

            server_log = LOGS_ROOT / "servers" / f"{grade_id}-{args.impl}.log"
            server_log.parent.mkdir(parents=True, exist_ok=True)
            print("Starting server ...")
            try:
                server_proc = start_server(worktree, args.impl, port, log_path=server_log)
            except RuntimeError as e:
                print(f"Server did not start: {e}", file=sys.stderr)
                e2e = {"pass": 0, "fail": 0, "skipped": 0, "pass_rate": 0.0,
                       "failed_tests": ["(server did not start)"],
                       "server_log_path": str(server_log)}
            else:
                try:
                    print("Running e2e ...")
                    e2e = run_e2e_tests(f"http://localhost:{port}", specs_worktree)
                finally:
                    stop_server(server_proc)
                e2e["server_log_path"] = str(server_log)

    p, f, s = e2e.get("pass"), e2e.get("fail"), e2e.get("skipped")
    print(f"\n=== RESULT: {p} pass / {f} fail / {s} skip  (rate {e2e.get('pass_rate')}) ===")
    for t in (e2e.get("failed_tests") or [])[:25]:
        print(f"  FAIL {t}")

    rec = {
        "grade_id": grade_id,
        "ts": datetime.now(timezone.utc).isoformat(),
        "impl": args.impl,
        "tag": args.tag,
        "code_commit": code_commit,
        "specs_ref": specs_ref,
        "specs_commit": specs_commit,
        "spec": args.spec,
        "compiled": compiled,
        "e2e": e2e,
    }
    if seed_error:
        rec["seed_error"] = seed_error[:1000]
    portable_paths(rec)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("a") as fh:
        fh.write(json.dumps(rec) + "\n")
    print(f"\nAppended to {out} (NOT results.jsonl — grade-only, no archive).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
