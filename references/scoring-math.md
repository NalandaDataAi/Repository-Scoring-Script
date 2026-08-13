# Scoring Math

> **Scope:** this file specifies the **`env_fitness`** score — the classic 0-100
> class-aware hygiene grade. It is now a *secondary* signal and a hard gate, NOT the
> headline for task-mining selection. The headline `yield_capacity` (derived from the
> mined candidate inventory) is specified in `difficulty-and-anchoring.md`. `score.py`
> emits this value as both `overall_score` (unchanged, for back-compat/verify) and
> `env_fitness`.

All scores are on a **0–100** scale. `scripts/score.py` and
`scripts/aggregate_org.py` implement everything here; this is the spec they follow.

## 1. Dimension score

Each applicable dimension gets a score in 0–100 (see `dimension-catalog.md` anchors).
You may supply it three ways in the scores JSON:
- a bare number (`"B": 70`),
- `{"score": 70}`,
- `{"subs": {"B1": 8, "B2": 6}}` — 0–10 sub-scores, averaged then scaled ×10.

## 2. Class score (the per-class breakdown value)

For class *c* with weight profile `W_c` (from `class-weights.md`), over its
**applicable** dimensions only:

```
class_score_c = Σ_{d ∈ applicable(c)} (W_c[d] / ΣW_c) · dim_score[d]
```

Weights are renormalized to sum to 1, so N/A dimensions simply don't dilute the
score. An applicable dimension with no score provided is treated as **0** (no
evidence = no credit) and a warning is emitted.

## 3. Repo score

**Single-class repo** → `overall_score = class_score_c`. No bonus.

**Monorepo (≥2 classes):**

1. Let `U` = union of applicable dimensions across all detected classes.
2. For each class *c*, compute a **catalog-completed** score over `U`:
   - For `d` applicable to *c*: weight `W_c[d]`, score `dim_score[d]`.
   - For `d` in `U` but **N/A** to *c*: weight `Wdef[d]`, score **100** (credited as
     full — this is the "treat tests-in-infra as full, not 0" rule).
   - `Wdef[d]` = mean of `W_c[d]` across the classes that use `d` (a realistic
     default magnitude), computed by `score.py`.
   ```
   cc_c = Σ_{d ∈ U} (w / Σw) · score_cd
   ```
3. Size-weight by LOC (`size_loc` per class; defaults to an even split of
   `total_loc`):
   ```
   overall_base = Σ_c (size_c / Σ size) · cc_c
   ```
4. Monorepo bonus: `bonus = min(cap, per_extra · (num_classes − 1))`, defaults
   `per_extra = 2`, `cap = 5` (points). Rewards the coordination/tooling overhead of
   a well-run multi-component repo.
   ```
   overall_score = min(100, overall_base + bonus)
   ```

The per-class breakdown shows **both** `class_score` (honest quality of that
component's applicable dimensions) and `catalog_completed_score` (its contribution
to the overall). They differ because the latter credits N/A dimensions as 100.

## 4. Grade

| Grade | Range |
|---|---|
| A | ≥ 85 |
| B | 70 – 84.9 |
| C | 55 – 69.9 |
| D | 40 – 54.9 |
| F | < 40 |

## 5. Org score

`aggregate_org.py` over the per-repo `score.py` outputs:

```
org_score = Σ_r (loc_r / Σ loc) · overall_score_r        # size-weighted (headline)
```

A repo with no `total_loc` is weighted as 1. Also reported:
- **simple_mean** (unweighted) — so a few huge repos don't fully hide the small ones,
- **distribution** — min / max / median / population stdev / count,
- **class_mix** — repo count and LOC per class across the org,
- **best_repos / worst_repos** — ranked, to direct attention.

Use the size-weighted `org_score` as the headline; read it alongside the
distribution. A high mean with a low `min` and high `stdev` means the org has weak
repos hidden behind strong ones — call that out.

### 5b. Repo-count inflation & the adjusted org score

Orgs pad their apparent repo count two ways: **duplicate forks** and **demo/template
copies**. Both are low-value repos that overstate breadth. `aggregate_org.py` detects
both, reports **source vs consolidated vs substantive** repo counts, and emits an
**adjusted org score** that discounts the combined padded fraction. `org_score` is
left unadjusted — the two are reported side by side.

