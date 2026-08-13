# Difficulty, anchoring & yield_capacity

## Why this exists
A generic engineering-quality grade is ~uncorrelated (r≈0.08) with how many tasks a
repo actually delivers. The signals that decide whether a generated task *survives* are
two, and they map onto the two production yield-killers:

| Dial | Measures | Production gate it beats |
|---|---|---|
| **Difficulty** — excision scope, logic density, context/repair burden, decomposability | how long-horizon / hard the task is | EVAL **"too easy"** rejection |
| **Test-anchor strength** — deterministic tests that pin the behavior (red→green verified), **or** acceptance criteria a deterministic verifier can be authored against | whether the task can be graded fairly and un-hackably | QC **bijection / breadth** failure |

`yield_capacity` sums the product of the two over surviving candidates, so a repo
scores high only when it can yield tasks that are *both* hard *and* anchorable.

## The math (`scripts/candidates.py`)

```
difficulty_weight(d) = band_weight[complexity] × nudge
    band_weight = {Small:1, Medium:3, Large:8}
    nudge = min(2.0, 1 + 0.5·logic_density + 0.3·context_burden + 0.4·atomic_interdependence)

anchor_strength(a) in [0,1] =
    base( red_green_verified→0.9 | has test_files→0.5
          | has acceptance_criteria→0.5   ← authorable, see below
          | none→0.1 )
    + min(0.3, 0.1·log1p(pinned))         pinned = max(assertion_count, len(acceptance_criteria))
    + 0.05·deterministic + 0.05·offline   ← observed anchors only
    + 0.1·breadth                         ← observed anchors only

candidate_yield_contribution(c) = difficulty_weight × anchor_strength
    × 0   if hack_resistance.hackable   (would be rejected at EVAL/QC)
    × 0   if screen.grounded is False   (cites code that isn't there)
    × 0.5 if not hack_resistance.probed (uncertain → half credit until proven)

yield_capacity(repo) = Σ contribution over candidates
    with the agent-proposal lanes rated over a fixed window, decayed by rank:
      contribution ×= DECAY[strategy] ** rank_within_lane   for rank < RATED_WINDOW (12)
      contribution  = 0                                     for rank >= RATED_WINDOW
      DECAY = {net_new: 0.85, agentic: 0.75}   (excision/bug_repair/feature_tree: none)
    = 0  if the env gate trips: the repo does not build, or its suite is RED repo-wide
         (an EVAL-infra dead end / a repo you'd have to repair first). Only an explicit
         false gates — a runner we failed to install, or a suite that timed out, is
         UNKNOWN, and unknown is not a failing grade.
```

### The authorable anchor
The question the dial answers is **"can this be graded deterministically?"**, not "does a
grader already exist?" Authoring a verifier is a normal step of task production, so a
net-new proposal carrying 6-12 individually-assertable acceptance criteria plus the real
harness files it would be written against rates alongside tests that exist but were never
red→green verified. Ordered by how much is actually *known*, not by how it was obtained.

Measurement still wins: the assertion bonus caps at +0.3, so an authorable anchor tops out
at **0.8** and can never reach the **0.9** red→green floor. And `deterministic`, `offline`
and `breadth` are unreachable from an authorable anchor on purpose — `excision_miner`
*derives* those from real test text, whereas a proposing miner could only assert them, and
paying for a promise is exactly how a proposal lane inflates a score.

### Why the lanes are windowed and decayed
Retrospective candidate counts are facts about a repo — there are only so many bug-fix
commits. Agent proposals are not: an LLM emits as many as you ask for. Left flat, the
headline would be a function of somebody's `--n`, two people would score the same repo
differently, and the org ranking would compare incomparable numbers. The fixed window
restores that invariance; the decay encodes that a model's twelfth idea is worse than its
first. `net_new` decays more gently than `agentic` because its candidates are grounded
against HEAD and carry N assertable criteria, while an agentic proposal carries neither.

