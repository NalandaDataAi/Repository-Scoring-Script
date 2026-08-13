# Candidate strategies & the shared schema

Every miner emits the same `Candidate` record (`scripts/candidates.py`) so the
screener, `yield_capacity` math, and report treat all strategies uniformly.

## The `Candidate` schema

```jsonc
{
  "candidate_id": "<strategy>:<sha1[:12]>",   // deterministic from strategy+shas+files
  "strategy": "feature_tree | excision | agentic | bug_repair | net_new",
  "source_commit_shas": ["…"],                // real, git-verifiable; EMPTY for net_new
                                              // (no source commit is the definition —
                                              // so net_new ids fold in the title, or two
                                              // proposals over one module would collide)
  "locus": {"files": [], "symbols": [], "subsystems": []},
  "difficulty": {
    "complexity": "Small | Medium | Large",
    "agent_score": 0.0,            // feature_tree effective-LOC (absolute) when available
    "logic_density": 0.0,          // dense new logic / true_loc      (0..1)
    "context_burden": 0.0,         // code that must be read first / true_loc (0..1) ~ repair cost
    "atomic_interdependence": 0.0, // non-decomposable / can't-checkpoint     (0..1)
    "n_subsystems": 0,
    "true_loc": 0,
    "excision_scope_loc": 0,       // lines the agent must (re)write -> token band
    "est_tokens": 0, "est_steps": 0
  },
  "test_anchor": {
    // --- OBSERVED: measured against tests that exist. Never put an aspirational
    //     path in test_files — it would claim an anchor the candidate doesn't have,
    //     and the reward-hack probe would be sent to read a file that isn't there.
    "test_files": [], "assertion_count": 0,
    "deterministic": false, "offline": false,
    "red_green_verified": false,   // excision confirmed tests fail w/o impl, pass with it
    "breadth": 0.0,                // how completely the tests pin the behavior (0..1)
    // --- AUTHORABLE: no verifier yet, but one can be written. net_new only.
    "acceptance_criteria": [],     // individually assertable statements (6-12)
    "harness_files": []            // REAL existing fixtures/helpers it'd be written against
  },
  "hack_resistance": {"probed": false, "hackable": false, "note": ""},
  "why_interesting": "one line",
  "provenance": {"repo": "…", "head_sha": "…",
                 "mined_from": "history|HEAD|agentic|net_new@HEAD"}
                 // net_new also carries: test_command, absent_evidence, hack_risk,
                 // new_symbols (checked to NOT already exist at HEAD), domain_fit
}
```

