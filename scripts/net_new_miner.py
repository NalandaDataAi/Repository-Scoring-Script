#!/usr/bin/env python3
"""
net_new_miner.py — propose capabilities the repo does NOT have yet (strategy: net_new).

Usage:
    python net_new_miner.py <repo-path> [--n N] [--model ID] [--timeout SECONDS] [--out PATH]

Arguments:
    repo-path           Path to the git repo to read. Only the current checkout is
                        read; history is never consulted.

Options:
    --n N               How many features to request (default 8). Note this does NOT
                        move the repo's yield_capacity: inventory_report.py rates a
                        fixed top-N window, so the headline is a property of the repo
                        rather than of how this script was invoked. Raise it to see
                        more candidates in the inventory, not to score higher.
    --model ID          Model id/alias passed through to `claude --model`. Default:
                        whatever model the user's Claude Code is configured to use.
    --timeout SECONDS   Agent wall-clock timeout (default 900).
    --out PATH          Also write the JSON result to PATH (stdout always gets it).

Environment:
    None read directly. The `claude` subprocess reads its own auth
    (ANTHROPIC_API_KEY, or a logged-in session) from the environment it inherits.
    This script never accepts, logs, or persists a key.

Why this miner exists
---------------------
The other four miners are retrospective — feature_tree replays historical features,
excision removes code that exists at HEAD, bug_repair keys off past fix commits, and
the agentic miner is explicitly instructed to ground every proposal in a real commit.
That caps a repo's measured yield at whatever its history happens to contain, which
is the wrong bound twice over: a well-architected repo with a working test harness
can support many hard tasks its maintainers never got around to, and a task whose
solution exists in the history is a task a model may well have memorized.

So this miner asks the opposite question: given this codebase, what would a competent
maintainer build next that is genuinely hard? The answer exists nowhere — not in the
history, not upstream, not in a training set — which makes it the most leak-resistant
task shape available.

How "net-new" is enforced, not just requested
---------------------------------------------
Three layers, because a prompt alone is a suggestion:

  1. The agent is granted Read, Grep and Glob and NOT Bash, so it cannot run
     `git log`/`git show` at all. This is why the argv is built by a pure function
     the tests can assert on.
  2. The prompt forbids reading .git, changelogs, and roadmap files, and requires the
     agent to report what it grepped for to convince itself the capability is absent.
  3. candidate_screen.py then checks mechanically that the cited extension points
     really exist at HEAD and that the symbols the agent claims to be ADDING really
     don't. An ungrounded proposal contributes zero.

The proposal carries acceptance criteria instead of test files — a verifier is
authored from them downstream — so it never claims an observed test anchor it doesn't
have. See candidates.py for why that distinction is load-bearing.

Output: JSON {strategy, repo, candidates:[…], notes} to stdout (and --out if given).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import agent_io
import candidates as cand

_DEFAULT_N = 8
_DEFAULT_TIMEOUT = 900
_TOOLS = ["Read", "Grep", "Glob"]  # deliberately no Bash — see module docstring


def prompt_for(n: int) -> str:
    return f"""You are proposing NET-NEW engineering work for the repository whose working tree is \
your current directory. Your proposals will become long-horizon coding tasks used to train and \
evaluate frontier coding models, so their value depends on the solution not existing anywhere a \
model could have memorized it.

HARD CONSTRAINTS
1. Read ONLY the code at the current checkout. Do not read .git, git history, CHANGELOGs, release
   notes, TODO/ROADMAP files, or issue templates. You have no shell; do not attempt to run commands.
2. Every feature you propose MUST NOT already exist at this checkout. Grep for the capability
   before proposing it, and report what you searched for.
3. Every file path and symbol you cite MUST be one you actually opened and MUST exist at this
   checkout. Fabricated paths invalidate the proposal — they are checked mechanically against the
   working tree, and an ungrounded proposal is discarded.

STEP 1 - ORIENT. Read the entry points, the module/package layout, the data model, and the test
suite. Establish in one sentence what this system does and for whom.

STEP 2 - PROPOSE {n} features a competent maintainer of THIS system would plausibly put on its
roadmap next, and that are genuinely hard. A proposal qualifies only if ALL of the following hold:
  - it requires new algorithmic, stateful, or protocol behavior - not glue;
  - implementing it requires MODIFYING at least 3 existing files across at least 2 subsystems, not
    only adding new ones;
  - the design contains real choices with real consequences: a data structure, an invariant,
    failure/partial-failure semantics, a migration, ordering, or concurrency. A competent engineer
    would need several sittings;
  - it can be verified deterministically and offline against the repo's own test harness - no
    network, no wall-clock or timezone dependence, no randomness without a seed.

AUTOMATICALLY DISQUALIFIED - do not propose these, they are too easy: a new CLI flag or config
option; logging, metrics, or tracing; a cache or memoization layer; retries/backoff; type
annotations; documentation; a thin endpoint or wrapper around an existing function; a lint or
formatting fix; a rename; a dependency bump; a new test for behavior that already exists.

STEP 3 - ACCEPTANCE CRITERIA. For each feature, write 6-12 criteria. Each criterion is ONE
observable claim a single test function could assert: a concrete input, and the exact output or
state change required - including error cases, boundary values, and interaction with existing
behavior that must not regress. Never write "handles errors gracefully" or "works correctly";
write the input and the expected result. Write them so that satisfying all of them is only
possible by actually implementing the feature.

STEP 4 - HARNESS. For each feature, name the REAL, EXISTING test files, fixtures, factories, or
helpers at this checkout that a verifier for these criteria would be written against, and the
command this repo uses to run its tests.

