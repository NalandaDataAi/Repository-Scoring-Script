---
name: repo-quality-score
description: >-
  Mine a repository for high-value coding-task candidates and score its task-yield
  capacity. PRIMARY output is a ranked candidate inventory — long-horizon, nuanced,
  and genuinely difficult tasks that make coding models better — surfaced by five
  miners: net-new seeding (an agent reads HEAD only and proposes hard capabilities the
  repo does NOT have yet, the most leak-resistant task shape since the solution exists
  nowhere), feature-tree difficulty mining (large, non-decomposable multi-commit
  features), test-anchored excision (self-contained units with strong native tests,
  red→green verified), agentic mining (an agent dives code + full history for
  nuanced task ideas), and bug/repair mining (real bug-fix commits, ideally with a
  regression test). Each candidate carries its source commit(s), difficulty dials
  (logic density, context/repair burden, decomposability, excision scope), test-anchor
  strength — either observed tests or acceptance criteria a verifier can be authored
  against — and a why-interesting rationale. A grounding check (cited paths/symbols must
  exist at HEAD; claimed-new symbols must not) plus a reward-hack + too-easy pre-screen
  drops candidates that would fail EVAL/QC. The repo's headline `yield_capacity` is
  DERIVED from the surviving candidates (difficulty × anchor strength), because generic
  engineering-quality grades turned out ~uncorrelated with actual delivered task yield.
  The classic 0-100 class-aware hygiene score is retained as `env_fitness` — a secondary
  signal and a HARD GATE (an unbuildable/untestable repo yields nothing). This is heavy,
  internal tooling: it clones, builds, runs tests, and calls LLMs on trusted infra (best
  run inside the unified_synth_pipeline checkout, which supplies the feature_tree engine).
  Use when the user wants to find good tasks in a repo, rank repos by how many good tasks
  they can yield, decide where to spend generation budget, or quality-audit a codebase.
  Do NOT use for casual repo exploration ("what does this do?") or single-PR review.
argument-hint: <repo-path> [--out <path>] [--fast]
allowed-tools:
  - Bash
  - Read
  - Write
  - Grep
  - Agent
---

# Repo Quality Score — task-candidate mining & yield capacity