Helpers (reuse them, don't re-derive): `difficulty_weight()`, `anchor_strength()`,
`candidate_yield_contribution()`, `band_for()`, `is_shippable()`, `from_dict()`,
`sub_block()`. See `difficulty-and-anchoring.md`. `is_shippable()` in particular lives in
one place on purpose — the screener and the report used to define it separately, and the
ranking sheet got whichever ran last.

## feature_tree — long-horizon features
`feature_tree_miner.py` runs the `feature_tree` engine (recovers multi-commit features
from history, scores each with the agent-difficulty profile) and keeps the leaves that
make good long-horizon tasks: **Large always; Medium only if `logic_density ≥ 0.5` or
`atomic_interdependence ≥ 0.5`; Small never.** Difficulty dials come straight from the
engine's `stats`. `test_anchor` is intentionally empty — a replayed feature needs a
verifier authored (or an excision anchor found) before it's shippable, so
`anchor_strength` is low until then. Note this lane does **not** populate the authorable
tier either: the engine has no LLM and so no way to write acceptance criteria, which means
these candidates still floor at the weakest anchor. Build live (needs the scientific stack
+ keys) or consume a pre-built tree via `--tree-json`.

## excision — test-anchored, red→green verified
`excision_miner.py` finds self-contained units (function/method/class) with strong
native tests, in two depths:
- **Static nominate (all units):** one **tree-sitter** engine (`tree_sitter_language_pack`)
  handles every language uniformly — Python, JS/TS/TSX, Go, Ruby, Java, Rust, C and C++ —
  behind the same `Candidate` schema (a language is a table row, not new code). Maps each
  unit to the test file(s) referencing it,
  counts `assert`s, sets `deterministic`/`offline` conservatively, bands by unit LOC.
- **True verify (top-N):** confirm the nominee's own mapped test(s) are **green** as-is
  (cached per test command — tests that are already failing can't anchor anything), then
  strip the body (keep signature+docstring) and re-run — must go **red**. Sets
  `red_green_verified=true`. This is the highest-fidelity candidate (golden = original
  impl, contamination-safe).

  All of it happens in a throwaway `git worktree` checkout of HEAD, so **the user's
  working tree is never written to**. An earlier version edited the real source file and
  restored it in a `finally`, which held right up until the process was killed or the
  harness timed out — and it ran by default. Dep dirs (node_modules, .venv, …) are
  symlinked into the worktree so a virgin checkout can still run the suite. If the
  worktree can't be created, verification is skipped and says so; it never falls back to
  mutating the real tree.

- **Repo testability probe (once per run):** the repo's own suite, run **repo-wide** in
  the same worktree, emitted as `env_probe` for `inventory_report.py --env-fitness`. This
  is the skill's only measured evidence for the buildable/testable hard gate, which before
  this had no producer and so silently never fired.

  Kept separate from the per-nominee check on purpose. The gate's claim is about the whole
  repo and its consequence is total (`yield_capacity` → 0), so it must not be inferred
  from one nominee's mapped test file — one flaky or pre-existing failure there would wipe
  out an otherwise good repo. `green_at_head` is therefore tri-state:

  | outcome | `green_at_head` | gates? |
  |---|---|---|
  | suite ran and passed | `true` | no — repo is testable |
  | suite ran and **failed** | `false` | **yes** — needs repair before mining, and its anchors can't be trusted meanwhile |
  | runner absent (deps not installed) | `null` | no — that's our harness, not the repo |
  | suite timed out | `null` | no — inconclusive; recorded in `notes` |
  | no tests collected (pytest rc 5) | `null` | no — nothing to repair; an untested repo just can't anchor anything, which the candidates already reflect |

  Every language **present in the repo** is probed before answering — an absent Python
  runner must not report unknown when Go would have run fine — and the verdicts rank
  green > red > unknown, with the losers named in the note so a mixed repo isn't
  flattened to its best case. Only languages actually present are tried: `--langs`
  defaults to all nine, and firing all nine runners at a one-language repo made the
  unrelated runners' "nothing configured" exit codes read as a red suite. Note the
  no-tests exit code is only distinguishable for pytest (and `go test`, which exits 0);
  the JS and Ruby runners don't separate it from a failure, so an untested repo there
  still reads as red — a known gap.

  `--env-fitness` is **repeatable, and normally passed twice**, because no single file
  carries the whole gate: this `env_probe` is the only measured buildable/testable
  evidence, and `score.py`'s bundle — which has neither — supplies the 0-100
  `env_fitness` number. While the flag took a single path, the documented workflow fed
  it the bundle alone, so the gate had no producer and never fired.

  An explicit `buildable`/`testable` in any `--env-fitness` input always overrides the
  probe. When the gate does fire, `env_gate_reason` / `suite_red_at_head` say which
  condition tripped it, so the output reads as *repair this repo* rather than a bare 0.

## agentic — nuanced ideas an agent finds
`agentic_miner.py` spawns one headless `claude -p` per repo (Read/Grep/Glob/Bash),
asking for the top-N nuanced, multi-file, long-horizon task specs grounded in real
files/commits it inspects. Returns strict JSON mapped into the schema. Works where
commit hygiene is poor (not commit-bound) and finds what feature-tree misses.

## bug_repair — real bugs, ideally with a regression test
`git_stats.py` classifies bug-fix/regression/revert commits (Class D). A fix that adds
a regression test in the same commit ships with its own verifier (`has_regression_test`).
`repair_complexity` is a bounded proxy from impl breadth × directory spread × churn.
Also emits the full-history Class A/B/C-pre feature/test commit classification that
seeds the other miners.

## net_new — capabilities the repo does not have yet
`net_new_miner.py` spawns one headless `claude -p` per repo and asks: given this codebase,
what would a competent maintainer build next that is genuinely hard? Nothing it returns
exists in the repo or its history, which makes this the most **leak-resistant** lane —
there is no upstream commit, and no training set, containing the answer.

**HEAD-only is enforced, not requested.** Three layers:
1. The agent gets `Read Grep Glob` and **not `Bash`**, so it cannot run `git log` at all.
   The argv is built by a pure function so a test can assert the absence of Bash.
2. The prompt forbids reading `.git`, changelogs, release notes and roadmap files, and
   requires the agent to report what it grepped for to convince itself the capability is
   absent (`absent_evidence`).
3. `candidate_screen.py` then checks mechanically that the cited extension points exist at
   HEAD and that the symbols the agent claims to be *adding* do not.

A proposal must modify ≥3 existing files across ≥2 subsystems and contain a real design
choice (data structure, invariant, partial-failure semantics, migration, ordering,
concurrency). The prompt carries an explicit **disqualifier list** — a CLI flag, logging,
a cache, retries, type annotations, docs, a thin wrapper, a rename, a dep bump — because
those are what a model reaches for by default.

It emits 6-12 **acceptance criteria** in place of test files, each one observable claim a
single test function could assert, plus the real `harness_files` a verifier would be
written against. Two things are deliberately **not** taken from the model: `complexity` is
banded from `est_loc` (every model claims "Large"), and the nudge dials are left at zero
rather than self-reported — plausible-looking values there inflate `difficulty_weight` ~75%
off four free-text numbers. One gameable scalar, banded deterministically, beats four.

Such a candidate is never `is_shippable` until grounding has been checked, since until then
its claims are unverified; and its verifier still has to be authored, which the inventory
reports as `net_new_needs_verifier` rather than hiding.

## Pre-screen (candidate_screen.py)
- **Grounding check** (deterministic, no LLM, **every** strategy, runs first): cited paths
  must exist at HEAD, cited symbols must appear in them, and `provenance.new_symbols` must
  *not* already be declared. Ungrounded → contribution forced to 0, and never probed, so no
  model budget is spent on a hallucination. Model-supplied paths are untrusted input being
  read off disk, so they're confined to the repo — absolute paths and `..` traversal are
  refused, not normalized — and symbol names go through `re.escape`. `--check-history`
  additionally pickaxes history for claimed-new symbols (slow, opt-in, recorded as a note
  rather than a drop, since a name collision is weaker evidence than a path that lies).
- **Reward-hack probe** (top-N per anchor kind): an agent tries to satisfy the anchor
  without implementing the behavior — if it can, `hack_resistance.hackable=true`. Two
  prompts: one reads existing test files, the other reads acceptance criteria. Unprobed
  candidates stay `probed=false` (discounted, never assumed clean). The pools are separate
  so a pile of test-anchored excisions can't crowd every net-new proposal out of the budget.
- **Too-easy** heuristic: Small + tiny `excision_scope_loc` + weak anchor → `too_easy`.
- **Bijection/breadth** notes: strong when red→green with many assertions; flags
  candidates that still need a verifier authored.
- `--drop-ungrounded` / `--drop-hackable` / `--drop-too-easy` move candidates to a
  `dropped` list. `inventory_report.py` reads `screened` only — it used to re-harvest
  `dropped`, which silently undid the flags.
