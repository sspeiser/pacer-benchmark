#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "tiktoken",
#   "lizard",
# ]
# ///
"""
scripts/measure.py
===================
Collect codebase metrics for one Pacer implementation living in the sibling
`pacer-architectures` repo.

Usage
-----
  python3 scripts/measure.py --impl pacer-go
  python3 scripts/measure.py --impl pacer-go --arch-root /path/to/pacer-architectures
  python3 scripts/measure.py --impl pacer-go --root /tmp/some-worktree   # e.g. inside a runner.py worktree
  python3 scripts/measure.py --impl pacer-go --json          # machine-readable
  python3 scripts/measure.py --impl pacer-go --append         # append to results/results.jsonl

Requirements
------------
  pip install tiktoken
  # tokei must be in PATH (brew install tokei / cargo install tokei) for accurate SLOC
  # gzip is optional (falls back gracefully); complexity (CCN) uses lizard, declared
  # as a script dependency above — one tool for all six stacks, comparable cross-stack.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
EXPERIMENTS_ROOT = SCRIPT_DIR.parent
# Default sibling layout: some-parent/{pacer-architectures,pacer-specifications,pacer-experiments}
DEFAULT_ARCH_ROOT = EXPERIMENTS_ROOT.parent / "pacer-architectures"
DEFAULT_RESULTS_FILE = EXPERIMENTS_ROOT / "results" / "results.jsonl"

# Source file extensions per implementation: from scripts/impls.yaml (the one
# place a stack is named); the literal fallback covers running this file alone.
def _load_extensions() -> dict[str, list[str]]:
    impls_file = SCRIPT_DIR / "impls.yaml"
    if impls_file.exists():
        try:
            import yaml
            data = yaml.safe_load(impls_file.read_text()) or {}
            return {k: list(v.get("source_extensions") or []) for k, v in data.items()}
        except Exception:  # yaml missing or malformed: fall through to the literal map
            pass
    return {
        "pacer-django":        [".py", ".html"],
        "pacer-django-untyped":[".py", ".html"],
        "pacer-java":          [".java", ".html"],
        "pacer-go":            [".go", ".html"],
        "pacer-next":          [".ts", ".tsx", ".html"],
        "pacer-fastapi":       [".py", ".html"],
    }


EXTENSIONS: dict[str, list[str]] = _load_extensions()

# Directories to skip within each implementation
SKIP_DIRS = {
    ".git", "__pycache__", "node_modules", ".next", "target",
    "build", "dist", ".venv", "venv", ".mypy_cache",
}


def collect_source_files(impl_dir: Path, exts: list[str]) -> list[Path]:
    files = []
    for root, dirs, filenames in os.walk(impl_dir):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fname in filenames:
            if any(fname.endswith(e) for e in exts):
                files.append(Path(root) / fname)
    return sorted(files)


def count_lines(files: list[Path]) -> dict[str, int]:
    total = blank = comment = 0
    for f in files:
        try:
            lines = f.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            total += 1
            stripped = line.strip()
            if not stripped:
                blank += 1
            elif stripped.startswith(("#", "//", "*", "<!--", "--")):
                comment += 1
    return {
        "total_lines": total,
        "blank_lines": blank,
        "comment_lines": comment,
        "sloc": total - blank - comment,
    }


def count_tokens(files: list[Path]) -> int:
    try:
        import tiktoken
    except ImportError:
        print("warning: tiktoken not installed — skipping token count", file=sys.stderr)
        return -1
    enc = tiktoken.get_encoding("cl100k_base")
    total = 0
    for f in files:
        try:
            total += len(enc.encode(f.read_text(errors="replace")))
        except OSError:
            continue
    return total


def gzip_size(files: list[Path]) -> int:
    buf = b""
    for f in files:
        try:
            buf += f.read_bytes()
        except OSError:
            continue
    return len(gzip.compress(buf))


def tokei_sloc(impl_dir: Path) -> dict | None:
    if not shutil.which("tokei"):
        return None
    try:
        result = subprocess.run(
            ["tokei", str(impl_dir), "--output", "json"],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            return None
        data = json.loads(result.stdout)
        totals = data.get("Total", {})
        return {
            "sloc": totals.get("code", 0),
            "blank_lines": totals.get("blanks", 0),
            "comment_lines": totals.get("comments", 0),
            "total_lines": totals.get("lines", 0),
        }
    except Exception:
        return None


def git_info(impl_dir: Path) -> dict:
    """
    Runs git commands with cwd=impl_dir rather than a fixed repo root: git resolves
    the containing repo from any subdirectory, so this works whether impl_dir sits
    in the main pacer-architectures checkout or inside a runner.py worktree.
    """
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True, cwd=impl_dir,
        ).stdout.strip()
        tag = subprocess.run(
            ["git", "describe", "--tags", "--exact-match", "HEAD"],
            capture_output=True, text=True, cwd=impl_dir,
        ).stdout.strip()
        return {"commit": sha or None, "tag": tag or None}
    except Exception:
        return {"commit": None, "tag": None}


# Directories excluded from the complexity average: vendored, generated, or build
# output, none of which is code the implementation's author wrote or the agent edits.
_CCN_EXCLUDE = [
    "*/node_modules/*", "*/.next/*", "*/dist/*", "*/build/*", "*/out/*",
    "*/vendor/*", "*/.git/*", "*/target/*", "*/__pycache__/*", "*/.venv/*",
]


def cyclomatic_complexity(impl_dir: Path, impl: str) -> float | None:
    """Mean function cyclomatic complexity (CCN) via **lizard** — ONE tool across all
    six stacks (Python, Go, Java, TS/TSX/JS), so the number is genuinely comparable
    cross-stack. Replaces the radon(Python)/gocyclo(Go)/nothing(Java, next) patchwork,
    which §9.15/§P6.17 conceded was incomparable and left Java/TS unmeasured (a reviewer
    liability). Averaged over every function lizard finds under `impl_dir`, excluding
    vendored/generated/build trees (_CCN_EXCLUDE). Returns None if lizard is unavailable
    or no functions are found."""
    try:
        import lizard
    except ImportError:
        return None
    try:
        ccns = [fn.cyclomatic_complexity
                for fi in lizard.analyze([str(impl_dir)], exclude_pattern=_CCN_EXCLUDE)
                for fn in fi.function_list]
        return round(sum(ccns) / len(ccns), 2) if ccns else None
    except Exception:
        return None


def measure(impl: str, root: Path | None = None) -> dict:
    impl_dir = (root or DEFAULT_ARCH_ROOT) / impl
    if not impl_dir.is_dir():
        sys.exit(f"Directory not found: {impl_dir}")

    exts = EXTENSIONS.get(impl, [".py", ".html", ".ts", ".go", ".java"])
    files = collect_source_files(impl_dir, exts)

    # Prefer tokei for line counts if available
    line_counts = tokei_sloc(impl_dir) or count_lines(files)

    token_count = count_tokens(files)
    gz_size = gzip_size(files)
    cc = cyclomatic_complexity(impl_dir, impl)
    git = git_info(impl_dir)

    return {
        "impl": impl,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "commit": git["commit"],
        "tag": git["tag"],
        "codebase": {
            "file_count": len(files),
            "sloc": line_counts["sloc"],
            "total_lines": line_counts["total_lines"],
            "blank_lines": line_counts["blank_lines"],
            "comment_lines": line_counts["comment_lines"],
            "token_count_cl100k": token_count,
            "gzip_bytes": gz_size,
            "avg_cyclomatic_complexity": cc,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure codebase metrics for a Pacer implementation.")
    parser.add_argument("--impl", required=True, help="Implementation directory name (e.g. pacer-go)")
    parser.add_argument(
        "--root", "--arch-root", dest="root",
        help="Override the directory containing implementation subdirs "
             "(default: sibling ../pacer-architectures). Used by runner.py "
             "to point at a temporary worktree.",
    )
    parser.add_argument("--json", action="store_true", help="Output JSON only (for piping)")
    parser.add_argument("--append", action="store_true", help="Append result to results/results.jsonl")
    args = parser.parse_args()

    root = Path(args.root) if args.root else None
    result = measure(args.impl, root)

    if args.json or args.append:
        line = json.dumps(result)
        if args.append:
            DEFAULT_RESULTS_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(DEFAULT_RESULTS_FILE, "a") as f:
                f.write(line + "\n")
            print(f"Appended to {DEFAULT_RESULTS_FILE}", file=sys.stderr)
        if args.json:
            print(line)
    else:
        c = result["codebase"]
        print(f"\nMetrics for {result['impl']}  (commit {result['commit'] or 'unknown'})")
        print(f"  Tag:            {result['tag'] or '(none)'}")
        print(f"  Source files:   {c['file_count']}")
        print(f"  SLOC:           {c['sloc']:,}")
        print(f"  Total lines:    {c['total_lines']:,}")
        if c["token_count_cl100k"] >= 0:
            print(f"  Token count:    {c['token_count_cl100k']:,}  (cl100k_base)")
        print(f"  Gzip size:      {c['gzip_bytes']:,} bytes")
        if c["avg_cyclomatic_complexity"] is not None:
            print(f"  Avg complexity: {c['avg_cyclomatic_complexity']:.1f}")
        print()


if __name__ == "__main__":
    main()
