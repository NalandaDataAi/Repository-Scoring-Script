#!/usr/bin/env python3
"""
candidates.py — the unifying task-candidate record shared by every miner.

The repo-quality-score skill no longer produces only a scalar grade; its primary
output is an inventory of concrete *task candidates* mined from a repo, each with
its source commit(s), difficulty signals, test-anchor strength, and a one-line
rationale. Five miners feed this inventory:

    feature_tree  — large / non-decomposable multi-commit features (feature_tree lib)
    excision      — self-contained units with strong native tests (red->green verified)
    agentic       — nuanced task specs proposed by a code-diving agent
    bug_repair    — real bug-fix commits (ideally with a regression test added)
    net_new       — capabilities the repo does NOT have yet, proposed on top of HEAD

The first four are retrospective: every candidate is recovered from a commit or
from code already present. `net_new` is the exception and the reason `TestAnchor`
grew an *authorable* half — a repo's task yield is not bounded by its own history,
and a proposal whose solution exists nowhere is the most leak-resistant task
shape there is.

Every miner emits the SAME `Candidate` shape so the scorer, screener, and report
can treat them uniformly. This module is stdlib-only (dataclasses + hashlib) and
imports nothing else in the skill, so any script can depend on it freely.

The two difficulty *dials* (from the long-horizon task-construction methodology)
are surfaced on every candidate:
  - excision scope  -> output-token band  (how much code the agent must produce)
  - test density + interdependence -> pass-rate band (how hard it is to satisfy)
`difficulty_weight()` and `anchor_strength()` turn those dials into the two
factors the repo-level `yield_capacity` is summed from.
"""
from __future__ import annotations

import dataclasses
import hashlib
from dataclasses import dataclass, field
from math import log1p

STRATEGIES = ("feature_tree", "excision", "agentic", "bug_repair", "net_new")
COMPLEXITY_BANDS = ("Small", "Medium", "Large")

# Band weights: a Large / long-horizon candidate is worth far more than a Small
# one. Chosen to echo the field yield heuristic (roughly F~1, D 3-4, B/C 6-8) and
# the design intent that long-horizon tasks dominate the score. Tunable; the
# empirical-calibration step re-fits these against real committed yield.
_BAND_WEIGHT = {"Small": 1.0, "Medium": 3.0, "Large": 8.0}

# LOC thresholds for the band. Shared so a miner that only knows an estimated size
# lands in the same band as one that measured a real unit — never let a model
# self-report the band, it always says "Large".
_BAND_LOC = ((40, "Small"), (200, "Medium"))

# A net-new proposal is only an anchor if it pins enough distinct behaviors that a
# verifier written against it can't be satisfied by a stub.
_MIN_AUTHORABLE_CRITERIA = 6


def band_for(loc: int) -> str:
    """Complexity band from a line count."""
    for limit, band in _BAND_LOC:
        if loc < limit:
            return band
    return "Large"


@dataclass
class DifficultySignals:
    """Intrinsic difficulty of reproducing the change, reusing feature_tree's
    agent-profile signals where a miner can supply them (see
    feature_tree/classify/stats.py). All fields optional so cheap miners can
    fill only what they measure."""
    complexity: str = "Small"          # Small | Medium | Large
    agent_score: float = 0.0           # feature_tree effective-LOC score (absolute)
    logic_density: float = 0.0         # dense new logic / true_loc  (0..1)
    context_burden: float = 0.0        # code that must be read first / true_loc (0..1) ~ repair cost
    atomic_interdependence: float = 0.0  # non-decomposable / can't-checkpoint (0..1)
    n_subsystems: int = 0              # cross-module spread
    true_loc: int = 0                  # collapsed real size of the change
    excision_scope_loc: int = 0        # lines the agent must (re)write  -> token band
    est_tokens: int = 0
    est_steps: int = 0