Return STRICT JSON and NOTHING else: an array of up to {n} objects with these keys:
  "title": short imperative task title (string)
  "domain_fit": one line - why a maintainer of THIS system would want this (string)
  "why_hard": one line - the specific design difficulty, not "it is complex" (string)
  "absent_evidence": how you confirmed the capability is absent, naming what you grepped for and
      which files you read (string)
  "extension_points": existing files that must be MODIFIED (array of strings - real paths at this
      checkout)
  "symbols": existing functions/classes the implementation must extend or call (array of strings -
      real symbols at this checkout)
  "subsystems": subsystems/modules the work spans (array of strings)
  "new_symbols": functions/classes/modules the implementer would ADD (array of strings - these must
      NOT exist at this checkout)
  "acceptance_criteria": individually-assertable statements (array of strings)
  "harness_files": existing test/fixture/helper files a verifier would be written against (array of
      strings - real paths at this checkout)
  "test_command": the command this repo uses to run its tests (string)
  "est_loc": lines of code the implementer must write (integer)
  "hack_risk": one line - the most likely way a model could satisfy the criteria WITHOUT
      implementing the feature, and which criterion prevents that (string)
Output only the JSON array."""


def _strs(item: dict, key: str) -> list[str]:
    return [str(x) for x in (item.get(key) or [])]


def to_candidate(item: dict, repo_id: str, head_sha: str) -> dict:
    """Map one proposal onto the shared Candidate schema.

    Two things are deliberately NOT taken from the model. Its `complexity` claim is
    ignored in favour of banding `est_loc` (every model says "Large"), and the nudge
    dials — logic_density, context_burden, atomic_interdependence — are left at zero
    rather than self-reported, because plausible-looking values there inflate
    difficulty_weight by ~75% off four free-text numbers. One gameable scalar,
    banded deterministically, beats four."""
    title = str(item.get("title") or "").strip()
    files = _strs(item, "extension_points")
    subsystems = _strs(item, "subsystems")
    criteria = [c for c in (str(x).strip() for x in _strs(item, "acceptance_criteria")) if c]
    try:
        est_loc = int(item.get("est_loc") or 0)
    except (TypeError, ValueError):
        est_loc = 0

    why_hard = str(item.get("why_hard") or "").strip()
    c = cand.Candidate(
        strategy="net_new",
        source_commit_shas=[],  # there is no source commit; that is the definition
        locus=cand.Locus(files=files, symbols=_strs(item, "symbols"), subsystems=subsystems),
        difficulty=cand.DifficultySignals(
            complexity=cand.band_for(est_loc),
            n_subsystems=len(subsystems),
            true_loc=est_loc,
            excision_scope_loc=est_loc,
            est_tokens=est_loc * 8,
        ),
        test_anchor=cand.TestAnchor(
            acceptance_criteria=criteria,
            harness_files=_strs(item, "harness_files"),
        ),
        why_interesting=f"net-new: {title}" + (f" — {why_hard}" if why_hard else ""),
        provenance={
            "repo": repo_id,
            "head_sha": head_sha,
            "mined_from": "net_new@HEAD",
            "domain_fit": str(item.get("domain_fit") or ""),
            "absent_evidence": str(item.get("absent_evidence") or ""),
            "hack_risk": str(item.get("hack_risk") or ""),
            "new_symbols": _strs(item, "new_symbols"),
            "test_command": str(item.get("test_command") or ""),
        },
        # Two proposals over the same core module is the COMMON case, and with no
        # source commit the default id (strategy + shas + files) would collide and
        # silently dedupe them away in the inventory merge. The title disambiguates.
        candidate_id=cand.make_candidate_id("net_new", [head_sha], [title, *files]),
    )
    return c.to_dict()


def mine(repo: Path, n: int, model: str | None, timeout: int) -> dict:
    repo_id = repo.name
    head = agent_io.head_sha(repo)
    text, note = agent_io.run_claude(
        prompt_for(n), cwd=repo, tools=_TOOLS, timeout=timeout, model=model, add_dir=repo,
    )
    if text is None:
        return {"strategy": "net_new", "repo": repo_id, "candidates": [], "notes": note}

    parsed = agent_io.extract_json(text)
    if parsed is None:
        return {"strategy": "net_new", "repo": repo_id, "candidates": [],
                "notes": f"{note}, but could not parse JSON from the agent's output."}
    items = parsed if isinstance(parsed, list) else [parsed]
    cands = [to_candidate(it, repo_id, head) for it in items if isinstance(it, dict)]
    return {"strategy": "net_new", "repo": repo_id, "candidates": cands,
            "notes": f"{note}; agent proposed {len(cands)} net-new feature(s). "
                     "Ground them with candidate_screen.py before trusting the count."}


def main() -> int:
    p = argparse.ArgumentParser(
        description="Propose net-new features to build on top of a repo's HEAD as task candidates.")
    p.add_argument("repo", help="Path to the git repo to read (HEAD only; history is not consulted).")
    p.add_argument("--n", type=int, default=_DEFAULT_N,
                   help=f"How many features to request (default {_DEFAULT_N}). Does not affect "
                        "yield_capacity, which rates a fixed window.")
    p.add_argument("--model", default=None,
                   help="Model id/alias to pass through to `claude --model` (default: the user's "
                        "configured model).")
    p.add_argument("--timeout", type=int, default=_DEFAULT_TIMEOUT,
                   help=f"Agent wall-clock timeout in seconds (default {_DEFAULT_TIMEOUT}).")
    p.add_argument("--out", help="Also write the JSON result here.")
    args = p.parse_args()

    repo = Path(args.repo).expanduser()
    if not repo.is_dir():
        result = {"strategy": "net_new", "repo": repo.name, "candidates": [],
                  "notes": f"repo path {args.repo!r} is not a directory."}
    else:
        result = mine(repo, args.n, args.model, args.timeout)

    payload = json.dumps(result, indent=2)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload)
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
