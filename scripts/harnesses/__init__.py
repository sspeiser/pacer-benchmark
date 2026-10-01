"""
Pluggable coding-agent backends for runner.py.

Two are released: claude-code and pi, which both run spec mode inside the same
bwrap sandbox. The campaign repository also has an opencode adapter, kept because
rows from it exist (excluded harness-level in every analysis, not released). Each
module's docstring states how its token accounting was verified. Adding a
harness does not touch runner.py: implement `Harness` from base.py, add a
module here, and register it in HARNESSES below.
"""

from __future__ import annotations

from .base import Harness
from .claude_code_harness import ClaudeCodeHarness
from .pi_harness import PiHarness

HARNESSES: dict[str, type[Harness]] = {
    "pi": PiHarness,
    "claude-code": ClaudeCodeHarness,
}
try:  # not part of the public release, whose rows name only claude-code and pi
    from .opencode_harness import OpenCodeHarness
    HARNESSES["opencode"] = OpenCodeHarness
except ImportError:
    pass


def get_harness(name: str) -> Harness:
    try:
        return HARNESSES[name]()
    except KeyError:
        raise SystemExit(
            f"Unknown harness {name!r}. Available: {', '.join(sorted(HARNESSES))}"
        )