@dataclass
class TestAnchor:
    """The deterministic-validation half — the QC-bijection signal nothing scored
    before. Two kinds of evidence live here and they must not be confused.

    OBSERVED (measured against tests that exist): `test_files`, `assertion_count`,
    `deterministic`, `offline`, `red_green_verified`, `breadth`. `breadth` is how
    completely the tests pin the required behavior (0..1); `red_green_verified`
    means an excision miner actually watched the tests fail without the impl and
    pass with it — the strongest anchor there is, because it's ground truth.

    AUTHORABLE (the verifier doesn't exist yet, but can be written): a net-new task
    has no tests by definition, so it carries `acceptance_criteria` — individually
    assertable statements — plus the real `harness_files` at HEAD a verifier would
    be written against. `harness_files` is what keeps "authorable" falsifiable
    instead of prose: the screener checks those paths exist.

    Never put an aspirational path in `test_files`. A miner writing
    "tests/test_my_new_feature.py" there would claim an observed anchor it doesn't
    have, and the reward-hack probe would be sent to read a file that isn't there."""
    test_files: list[str] = field(default_factory=list)
    assertion_count: int = 0
    deterministic: bool = False
    offline: bool = False
    red_green_verified: bool = False
    breadth: float = 0.0
    acceptance_criteria: list[str] = field(default_factory=list)
    harness_files: list[str] = field(default_factory=list)


@dataclass
class HackResistance:
    """Result of the reward-hack pre-screen (ImpossibleBench guard). `probed`
    False means the candidate was never screened (treat as unverified, not safe)."""
    probed: bool = False
    hackable: bool = False
    note: str = ""


@dataclass
class Locus:
    files: list[str] = field(default_factory=list)
    symbols: list[str] = field(default_factory=list)
    subsystems: list[str] = field(default_factory=list)


@dataclass
class Candidate:
    strategy: str
    source_commit_shas: list[str] = field(default_factory=list)
    locus: Locus = field(default_factory=Locus)
    difficulty: DifficultySignals = field(default_factory=DifficultySignals)
    test_anchor: TestAnchor = field(default_factory=TestAnchor)
    hack_resistance: HackResistance = field(default_factory=HackResistance)
    why_interesting: str = ""
    provenance: dict = field(default_factory=dict)  # {repo, head_sha, mined_from}
    candidate_id: str = ""

    def __post_init__(self) -> None:
        if self.strategy not in STRATEGIES:
            raise ValueError(f"unknown strategy {self.strategy!r}; use one of {STRATEGIES}")
        if self.difficulty.complexity not in COMPLEXITY_BANDS:
            raise ValueError(f"unknown complexity {self.difficulty.complexity!r}")
        if not self.candidate_id:
            self.candidate_id = make_candidate_id(
                self.strategy, self.source_commit_shas, self.locus.files
            )

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


def sub_block(dc, d: dict | None):
    """Build one schema dataclass from a possibly-partial dict, ignoring unknown
    keys. Inventories outlive the schema in both directions — an older payload is
    missing fields, a newer one carries fields this code has never heard of — and
    neither should take down a whole merge."""
    fields = dc.__dataclass_fields__
    return dc(**{k: v for k, v in (d or {}).items() if k in fields})


def from_dict(d: dict) -> "Candidate":
    """Rebuild a Candidate from a `to_dict()` payload (miner output / inventory
    JSON) so consumers can reuse the weight/anchor/contribution helpers without
    re-deriving the schema. Tolerant of missing and unknown sub-block keys."""
    return Candidate(
        strategy=d["strategy"],
        source_commit_shas=list(d.get("source_commit_shas", [])),
        locus=sub_block(Locus, d.get("locus")),
        difficulty=sub_block(DifficultySignals, d.get("difficulty")),
        test_anchor=sub_block(TestAnchor, d.get("test_anchor")),
        hack_resistance=sub_block(HackResistance, d.get("hack_resistance")),
        why_interesting=d.get("why_interesting", ""),
        provenance=dict(d.get("provenance", {})),
        candidate_id=d.get("candidate_id", ""),
    )


def make_candidate_id(strategy: str, shas: list[str], files: list[str]) -> str:
    """Deterministic id from content (no randomness — keeps runs reproducible and
    lets the same candidate de-dup across miners). sha1 is used only as a content
    fingerprint, never for security."""
    payload = "|".join([
        strategy,
        ",".join(sorted(shas)),
        ",".join(sorted(files)),
    ])
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]
    return f"{strategy}:{digest}"