The question this skill answers is **"how many great coding tasks can we mine from
this repo, and what are they?"** — not "how clean is the code." We learned the hard
way that a generic class-aware engineering grade is **~uncorrelated (r≈0.08) with the
number of tasks a repo actually delivers**: high-graded repos underdelivered and
low-graded repos overdelivered. The reason is mechanical — the grade rewarded
*mineable multi-commit features*, but the signals that decide whether a generated
task survives are **difficulty** ("too easy" is the #2 EVAL rejection) and
**deterministic test-anchoring** (bijection/breadth is the top QC failure). So this
skill mines candidates directly along those two axes and derives the score from them.

## What it produces

1. **`candidate_inventory.md` / `.json`** — the primary artifact. A ranked list of
   task candidates, each with: strategy, source commit SHA(s), locus (files/symbols/
   subsystems), difficulty dials, test-anchor strength, hack-resistance, and a
   one-line why-interesting. This is what tells generation *where* to point.
2. **`yield_capacity`** — the headline number: Σ over surviving candidates of
   `difficulty_weight × anchor_strength`, times 0 for a probed-hackable or ungrounded
   candidate and times 0.5 for one that was never probed. Replaces the old grade for
   selection. The two agent-proposal lanes (`net_new`, `agentic`) are additionally
   rated over a **fixed top-12 window with rank-decay**, so the number describes the
   repo rather than whoever chose `--n`.
3. **`env_fitness`** — the classic 0-100 class-aware hygiene score (tests, cleanliness,
   architecture, deps, docs, CI, security, history + specialist dims). Kept as a
   *secondary* signal and, crucially, a **hard gate**: if the repo isn't buildable /
   testable it's an EVAL-infra dead end and `yield_capacity` is forced to 0. A repo whose
   suite is red at HEAD has to be *repaired* before it can be mined, so that gates — but
   the gate fires only on an explicit `false`. "We couldn't find out" (runner absent,
   suite timed out) is reported as unknown, never as a failing grade, because that's our
   harness's problem and not the repo's. `excision_miner.py` supplies the evidence via
   `env_probe`, from a **repo-wide** suite run — deliberately not from one candidate's
   mapped tests, since the gate's consequence is total. When it fires,
   `env_gate_reason` / `suite_red_at_head` say which condition tripped it.
4. **`spreadsheet_row`** — the columns the ranking sheet should carry (candidate counts
   by strategy, red→green-verified count, yield_capacity, `net_new_count` /
   `net_new_capacity` / `net_new_needs_verifier`, ungrounded count, env_fitness,
   top summaries).

## The five miners (strategies)

Each writes the shared `Candidate` schema (`scripts/candidates.py`). See
`references/candidate-strategies.md` for the full schema and per-miner detail.

| Miner | Strategy | What it surfaces |
|---|---|---|
| `feature_tree_miner.py` | `feature_tree` | Large / dense-logic / non-decomposable multi-commit **features** — long-horizon tasks. Reuses the `feature_tree` engine (from unified_synth_pipeline); consumes its agent-difficulty signals. |
| `excision_miner.py` | `excision` | Self-contained units (fn/method/class) with strong native tests. **Red→green verified**: strip the body, tests must fail, restore, tests must pass. Highest-fidelity, contamination-safe (golden = original impl). |
| `agentic_miner.py` | `agentic` | An agent (`claude -p`) dives code + full history and proposes nuanced/interesting task specs metrics miss. Grounded in real files/commits. |
| `git_stats.py` | `bug_repair` | Real bug-fix / regression / revert commits (Class D), ideally with a regression test added in the same commit (a ready-made verifier). Also emits the full-history feature/test commit classification. |
| `net_new_miner.py` | `net_new` | Hard capabilities the repo **does not have yet**, proposed on top of HEAD. Reads HEAD only — granted `Read Grep Glob` and **not `Bash`**, so it cannot consult history — which is what makes the proposal net-new rather than a replay, and the most leak-resistant lane (the solution exists nowhere, including in a training set). Carries 6-12 **acceptance criteria** instead of test files; a verifier is authored from them downstream. |

The first four lanes are retrospective — each recovers a task from a commit or from code
already at HEAD, which caps a repo at whatever its history happens to contain. `net_new`
exists because that's the wrong bound: a well-architected repo with a working harness
supports many hard tasks nobody got around to building.

Then `candidate_screen.py` runs, in order:
1. a **grounding check** (deterministic, no LLM, every strategy) — cited paths must exist
   at HEAD, cited symbols must appear in them, and symbols a net-new proposal claims to
   be *adding* must not already be declared. An ungrounded candidate contributes 0 and is
   never probed, so no model budget is spent on a hallucination. Model-supplied paths are
   confined to the repo: absolute paths and `..` traversal are refused, never normalized.
2. a **reward-hack probe** (ImpossibleBench guard) with two prompts — one reads the
   candidate's existing test files, the other reads its acceptance criteria and asks
   whether they could be satisfied without implementing the feature. For net-new this
   probe is the *only* check on criteria quality, since there is no red→green ground
   truth to fall back on, so it matters more there than for excision.
3. a **too-easy** heuristic (no LLM).

`inventory_report.py` merges everything and computes `yield_capacity`.

## Operating mode — heavy, executes, on trusted infra

This is **internal tooling**, not the old vendor-blind static scorer. It **clones,
builds, runs tests, and calls LLMs**. Run it on trusted infra (Modal / a devbox),
ideally **inside the `unified_synth_pipeline` checkout** so:
- `feature_tree` is importable (`pip install -e ".[feature]"`; needs the scientific
  stack — numpy/scipy/scikit-learn/igraph/leidenalg — and, for LLM summaries/neural
  embeddings, keys), and
- the repo's own test environment is available for excision red→green verification.

**Secrets come from the environment only** — never pass an API key on argv, never log
or persist one. `feature_tree` and `claude -p` read their keys from the env (on Modal,
the `gdm_keys` secret). If a heavy dependency is missing, each miner degrades cleanly
(feature_tree → use `--tree-json` a pre-built tree; excision → nominate-only, no
red→green; agentic/screen → empty result with a note) rather than crashing.

Full history is mined **generation-side**, which is legal (permissioned, local); only
the *delivered* task environment must build from the anonymized HEAD ("replay-at-HEAD").
So `git_stats.py` scans the **full history by default** (`--limit 0`).

## Output policy — the inventory is the point, surface it

Unlike the old vendor mode, the candidate inventory and `yield_capacity` **are** the
deliverable — print the `spreadsheet_row` and the inventory paths. Sealing
(`seal.py`/`score.py --report`) remains available for provenance/tamper-evidence of the
`env_fitness` bundle when a chain-of-custody is wanted, but it is no longer a secrecy
mechanism.

## Workflow — single repo

Run from `scripts/` (or add it to `PATH`). Given a clone at `$REPO`:

```bash
mkdir -p mine
# 1. bug/repair candidates + full-history feature/test commit classification
python git_stats.py "$REPO" > mine/git_stats.json
# 2. test-anchored excision (red→green verifies the top-N; needs the repo's test env)
python excision_miner.py "$REPO" --verify-top 8 --out mine/excision.json
# 3. long-horizon features (build live inside the pipeline venv, or pass a pre-built tree)
python feature_tree_miner.py "$REPO" --run-llm --out mine/feature_tree.json
#    (offline/no scientific stack: python feature_tree_miner.py --tree-json <tree.json> --out mine/feature_tree.json)
# 4. nuanced/interesting task ideas from an agent diving the repo
python agentic_miner.py "$REPO" --n 8 --out mine/agentic.json
# 5. net-new features proposed on top of HEAD (leak-resistant; reads HEAD only, no history)
python net_new_miner.py "$REPO" --n 8 --out mine/net_new.json

# 6. merge into one inventory
python inventory_report.py --input-dir mine --repo "$(basename "$REPO")" \
    --out out/candidate_inventory.json --report out/candidate_inventory.md
# 7. pre-screen (grounding + reward-hack probe + too-easy) on the merged candidates
python candidate_screen.py "$REPO" --candidates out/candidate_inventory.json \
    --drop-ungrounded --out out/screened.json
# 8. (optional) the classic 0-100 hygiene number, if you want env_fitness reported
python repo_stats.py "$REPO" > mine/rs.json
python classify_repo.py mine/rs.json --git-stats mine/git_stats.json
#    assemble scores.json (see score.py docstring), then:
python score.py scores.json --report out/env_fitness.json --evidence mine/rs.json --evidence mine/git_stats.json
# 9. final inventory + yield_capacity (screened candidates + the env hard gate)
#    --env-fitness is repeatable and normally passed twice, because no single file
#    carries the whole gate: mine/excision.json's env_probe is the skill's ONLY measured
#    buildable/testable evidence (step 8's score.py bundle has neither and so cannot
#    gate anything), while the bundle supplies the 0-100 env_fitness number. Drop the
#    second --env-fitness if you skipped step 8; never drop the first.
python inventory_report.py --input out/screened.json \
    --env-fitness mine/excision.json --env-fitness out/env_fitness.json \
    --repo "$(basename "$REPO")" --out out/candidate_inventory.json \
    --report out/candidate_inventory.md
```

Report the `spreadsheet_row` and the paths to `out/candidate_inventory.{md,json}`.

Note on `--n`: raising it on the `net_new` / `agentic` miners surfaces more candidates in
the inventory but does **not** raise `yield_capacity` — those lanes are rated over a fixed
top-12 window with rank-decay precisely so the headline can't be moved by the invocation.

`--fast` triage: skip the heavy miners and run only `git_stats.py --limit 200` +
`repo_stats.py`/`score.py` for a cheap pre-filter over a large org before committing
the heavy pass to the survivors. Both agent lanes (`net_new`, `agentic`) are skipped in
fast mode — they cost a model call each.

## Workflow — organization (many repos)

Fan out with the **Agent** tool, one subagent per repo running the single-repo
workflow (precedent: one `claude -p` per repo scales to hundreds). Collect each repo's
`spreadsheet_row`; rank by `yield_capacity` (hard-gated to 0 for unbuildable/untestable
repos). This is the ranking that decides where generation budget goes.

## Reference files (read before mining)

- `references/candidate-strategies.md` — the shared `Candidate` schema + each miner in detail.
- `references/difficulty-and-anchoring.md` — the two difficulty dials, `yield_capacity`
  math, the reward-hack guard, and the four reconstruction primitives.
- `references/classification.md` — the 8 classes (used for the `env_fitness` scorer).
- `references/dimension-catalog.md` / `class-weights.md` / `scoring-math.md` — the
  `env_fitness` hygiene dimensions, weights, and 0-100 math.
- `references/verification.md` — sealed-bundle provenance for the `env_fitness` score.

## Scripts

```bash
# candidate mining (the new headline path)
python scripts/git_stats.py        <repo> [--limit 0] [--top N]   # bug_repair candidates + full-history commit classes
python scripts/feature_tree_miner.py <repo> [--run-llm] | --tree-json <tree.json>
python scripts/excision_miner.py   <repo> [--verify-top N] [--test-cmd CMD]
python scripts/agentic_miner.py    <repo> [--n N] [--model ID] [--timeout S]
python scripts/net_new_miner.py    <repo> [--n N] [--model ID] [--timeout S]   # HEAD-only; no Bash granted
python scripts/candidate_screen.py <repo> --candidates <inv.json> [--probe-top N] [--check-history] \
                                   [--drop-ungrounded] [--drop-hackable] [--drop-too-easy]
python scripts/inventory_report.py --input-dir <dir> | --input <f> ... [--env-fitness <f> ...] \
                                   --repo <name> [--out <f.json>] [--report <f.md>]
# env_fitness (the classic class-aware hygiene score — secondary signal only; the hard
# gate's measured input is excision_miner's env_probe, not this bundle)
python scripts/repo_stats.py       <repo>            # tree metadata + class signals
python scripts/classify_repo.py    <repo_stats.json> [--git-stats <git_stats.json>]
python scripts/score.py            <scores.json> --report <env_fitness.json> --evidence ...
python scripts/aggregate_org.py    <dir> ... --report <org.json>   # org roll-up of env_fitness
python scripts/verify.py           <sealed.json> [--repo <trusted-checkout>]
```
- `candidates.py` — shared candidate schema + weight/anchor helpers (imported, not run).
- `agent_io.py` — the one way this skill spawns `claude -p` + parses its JSON (imported).
- `sealing.py` / `seal.py` — provenance sealing for the `env_fitness` bundle.

## When to stop and ask

- Repo won't build or its test suite won't run offline — note it; `env_fitness` gates
  `yield_capacity` to 0, but confirm with the user before discarding a repo entirely.
- `feature_tree` unavailable and no pre-built tree — mine the other four strategies
  and say the feature-tree lane was skipped (don't silently omit it).
- **`net_new` is the only lane producing candidates** — that means the repo has *zero*
  verified anchors and its entire yield is prospective work whose verifiers all still
  have to be authored. Say that outright rather than reporting a bare `yield_capacity`;
  it's a very different proposition from the same number backed by red→green excisions.
- A large share of candidates came back **ungrounded** — the proposing agent was citing
  paths that don't exist. Report the count; don't quietly ship the survivors as if the
  lane worked.
- An org run over many repos — confirm the repo count and infra before the heavy pass.