**Demo/template copies.** A per-repo `is_likely_demo` verdict (set in `score.py`,
see `heuristics.md` → Demo detection) combines static name/README signals
(repo_stats) with git *burst-copy* history (git_stats). Demo repos are **excluded
from the mining ranking** (`total_expected_task_yield`) — a scaffold yields ~0 real
tasks — and counted in `demo_repo_count`.

**Fork families (per-author duplicates)** — the `<author>-<component>` pattern
(e.g. `Karim-carts`, `marwen-carts`, `ewan-carts` are three copies of one `carts`
service). Detected purely by repo-name pattern:

- Strip the company namespace (up to the last `__`), split the remainder on `-`,
  take `leading = tokens[0]`, `component = rest`. A **fork family** requires **all
  three** of the following, so repos that merely share a common word are never
  over-grouped:
  1. a **distinctive** component — multi-word/long (`anomaly_detection_benchmark`,
     `metrics_jupyter_notebooks`); a bare common word (`management`, `flux`, `carts`)
     can never anchor a family, however many repos share it;
  2. **≥2 distinct AUTHOR-LIKE leads** — qualifier/empty leads (`all-flux`, bare
     `flux`, `config-management`, `devops-*`) do **not** count (see `_GENERIC_LEADS`);
     only owner-like handles (`isaac`, `khmayes`, `valentinl`) do;
  3. **a recurring owner** — at least one lead that owns **≥2 distinct components**
     across the set (a person who cloned several projects, e.g. `isaac` across two
     benchmarks). A lead tied to exactly one component is a domain qualifier, not an
     author, so isolated collisions (`config-management` vs `assessment-management`,
     `foo-user-management` vs `bar-user-management`) are **not** families.
  Distinct services that merely share an owner (e.g. `Karim-carts` vs `Karim-orders`)
  are **not** collapsed. Conservative tradeoff: a per-author family on a single common
  word (hypothetical `alice-carts`/`bob-carts`) is intentionally not flagged, since at
  scale that shape is dominated by coincidental shared English words.
- `source_repo_count` = raw repos; `consolidated_repo_count` = each fork family
  counted once + all non-duplicated repos; `redundant_repo_count = source −
  consolidated`; `redundancy_fraction = redundant / source`.

**Combined counts & penalty.** Let `padded` = the **union** of (redundant fork
copies) and (demo repos) — a repo that is both is counted once.

```
substantive_repo_count = source − |padded|
padding_fraction       = |padded| / source
adjusted_org_score     = org_score · (1 − W · padding_fraction)     # W = 0.5, clamped [0,100]
```

Report **both** scores (`org_score` unadjusted, `adjusted_org_score` after the
padding penalty) each with its grade, plus `source_repo_count` /
`consolidated_repo_count` / `substantive_repo_count`, `demo_repo_count`,
`redundant_repo_count`, and the `fork_families` + `demo_repos` lists. A large gap
means the org's repo count is padded by copy-paste forks and demo scaffolds rather
than distinct work.

## 6. Task-mining capacity & rank (for ranking, not grading)

The 0–100 quality score is deliberately **size-independent** — a small pristine repo
can score 100. When the goal is to *rank repos by how much training data they can
yield*, combine quality with a separate **volume** axis. Quality and volume stay
decoupled; their product ranks.

**Capacity** = estimated number of mineable feature+test tasks, from `git_stats.py`,
extrapolated to full history (so long-history repos aren't truncated by the
`--limit` scan window):

```
candidate_rate = confirmed_candidate_count / analyzed_commits
capacity       = candidate_rate · total_commits
```

This proxy counts atomic feature+test commits — the raw material for SWE-style tasks
— so it ignores boilerplate/generated/config LOC that inflates a raw-LOC count.

**Mining rank** (per repo) — expected good-task yield:
```
mining_rank = (overall_score / 100) · capacity
```
The quality *fraction* times the volume axis. A repo ranks high only when it is
*both* good enough (clean, low-noise tasks) *and* big enough (many tasks). No
threshold/gate is applied — every repo gets a rank.

**Org level** (`aggregate_org.py`):
- `mining_ranked` — repos ordered by `mining_rank`,
- `total_expected_task_yield` = Σ `mining_rank` — the org's expected good-task yield.

Note: for a pure ranking, any constant calibration factor inside capacity cancels
out (`rank(q·LOC) == rank(q·LOC/1000)`); the ordering depends only on the *choice* of
proxy (here, mineable commits), not on a tasks-per-unit constant. Capacity is emitted
only when the scores JSON carries `capacity_inputs` (the three `git_stats.py` fields)
or an explicit `capacity`.
