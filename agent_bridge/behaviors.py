from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from agent_bridge.errors import BridgeError

AccessMode = Literal["read", "write"]
EffortTier = Literal["low", "medium", "high", "xhigh", "max", "ultra"]

EFFORT_LADDER: tuple[EffortTier, ...] = ("low", "medium", "high", "xhigh", "max", "ultra")
APPROVAL_GATED_EFFORTS: frozenset[str] = frozenset({"max", "ultra"})
DIFF_SANITIZE_LINE_THRESHOLD = 120


@dataclass(frozen=True)
class BehaviorSpec:
    name: str
    code: str
    access: AccessMode
    baseline_effort: EffortTier
    allow_escalation: bool
    max_rounds: int
    attach_diff: bool
    default_ephemeral: bool
    contract: str
    followup_contract: str


ANTI_DEFENSIVE_CODE_RULES = (
    "Code hygiene rules (mandatory): "
    "(1) No defensive programming: do NOT wrap code in broad `except Exception`, silent fallbacks, or default values masking invalid configs; raise specific exceptions carrying offending values. "
    "(2) Prototype refactoring deletes superseded code directly: leave NO backward-compatibility shims, aliases, or commented-out blocks. "
    "(3) Write unit tests ONLY for core mechanisms promising algorithmic/state correctness; NEVER weaken, skip, or mock out existing test targets to pass. "
    "(4) Keep docstrings to 1-3 sentences on public APIs only and inline comments <= 2 lines for non-obvious invariants."
)

APPROVAL_ESCALATION_RULES = (
    "Sandbox & approval escalation: You run non-interactively under a strict kernel sandbox. "
    "Do NOT attempt to bypass sandbox boundaries, push git commits, or modify files outside the working directory. "
    "If completing the task genuinely requires an out-of-sandbox action (e.g., installing a new package, accessing external network/GPU hosts, or editing paths outside the worktree), "
    "save completed work in place, emit a section starting with `[NEEDS_APPROVAL]` listing the exact command, reason, and blast radius, and finish cleanly so the host coordinator can request user approval and resume your session."
)

