"""Shared constants for the Pacer analysis dataset.

Keep paper-specific panels and exclusions in their respective generators. This
module contains only policy that is identical across analyses.
"""

# Terminations that are results (METHODOLOGY 3.3). `incomplete` (claude-code ran all its
# cycles, or had no time for another, without green; the code was graded) and `truncated`
# (the final message was cut at the context or output limit; the code was graded) are red
# results like `no_progress`. Everything else is infrastructure and belongs in the
# quarantine ledger. One definition, imported by every tool (ANALYSIS-PLAN (n)).
ADMITTED_TERMINATIONS = frozenset({"success", "no_progress", "max_turns", "timeout",
                                   "incomplete", "truncated"})


def withheld_arm(row: dict, prof: dict | None) -> bool:
    """True if the row belongs to an arm the release profile withholds (`withheld_arms`), or
    to a harness outside `public_harnesses`, or to an implementation in `withheld_impls`. Such
    rows, their run tags and their logs stay private. A replication-plan line nests its identity
    under `cell`. A row without harness and model (a regrade-sample line, keyed by its tag) has
    nothing to withhold. Without a profile (inside a release export, which is already filtered)
    nothing is withheld."""
    if not prof:
        return False
    cell = row.get("cell") or row
    if cell.get("impl") in set(prof.get("withheld_impls") or []):
        return True
    harness, model = cell.get("harness"), cell.get("model")
    if harness is None and model is None:
        return False
    harnesses = set(prof.get("public_harnesses") or [])
    if harnesses and harness not in harnesses:
        return True
    for arm in prof.get("withheld_arms") or []:
        if model == arm["model"] and arm.get("harness", "*") in ("*", harness):
            return True
    return False


def load_profile(path) -> dict | None:
    """The release profile at `path`, or None when it is absent or '' (a release export
    ships no profile: its rows are already the released ones)."""
    from pathlib import Path
    if not path or not Path(path).exists():
        return None
    import yaml
    return yaml.safe_load(Path(path).read_text())


def effective_termination(r: dict) -> str | None:
    """The termination a row counts with. A row the runner routed as infrastructure can
    be reinstated by a documented `reclassified` record, the mirror of a quarantine: the
    agent's own recorded `termination_reason` stays as it was, and the record names the
    reclassified value, the old one, the reason and where it is decided (e.g. pi087
    20260927-200024-4203a3: the only OOM victim was the agent's own tool process;
    ANALYSIS-PLAN (m)). Everything that asks "is this row a result" reads this."""
    rc = r.get("reclassified")
    if isinstance(rc, dict) and rc.get("termination_reason"):
        return rc["termination_reason"]
    return (r.get("agent") or {}).get("termination_reason")


# Campaigns released next to the frozen dataset: results/<name>.jsonl and, when present,
# results/<name>-invalid.jsonl. Their rows carry `campaign` and their refs the prefix
# "<name>/"; they are separate arms, never pooled with the main campaign's rows of the same
# model (ANALYSIS-PLAN (m)). One list, read by every tool that loads rows.
CAMPAIGN_FILES = ("pi087-ctxladder",   # ANALYSIS-PLAN (m): pi 0.87.1 on the qwen3.6-27b context ladder
                  "pi087-qwen38")      # ANALYSIS-PLAN (q): pi 0.87.1 + qwen3.8:27b ladder


def campaign_paths(results_dir) -> list:
    """[(rows, invalid)] of every released campaign found in `results_dir`."""
    from pathlib import Path
    d = Path(results_dir)
    return [(d / f"{n}.jsonl", d / f"{n}-invalid.jsonl") for n in CAMPAIGN_FILES if (d / f"{n}.jsonl").exists()]


SPECS = tuple(f"{i:03d}" for i in range(1, 10))

STACKS = (
    "pacer-django",
    "pacer-django-untyped",
    "pacer-fastapi",
    "pacer-go",
    "pacer-java",
    "pacer-next",
)

# Final claude-code arm list: ANALYSIS-PLAN §8 amendment (i), 2026-08-13.
FROZEN_CLAUDE_CODE_ARMS = frozenset({
    "claude-opus-4-8",
    "claude-sonnet-5",
    "claude-haiku-4-5-20251001",
    "deepseek/deepseek-v4-flash-0731",
    "gemma4:31b-it-q4_K_M",
    "qwen3.6:35b-a3b-q4_K_M",
    "qwen3.6:27b-q4_K_M-ctx32k-managed",
    "qwen3.6:27b-q4_K_M-ctx64k-managed",
    "qwen3.6:27b-q4_K_M-ctx128k-managed",
    "qwen3.6:27b-q4_K_M-ctx256k",
    "qwen3.6:27b-q8_0-ctx256k",
    "qwen3.6:27b-bf16",
    "qwen3.5:9b-q4_K_M",
    "qwen3.5:9b-bf16",
    "laguna-xs-2.1:q4_K_M",
})

