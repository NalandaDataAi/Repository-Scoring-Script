#!/usr/bin/env python3
"""
agentic_miner.py — mine nuanced task candidates via a code-diving agent (strategy: agentic).

Usage:
    python agentic_miner.py <repo-path> [--n N] [--model ID] [--timeout SECONDS] [--out PATH]

Arguments:
    repo-path           Path to the git repo to dive (code and full history).

Options:
    --n N               How many candidates to request (default 8). Does not inflate
                        yield_capacity — inventory_report.py rates this lane over a
                        fixed window with rank-decay.
    --model ID          Model id/alias passed to `claude --model` (default: the user's
                        configured model).
    --timeout SECONDS   Agent wall-clock timeout (default 900).
    --out PATH          Also write the JSON result to PATH (stdout always gets it).

Environment:
    None read directly. The `claude` subprocess reads its own auth
    (ANTHROPIC_API_KEY, or a logged-in session) from the environment it inherits.
    This script never accepts, logs, or persists a key.

Pure-metric miners (feature_tree, excision, bug_repair) recover structure that is
legible from diffs and test files. They miss the *nuanced* tasks a human reviewer
would flag: a subtle algorithm buried in one module, a cross-cutting feature that
spans several subsystems, an interesting historical bug fix. This miner spawns a
single headless Claude Code agent (`claude -p`) pointed at the repo, lets it read
the code and full git history with its own Read/Bash/Grep/Glob tools, and asks it
to propose the top-N ranked, long-horizon, hard-for-a-coding-model task candidates,
each grounded in real files / commits it actually inspected.

The agent must return STRICT JSON; we parse it robustly (it may wrap the array in
prose or a code fence) and map each item onto the shared `Candidate` schema. Any
subprocess/parse/timeout failure yields an empty candidate list plus an explanatory
`notes` string — the miner never crashes.

Auth is entirely the agent's own: Claude Code reads ANTHROPIC_API_KEY (or a
logged-in session) from the environment it inherits. This module never accepts,
logs, or persists an API key.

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
# Bash is granted here on purpose: this miner is supposed to read git history. That
# is exactly what net_new_miner withholds.
_TOOLS = ["Read", "Grep", "Glob", "Bash"]


def _prompt(n: int) -> str:
    return (
        f"You are auditing this git repository (its working tree is your current "
        f"directory) to find the {n} BEST candidate tasks for training/evaluating a "
        "coding model. Use your Read, Grep, Glob, and Bash tools to dive the source "
        "code AND the full git history (git log, git show, git diff). Prefer "
        "long-horizon, multi-file, nuanced problems that pure metrics would miss: "
        "subtle algorithms, cross-module features, interesting real bug fixes. Every "
        "candidate MUST be grounded in code or commits you actually inspected — cite "
        "real file paths and commit SHAs, never invent them (they are checked against "
        "the working tree, and a candidate citing a path that isn't there is discarded)."
        "\n\n"
        f"Return your answer as STRICT JSON and NOTHING else: a JSON array of exactly "
        f"up to {n} objects, each with these keys:\n"
        '  "title": short task title (string)\n'
        '  "why_interesting": one line — what makes this a good, hard, nuanced task '
        "for a coding model (string)\n"
        '  "files": relevant file paths (array of strings)\n'
        '  "symbols": relevant functions/classes/symbols (array of strings)\n'
        '  "subsystems": subsystems/modules the task spans (array of strings)\n'
        '  "source_commit_shas": grounding commit SHAs, may be empty (array of strings)\n'
        '  "complexity": one of "Small", "Medium", "Large" (string)\n'
        '  "est_loc": estimated lines of code to write/rewrite (integer)\n'
        '  "has_strong_tests": whether the repo has strong tests pinning this behavior (bool)\n'
        '  "test_files": relevant test file paths — only tests that ALREADY EXIST '
        "(array of strings)\n"
        "Output only the JSON array."
    )


def _to_candidate(item: dict, repo_id: str, head_sha: str) -> dict:
    complexity = item.get("complexity", "Medium")
    if complexity not in cand.COMPLEXITY_BANDS:
        complexity = "Medium"
    files = [str(f) for f in item.get("files", []) or []]
    symbols = [str(s) for s in item.get("symbols", []) or []]
    subsystems = [str(s) for s in item.get("subsystems", []) or []]
    shas = [str(s) for s in item.get("source_commit_shas", []) or []]
    test_files = [str(t) for t in item.get("test_files", []) or []]
    try:
        est_loc = int(item.get("est_loc", 0) or 0)
    except (TypeError, ValueError):
        est_loc = 0
    strong_tests = bool(item.get("has_strong_tests", False))

    c = cand.Candidate(
        strategy="agentic",
        source_commit_shas=shas,
        locus=cand.Locus(files=files, symbols=symbols, subsystems=subsystems),
        difficulty=cand.DifficultySignals(
            complexity=complexity,
            n_subsystems=len(subsystems),
            true_loc=est_loc,
            excision_scope_loc=est_loc,
        ),
        test_anchor=cand.TestAnchor(
            test_files=test_files,
            breadth=0.5 if strong_tests else 0.0,
        ),
        why_interesting=str(item.get("why_interesting") or item.get("title") or ""),
        provenance={"repo": repo_id, "head_sha": head_sha, "mined_from": "agentic"},
        # Without the title in the fingerprint, two different proposals over the same
        # file set collide on candidate_id and the inventory merge drops one of them.
        candidate_id=cand.make_candidate_id(
            "agentic", shas, [str(item.get("title") or ""), *files]),
    )
    return c.to_dict()


def mine(repo: Path, n: int, model: str | None, timeout: int) -> dict:
    repo_id = repo.name
    head_sha = agent_io.head_sha(repo)
    text, note = agent_io.run_claude(
        _prompt(n), cwd=repo, tools=_TOOLS, timeout=timeout, model=model, add_dir=repo,
    )
    if text is None:
        return {"strategy": "agentic", "repo": repo_id, "candidates": [], "notes": note}

    parsed = agent_io.extract_json(text)
    if parsed is None:
        return {"strategy": "agentic", "repo": repo_id, "candidates": [],
                "notes": f"{note}, but could not parse JSON from the agent's output."}
    items = parsed if isinstance(parsed, list) else [parsed]
    cands = [_to_candidate(it, repo_id, head_sha) for it in items if isinstance(it, dict)]
    return {"strategy": "agentic", "repo": repo_id, "candidates": cands,
            "notes": f"{note}; agent proposed {len(cands)} candidate(s)."}


def main() -> int:
    p = argparse.ArgumentParser(
        description="Mine nuanced/long-horizon task candidates via a headless Claude Code agent.")
    p.add_argument("repo", help="Path to the git repo to dive.")
    p.add_argument("--n", type=int, default=_DEFAULT_N,
                   help=f"Number of candidates to request (default {_DEFAULT_N}).")
    p.add_argument("--model", default=None,
                   help="Model id/alias to pass through to `claude --model` (default: the "
                        "user's configured model).")
    p.add_argument("--timeout", type=int, default=_DEFAULT_TIMEOUT,
                   help=f"Agent wall-clock timeout in seconds (default {_DEFAULT_TIMEOUT}).")
    p.add_argument("--out", help="Also write the JSON result here.")
    args = p.parse_args()

    repo = Path(args.repo).expanduser()
    if not repo.is_dir():
        result = {"strategy": "agentic", "repo": repo.name, "candidates": [],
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