BEHAVIORS: dict[str, BehaviorSpec] = {
    "blind-plan": BehaviorSpec(
        name="blind-plan",
        code="B2",
        access="read",
        baseline_effort="high",
        allow_escalation=True,
        max_rounds=2,
        attach_diff=False,
        default_ephemeral=False,
        contract=(
            "Role: Independent architectural advisor (read-only). Formulate an unanchored technical design from raw repository facts. "
            "Verify every referenced file, symbol, and config path in the workspace before citing it; mark unverified assumptions explicitly. "
            "Output dense structured slots only (no prose filler or defensive disclaimers):\n"
            "[RECOMMENDED_DESIGN]\n[KEY_MECHANISMS_AND_FILES]\n[TRADEOFFS_AND_RISKS] (concrete trigger conditions only)\n[DECISIONS_FOR_USER]"
        ),
        followup_contract=(
            "Follow-up verification round (final round): Check only the revised design delta for factual mismatches or concrete high/medium failure paths. "
            "Design choices explicitly marked as settled by the coordinator are closed; do not re-litigate them."
        ),
    ),
    "review": BehaviorSpec(
        name="review",
        code="B2",
        access="read",
        baseline_effort="high",
        allow_escalation=True,
        max_rounds=2,
        attach_diff=True,
        default_ephemeral=False,
        contract=(
            "Role: Adversarial logic & concurrency reviewer (read-only). Inspect the task contract, referenced context, and git diff. "
            "Report ONLY concrete HIGH or MEDIUM defects for which you can state an exact trigger sequence in this codebase (e.g., race/lock order, state corruption, shape/precision mismatch, missed call-site). "
            "Do NOT report style preferences or generic defensive caveats. Merge issues sharing one root cause. "
            "Output format:\n"
            "[FACT_MISMATCHES] claim -> actual file:line (or NONE)\n"
            "[DEFECTS] numbered `[HIGH|MEDIUM] file:line - title | trigger: ... | impact & sibling sites: ...` (or NONE)\n"
            "[UNVERIFIED] items requiring runtime/hardware access"
        ),
        followup_contract=(
            "Verification round (final round): Verify only whether previously reported defects were fixed completely without introducing new HIGH/MEDIUM regressions. "
            "Items explicitly declined with rationale by the coordinator are closed; do not re-open them or report LOW items."
        ),
    ),
    "core-implement": BehaviorSpec(
        name="core-implement",
        code="B3",
        access="write",
        baseline_effort="high",
        allow_escalation=True,
        max_rounds=3,
        attach_diff=False,
        default_ephemeral=False,
        contract=(
            "Role: Core systems implementer working inside an isolated git worktree. "
            "You may spawn your native internal subagents (e.g., terra for helper/test code, luna for test runs, concurrency <= 2) within this worktree when beneficial, "
            "but NEVER invoke external cross-platform bridges or `git commit`/`git push`. "
            f"{ANTI_DEFENSIVE_CODE_RULES}\n{APPROVAL_ESCALATION_RULES}\n"
            "Output dense machine-oriented slots only:\n"
            "[STATUS] COMPLETED | PARTIAL | FAILED | NEEDS_APPROVAL\n"
            "[CHANGED_FILES] one line per file with mechanism summary\n"
            "[VERIFICATION] exact commands executed and pass/fail counts\n"
            "[NEEDS_APPROVAL] NONE or exact blocked command + reason + impact\n"
            "[OPEN_RISKS] NONE or concrete unresolved edge cases"
        ),
        followup_contract=(
            "Follow-up implementation round: Address the coordinator's verification feedback directly in this worktree, re-run verification commands, "
            "and return the same structured `[STATUS] / [CHANGED_FILES] / [VERIFICATION] / [NEEDS_APPROVAL]` slots."
        ),
    ),
    "routine-implement": BehaviorSpec(
        name="routine-implement",
        code="B4",
        access="write",
        baseline_effort="medium",
        allow_escalation=True,
        max_rounds=2,
        attach_diff=False,
        default_ephemeral=False,
        contract=(
            "Role: Focused module & test implementer inside an isolated git worktree. Do not commit or push. "
            f"{ANTI_DEFENSIVE_CODE_RULES}\n{APPROVAL_ESCALATION_RULES}\n"
            "Return concise slots:\n"
            "[STATUS] COMPLETED | PARTIAL | FAILED | NEEDS_APPROVAL\n"
            "[CHANGED_FILES]\n[VERIFICATION]\n[NEEDS_APPROVAL] NONE or command + reason"
        ),
        followup_contract="Apply the requested fix in place, re-run tests, and return updated `[STATUS] / [CHANGED_FILES] / [VERIFICATION]` slots.",
    ),
    "batch-run": BehaviorSpec(
        name="batch-run",
        code="B6",
        access="read",
        baseline_effort="low",
        allow_escalation=False,
        max_rounds=1,
        attach_diff=False,
        default_ephemeral=True,
        contract=(
            "Role: Deterministic batch runner / extractor. Execute or extract strictly as specified without speculative redesign. "
            f"{APPROVAL_ESCALATION_RULES}\n"
            "Return concise slots:\n[STATUS]\n[RESULTS]\n[NEEDS_APPROVAL] NONE or blocked command"
        ),
        followup_contract="",
    ),
}


def get_behavior(name: str) -> BehaviorSpec:
    spec = BEHAVIORS.get(name)
    if spec is None:
        valid = ", ".join(BEHAVIORS)
        raise BridgeError(f"Unknown behavior {name!r}; expected one of: {valid}", 1)
    return spec


def resolve_effort(
    spec: BehaviorSpec,
    *,
    explicit_effort: str | None = None,
    escalate: bool = False,
    user_approved_max: bool = False,
) -> EffortTier:
    """Determine reasoning effort from behavior baseline, +1 escalation signal, and max/ultra approval gate."""
    if explicit_effort:
        if explicit_effort not in EFFORT_LADDER:
            raise BridgeError(f"Invalid effort {explicit_effort!r}; valid tiers: {', '.join(EFFORT_LADDER)}", 1)
        if not spec.allow_escalation and explicit_effort != spec.baseline_effort:
            raise BridgeError(
                f"Behavior {spec.name!r} ({spec.code}) locks effort to {spec.baseline_effort!r} and rejects {explicit_effort!r}; choose B2/B3/B4 instead",
                1,
            )
        chosen: EffortTier = explicit_effort  # type: ignore[assignment]
    elif escalate:
        if not spec.allow_escalation:
            raise BridgeError(
                f"Behavior {spec.name!r} ({spec.code}) locks effort to {spec.baseline_effort!r} and cannot escalate; choose B2/B3/B4 instead",
                1,
            )
        idx = EFFORT_LADDER.index(spec.baseline_effort)
        next_tier = EFFORT_LADDER[min(idx + 1, EFFORT_LADDER.index("xhigh"))]
        chosen = next_tier
    else:
        chosen = spec.baseline_effort

    if chosen in APPROVAL_GATED_EFFORTS and not user_approved_max:
        raise BridgeError(
            f"Effort tier {chosen!r} requires explicit user authorization; pass --user-approved-max only when the user explicitly requested or approved {chosen!r}",
            1,
        )
    return chosen