Standing properties, pinned as tests in `tests/test_repo_quality_candidates.py`: twelve
Large net-new proposals outrank five Medium red→green excisions (net-new is the production
lane and is weighted for it); five **Large** red→green excisions outrank the net-new lane
however many proposals it emits; and `yield_capacity` is exactly the sum of the
per-candidate contributions the report prints.

The band weights, tier values, and decay factors are the **calibration surface**. v1 ships
defensible defaults; the empirical-calibration step (below) re-fits them against real
committed yield. Two honest caveats: `feature_tree_miner` does **not** populate the
authorable tier (the engine has no LLM and can't write criteria), so those candidates still
floor at 0.1 until a verifier is authored or an excision anchor is attached; and
**leak-resistance is deliberately not in this math** — it's net-new's strongest selling
point, but it answers "is the answer memorized?", a *difficulty* property, and folding it
into the anchor would make the dial uninterpretable and unfittable. It is a named knob with
no data behind it yet.

## The reward-hack guard
ImpossibleBench: frontier models reward-hack 76–93% of the time when tests are the only
anchor, and a SWE-bench audit found 68.3% of naive test-grounded samples unfair or
underspecified. So `candidate_screen.py` has an agent *try* to hack each anchored
candidate before we accept it; anything hackable contributes 0. This pushes the
too-easy / bijection failures to *selection time* instead of paying for them at EVAL/QC.

Two probe prompts, because there are two anchor kinds: one reads the candidate's existing
test files, the other reads its acceptance criteria and asks whether they could be
satisfied by stubbing, hardcoding the stated inputs, special-casing, or a criterion that
pins an output without pinning the mechanism. For net-new that probe is the **only** check
on criteria quality — there is no red→green ground truth underneath it — so it carries
more weight there than for excision, where a clean verify already proves the anchor bites.

Upstream of both is a deterministic **grounding check** (no LLM, every strategy): cited
paths must exist at HEAD, cited symbols must appear in them, and symbols a net-new proposal
claims to be *adding* must not already be declared. It runs first so no model budget is
spent on a hallucination, and it closed a live hole — a fabricated `test_files` entry used
to read as an observed anchor worth 0.5.

## The four reconstruction primitives
Candidates map to these task shapes (long-horizon-task-construction methodology):
1. **excision → rebuild** — hollow out a unit, reconstruct against its own tests (the
   `excision` strategy; golden = original impl; most contamination-safe).
2. **repo-wide migration** — a mechanical-but-broad change across many files.
3. **spec → impl** — author a spec + verifier for a net-new capability. This is the
   `net_new` strategy's primitive and its primary source; also where a `feature_tree` /
   `agentic` feature lands once a verifier is written for it.
4. **chained multi-bug** — several coupled defects (from `bug_repair` clusters).

## Empirical calibration (turns the score into a predictor)
1. Recover the **slug → source-repo** mapping (each delivered `deepswe-private/tasks/
   <slug>/` task.toml / metadata, or the generation manifest) → full repo×delivered table.
2. Pull **actual committed yield per repo** from Mongo `code_data`
   (`gate_events` funnel + `task_snapshots.is_committed`, mirrored to Snowflake) or
   Datadog `synthgen.tasks.committed` (recompute per run via `gdm-pipeline --status`).
3. Fit the `difficulty_weight` / `anchor_strength` coefficients, the authorable tier, and
   the per-lane decay factors so `yield_capacity` tracks committed yield — the thing the
   old grade failed to do. Back-test targets:
   - the new ranking must put known high-deliverers (e.g. harvest-moon, fieldandstream)
     above known low-deliverers (e.g. brightback-src, config-management); and
   - net-new-heavy repos must not *displace* those known high-deliverers. The authorable
     tier and the 0.85 decay are the two knobs to move if they do, and the ranking tests
     in `tests/test_repo_quality_candidates.py` are the guardrail while moving them.
4. Once net-new tasks have shipped, check whether leak-resistance actually predicts
   committed yield before giving it a coefficient. It is currently unmodelled on purpose.