def difficulty_weight(d: DifficultySignals) -> float:
    """Dial 1 -> a scalar. Band weight, nudged up when the change is dense new
    logic, high-context, and non-decomposable (the traits that make a task
    long-horizon rather than a one-liner). Bounded so no single signal dominates."""
    base = _BAND_WEIGHT.get(d.complexity, 1.0)
    nudge = 1.0 + 0.5 * d.logic_density + 0.3 * d.context_burden + 0.4 * d.atomic_interdependence
    nudge = min(nudge, 2.0)
    return round(base * nudge, 3)


def anchor_strength(a: TestAnchor) -> float:
    """Dial 2 -> a scalar in [0, 1]. A candidate that can't be graded deterministically
    won't survive the QC-bijection gate no matter how interesting, so this multiplies
    the difficulty weight in yield_capacity.

    The question is "can this be graded fairly?", not "does a grader already exist?"
    Authoring a verifier is a normal step of task production, so acceptance criteria a
    verifier can be written against rate alongside tests that exist but were never
    red->green verified. The tiers stay ordered by how much is actually *known*:

        0.9  red->green verified   — measured; the tests were watched to fail and pass
        0.5  tests exist           — present, but nobody confirmed they pin the behavior
        0.5  acceptance criteria   — verifier authorable against a real harness
        0.1  nothing

    A confirmed red->green excision is still strictly the strongest anchor: the
    assertion bonus caps at +0.3, so an authorable anchor tops out at 0.8 and can
    never reach the 0.9 red->green floor.

    `deterministic`, `offline` and `breadth` are deliberately NOT reachable from an
    authorable anchor — those are derived from real test text (see excision_miner),
    and a miner that merely asserts them would be paid for a promise. That, not a
    lower tier, is what keeps a proposal lane from inflating the score."""
    if a.red_green_verified:
        base = 0.9
    elif a.test_files or a.acceptance_criteria:
        base = 0.5
    else:
        base = 0.1
    # Both are counts of distinct behaviors the verifier pins: assertions that exist,
    # or criteria it will be written from. Log-damped, capped at +0.3.
    pinned = max(max(a.assertion_count, 0), len(a.acceptance_criteria))
    assertion_bonus = min(0.3, 0.1 * log1p(pinned))
    quality = 0.05 * (a.deterministic + a.offline)  # each worth +0.05
    breadth_bonus = 0.1 * max(0.0, min(1.0, a.breadth))
    return round(min(1.0, base + assertion_bonus + quality + breadth_bonus), 3)


def has_observed_anchor(a: TestAnchor) -> bool:
    """Tests exist today that touch this candidate."""
    return bool(a.test_files) or a.red_green_verified


def has_authorable_anchor(a: TestAnchor) -> bool:
    """No tests yet, but enough assertable criteria to write a verifier from."""
    return len(a.acceptance_criteria) >= _MIN_AUTHORABLE_CRITERIA


def is_shippable(row: dict) -> bool:
    """Can this candidate go to task generation as-is?

    Takes the inventory row (a `to_dict()` payload plus the screener's `screen`
    block) rather than a Candidate, because the answer depends on screening results
    that aren't part of the candidate schema. Defined here, once, because the
    screener and the inventory report both report a "shippable" count and two
    definitions of it meant the ranking sheet got whichever script ran last.

    An authorable anchor counts only once grounding has actually been checked — an
    unscreened net-new proposal is an unverified claim, not a shippable task."""
    a = sub_block(TestAnchor, row.get("test_anchor"))
    hr = sub_block(HackResistance, row.get("hack_resistance"))
    screen = row.get("screen") or {}
    if hr.probed and hr.hackable:
        return False
    if screen.get("too_easy") or screen.get("grounded") is False:
        return False
    if has_observed_anchor(a):
        return True
    return has_authorable_anchor(a) and screen.get("grounded") is True


def candidate_yield_contribution(c: Candidate) -> float:
    """Per-candidate contribution to repo yield_capacity: difficulty × anchor.
    A hackable candidate contributes 0 (it would be rejected at EVAL/QC), and an
    unprobed candidate is discounted (uncertain), never treated as clean."""
    if c.hack_resistance.probed and c.hack_resistance.hackable:
        return 0.0
    contribution = difficulty_weight(c.difficulty) * anchor_strength(c.test_anchor)
    if not c.hack_resistance.probed:
        contribution *= 0.5  # unscreened -> half credit until proven non-hackable
    return round(contribution, 3)
