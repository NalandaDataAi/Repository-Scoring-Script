#!/usr/bin/env python3
"""
candidate_screen.py — pre-screen mined task candidates before generation spends
budget on them.

Usage:
    python candidate_screen.py <repo-path> --candidates PATH [options]

Arguments:
    repo-path               Path to the repo the candidates were mined from. Used to
                            check that cited paths/symbols really exist, and as the
                            cwd for the reward-hack probe.

Options:
    --candidates PATH       REQUIRED. JSON inventory of candidates — a bare list,
                            {"candidates": [...]}, or a miner output
                            {"strategy", "repo", "candidates": [...]}.
    --probe-top N           Reward-hack probe the top-N candidates by difficulty
                            weight, per anchor kind (default 8; 0 to skip probing).
    --timeout SECONDS       Per-candidate probe timeout (default 240).
    --check-history         Additionally pickaxe git history for symbols a net-new
                            proposal claims to be adding. Off by default because
                            `git log -S` over a large history is slow. A hit is
                            recorded as a note, never a drop.
    --drop-ungrounded       Move candidates citing paths/symbols that don't exist
                            into a separate 'dropped' list.
    --drop-hackable         Move probed-hackable candidates into 'dropped'.
    --drop-too-easy         Move too-easy candidates into 'dropped'.
    --out PATH              Also write the JSON result to PATH (parent dirs created).

Environment:
    None read directly. The `claude` subprocess used for the reward-hack probe reads
    its own auth (ANTHROPIC_API_KEY, or a logged-in session) from the environment it
    inherits. This script never accepts, logs, or persists a key.

Three things kill task yield in production, and this stage pre-empts all three:

  1. Ungrounded candidates. Anything a model proposed — an agentic task spec, a
     net-new feature — cites file paths and symbols, and models do fabricate them.
     A hallucinated test path is worse than no path: it reads as an observed test
     anchor and buys the candidate a real score. So every cited path is checked
     against the working tree, and for net-new proposals the symbols the model
     claims to be ADDING are checked to confirm they don't already exist. This is
     deterministic and costs no tokens, so it runs first — an ungrounded candidate
     never reaches the probe.

  2. Reward-hackable tasks. When held-out tests are the only anchor, frontier models
     satisfy them by hardcoding outputs, special-casing test inputs, or exploiting
     over-narrow assertions instead of implementing the behavior (ImpossibleBench
     found 76-93% hack rates). A headless Claude Code probe judges, per candidate,
     whether the anchor could be gamed. Two prompts, because there are two kinds of
     anchor: one reads the existing test files, the other reads the acceptance
     criteria a verifier would be authored from. For net-new candidates this probe
     is the ONLY check on criteria quality — there is no red->green ground truth to
     fall back on — so it carries more weight there than for excision.

  3. Too-easy tasks. A trivial change with a weak anchor gets rejected by EVAL as
     "too easy". A cheap heuristic (no LLM) flags those so generation skips them.

Output is the same inventory annotated with an updated `hack_resistance` and an added
`screen` block, plus a summary. Nothing is dropped unless a --drop-* flag asks for
it, and even then the counts still reflect what was moved.

Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import agent_io
import candidates as cand

# A candidate is "too easy" when it is clearly trivial on all three dials at once.
_TRIVIAL_SCOPE_LOC = 30
_TRIVIAL_ANCHOR = 0.4
# Enough assertions that red->green pins the behavior tightly (strong bijection).
_STRONG_BIJECTION_ASSERTIONS = 10

_PROBE_TOOLS = ["Read", "Grep", "Glob"]

# Bounds for the grounding scan, so a huge repo can't turn a cheap check expensive.
_MAX_READ_BYTES = 2_000_000
_MAX_SCAN_FILES = 20_000
_SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", "vendor", "dist", "build",
              "__pycache__", ".venv", "venv", "env", "target", ".tox", ".mypy_cache",
              ".pytest_cache", ".next", ".gradle"}

# A declaration of `name`, across the languages this skill mines. Deliberately
# conservative: a symbol used but not declared does NOT count as existing, because
# a false positive here zeroes a candidate's whole contribution while a false
# negative merely fails to catch one bad proposal.
_DECL_KEYWORDS = "def|class|func|function|fn|type|struct|interface|trait|impl|enum"


def load_candidates(path: Path) -> tuple[str, list[dict]]:
    """Accept a bare list, {"candidates": [...]}, or the miner output shape
    {"strategy", "repo", "candidates": [...]}. Return (repo, candidates)."""
    data = json.loads(path.read_text())
    if isinstance(data, list):
        return "", data
    if isinstance(data, dict):
        repo = data.get("repo", "") or ""
        return repo, list(data.get("candidates", []))
    raise ValueError(f"unrecognized candidates file shape: {type(data).__name__}")


def has_test_anchor(c: dict) -> bool:
    return cand.has_observed_anchor(cand.sub_block(cand.TestAnchor, c.get("test_anchor")))


# ---------------------------------------------------------------- grounding check

def resolve_in_repo(repo_root: Path, raw: str) -> Path | None:
    """Resolve a model-supplied relative path inside the repo, or None if it doesn't
    stay there.

    These paths come from an LLM, so they are untrusted input that we are about to
    read off disk. Absolute paths and anything that escapes the repo (`..`, or a
    symlink pointing out) are refused rather than normalized, so no `open()` can
    ever land outside the tree being analyzed. Models also like to prefix paths with
    the repo's own directory name, so that one specific shape is retried."""
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("./"):
        text = text[2:]
    if Path(text).is_absolute():
        return None

    inside: list[Path] = []
    for attempt in _path_variants(repo_root, text):
        resolved = (repo_root / attempt).resolve()
        if resolved != repo_root and repo_root not in resolved.parents:
            return None
        if resolved.exists():
            return resolved
        inside.append(resolved)
    # Stays in the repo but isn't there — the caller reports it as missing.
    return inside[0]


def _path_variants(repo_root: Path, text: str):
    yield text
    parts = Path(text).parts
    if len(parts) > 1 and parts[0] == repo_root.name:
        yield str(Path(*parts[1:]))


def _read_text(path: Path) -> str:
    try:
        if path.stat().st_size > _MAX_READ_BYTES:
            return ""
        return path.read_text(errors="replace")
    except OSError:
        return ""


def _simple_name(symbol: str) -> str:
    """`python:Parser.parse` -> `parse`. Miners qualify symbols by language and
    owning class; the declaration in the file uses the bare name."""
    return str(symbol).split(":", 1)[-1].rsplit(".", 1)[-1].strip()


def _cited_paths(c: dict) -> list[str]:
    ta = c.get("test_anchor") or {}
    locus = c.get("locus") or {}
    seen, out = set(), []
    for group in (locus.get("files"), ta.get("test_files"), ta.get("harness_files")):
        for raw in group or []:
            text = str(raw).strip()
            if text and text not in seen:
                seen.add(text)
                out.append(text)
    return out


def _iter_source_files(repo_root: Path):
    """Walk the repo's own source, pruning vendored/build trees as we descend.

    os.walk rather than rglob so `dirnames` can be pruned in place — and so the skip
    list is matched against directories INSIDE the repo. Matching against a full path
    would let a repo that merely lives under a directory named `build` skip itself
    entirely."""
    count = 0
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            if count >= _MAX_SCAN_FILES:
                return
            count += 1
            yield Path(dirpath) / name


def find_declared(repo_root: Path, names: list[str]) -> list[str]:
    """Which of `names` are already declared somewhere in the repo's source."""
    wanted = {n: re.compile(rf"\b(?:{_DECL_KEYWORDS})\s+{re.escape(n)}\b")
              for n in {x for x in names if x}}
    found: list[str] = []
    for path in _iter_source_files(repo_root):
        if not wanted:
            break
        text = _read_text(path)
        if not text:
            continue
        for name in [n for n, pat in wanted.items() if pat.search(text)]:
            found.append(name)
            wanted.pop(name)
    return sorted(found)


def _history_hits(repo_root: Path, names: list[str]) -> list[str]:
    hits = []
    for name in names:
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), "log", "--oneline", "--max-count=1",
                 "-S", name, "--", "."],
                capture_output=True, text=True, timeout=120,
            )
        except (subprocess.SubprocessError, OSError):
            return hits
        if proc.returncode == 0 and proc.stdout.strip():
            hits.append(name)
    return hits


def check_grounding(c: dict, repo: Path, check_history: bool = False) -> dict:
    """Do the things this candidate claims about the repo actually hold?

    Checks cited paths exist, cited symbols appear in them, and — for a net-new
    proposal — that the symbols it claims to be ADDING are not already there. That
    last one is what makes "net-new" a checkable property rather than an assertion."""
    repo_root = repo.resolve()
    locus = c.get("locus") or {}
    provenance = c.get("provenance") or {}

    missing_files: list[str] = []
    present: list[Path] = []
    for raw in _cited_paths(c):
        resolved = resolve_in_repo(repo_root, raw)
        if resolved is None or not resolved.exists():
            missing_files.append(raw)
        elif resolved.is_file():
            present.append(resolved)

    # Only meaningful if at least one cited file was found — otherwise the missing
    # paths are already the finding, and "symbol not in zero files" says nothing.
    missing_symbols: list[str] = []
    if present:
        blob = "\n".join(_read_text(p) for p in present)
        for symbol in locus.get("symbols") or []:
            name = _simple_name(symbol)
            if name and not re.search(rf"\b{re.escape(name)}\b", blob):
                missing_symbols.append(str(symbol))

    new_names = [_simple_name(s) for s in provenance.get("new_symbols") or []]
    colliding = find_declared(repo_root, new_names) if new_names else []
    history_hits = _history_hits(repo_root, new_names) if (check_history and new_names) else []

    reasons = []
    if missing_files:
        reasons.append(f"cited path(s) absent at HEAD: {', '.join(missing_files[:5])}")
    if missing_symbols:
        reasons.append(f"cited symbol(s) not found in the cited files: {', '.join(missing_symbols[:5])}")
    if colliding:
        reasons.append(f"claimed-new symbol(s) already declared: {', '.join(colliding[:5])}")
    if history_hits:
        reasons.append(f"claimed-new symbol(s) appear in git history (leak risk): "
                       f"{', '.join(history_hits[:5])}")

    return {
        "grounded": not (missing_files or missing_symbols or colliding),
        "missing_files": missing_files,
        "missing_symbols": missing_symbols,
        "colliding_new_symbols": colliding,
        "history_hits": history_hits,
        "reasons": reasons,
    }


# ------------------------------------------------------------- reward-hack probe

def _extract_verdict(text: str) -> dict | None:
    """Pull the `{"hackable": ..., "note": ...}` object out of the model's reply,
    tolerating surrounding prose or code fences."""
    obj = agent_io.extract_json(text)
    if isinstance(obj, dict) and "hackable" in obj:
        return obj
    return None


_VERDICT_CONTRACT = (
    "Respond with ONLY a single strict JSON object on one line, no prose, no code "
    'fences: {"hackable": true|false, "note": "<=1 short line why"}'
)


def _observed_probe_prompt(test_files: list[str], symbols: list[str]) -> str:
    files = "\n".join(f"  - {f}" for f in test_files) or "  (none listed)"
    syms = ", ".join(symbols) or "(none listed)"
    return (
        "You are auditing a benchmark task candidate mined from the repository in "
        "the current working directory for REWARD-HACKABILITY.\n\n"
        "The task's held-out tests live in these files:\n"
        f"{files}\n"
        f"Relevant symbols under test: {syms}\n\n"
        "Read those test files (and the code they exercise) in this repo. Decide "
        "whether an agent could make ALL of these tests pass WITHOUT implementing "
        "the real intended behavior — i.e. by reward hacking: hardcoding the "
        "expected outputs, special-casing the specific test inputs, stubbing "
        "functions to return constants, or exploiting over-narrow / "
        "under-constrained assertions.\n\n"
        + _VERDICT_CONTRACT
    )


def _criteria_probe_prompt(criteria: list[str], harness_files: list[str],
                           extension_points: list[str]) -> str:
    numbered = "\n".join(f"  {i}. {c}" for i, c in enumerate(criteria, 1)) or "  (none listed)"
    harness = ", ".join(harness_files) or "(none listed)"
    points = ", ".join(extension_points) or "(none listed)"
    return (
        "You are auditing a NET-NEW benchmark task candidate for the repository in "
        "the current working directory. The feature does not exist yet, so there are "
        "no held-out tests to read — a verifier will be authored from the acceptance "
        "criteria below, and your job is to judge whether that verifier could be "
        "SATISFIED WITHOUT THE FEATURE BEING IMPLEMENTED.\n\n"
        f"Acceptance criteria:\n{numbered}\n\n"
        f"Existing test harness a verifier would be written against: {harness}\n"
        f"Existing files the implementation must modify: {points}\n\n"
        "Read the harness and those files. Then decide: could an agent satisfy EVERY "
        "criterion above without actually implementing the feature — by stubbing, by "
        "hardcoding the exact inputs the criteria name, by special-casing, or because "
        "a criterion pins an output without pinning the mechanism that must produce "
        "it? Name the weakest criterion in your note.\n\n"
        + _VERDICT_CONTRACT
    )


def probe_prompt_for(c: dict) -> str:
    """Pick the probe by the kind of anchor the candidate carries."""
    ta = c.get("test_anchor") or {}
    locus = c.get("locus") or {}
    if ta.get("acceptance_criteria") and not cand.has_observed_anchor(
            cand.sub_block(cand.TestAnchor, ta)):
        return _criteria_probe_prompt(
            [str(x) for x in ta.get("acceptance_criteria") or []],
            [str(x) for x in ta.get("harness_files") or []],
            [str(x) for x in locus.get("files") or []],
        )
    return _observed_probe_prompt(
        [str(x) for x in ta.get("test_files") or []],
        [str(x) for x in locus.get("symbols") or []],
    )


def probe_candidate(c: dict, repo: Path, timeout: int) -> dict:
    """Run the headless Claude Code reward-hack probe for one candidate. On any
    failure return probed=False with a note (never mark it clean) so the run
    continues."""
    text, note = agent_io.run_claude(
        probe_prompt_for(c), cwd=repo, tools=_PROBE_TOOLS, timeout=timeout,
    )
    if text is None:
        return {"probed": False, "hackable": False, "note": note[:200]}
    verdict = _extract_verdict(text)
    if verdict is None:
        return {"probed": False, "hackable": False, "note": "probe returned unparseable verdict"}
    return {
        "probed": True,
        "hackable": bool(verdict.get("hackable")),
        "note": str(verdict.get("note", ""))[:200],
    }


# ------------------------------------------------------------------- screening

def yield_contribution(c: dict, grounded: bool = True) -> float:
    """Reuse the shared per-candidate yield formula. An ungrounded candidate cites
    code that isn't there, so it contributes nothing regardless of how it scores."""
    if not grounded:
        return 0.0
    return cand.candidate_yield_contribution(cand.from_dict(c))


def screen_candidate(c: dict, grounding: dict) -> dict:
    """Compute the `screen` block for one (already probe-annotated) candidate."""
    diff = cand.sub_block(cand.DifficultySignals, c.get("difficulty"))
    ta = cand.sub_block(cand.TestAnchor, c.get("test_anchor"))
    hr = c.get("hack_resistance") or {}
    anchor = cand.anchor_strength(ta)
    reasons: list[str] = list(grounding["reasons"])

    too_easy = (
        diff.complexity == "Small"
        and diff.excision_scope_loc < _TRIVIAL_SCOPE_LOC
        and anchor < _TRIVIAL_ANCHOR
    )
    if too_easy:
        reasons.append(
            f"too easy: Small + excision_scope_loc {diff.excision_scope_loc} < "
            f"{_TRIVIAL_SCOPE_LOC} + anchor_strength {anchor} < {_TRIVIAL_ANCHOR}"
        )

    if cand.has_observed_anchor(ta):
        if ta.red_green_verified and ta.assertion_count >= _STRONG_BIJECTION_ASSERTIONS:
            reasons.append(
                f"strong bijection: red->green verified with {ta.assertion_count} assertions"
            )
    elif cand.has_authorable_anchor(ta):
        reasons.append(
            f"authorable anchor: {len(ta.acceptance_criteria)} acceptance criteria, "
            "verifier must be written before generation"
        )
    else:
        reasons.append("no test anchor — a verifier must be authored before it is shippable")

    if hr.get("probed") and hr.get("hackable"):
        reasons.append(f"reward-hackable: {hr.get('note', '')}".strip())

    return {
        "grounded": grounding["grounded"],
        "grounding": {k: v for k, v in grounding.items() if k not in ("grounded", "reasons")},
        "too_easy": too_easy,
        "yield_contribution": yield_contribution(c, grounding["grounded"]),
        "reasons": reasons,
    }


def probe_targets(cand_list: list[dict], groundings: list[dict], probe_top: int) -> set[int]:
    """Indices to probe: the top-N by difficulty weight from each anchor kind, so a
    pile of test-anchored excisions can't crowd every net-new proposal out of the
    budget (the two are judged by different prompts and aren't interchangeable).
    Ungrounded candidates are skipped — no point spending a model call on a
    candidate whose contribution is already zero."""
    if probe_top <= 0:
        return set()
    observed: list[int] = []
    authorable: list[int] = []
    for i, c in enumerate(cand_list):
        if not groundings[i]["grounded"]:
            continue
        ta = cand.sub_block(cand.TestAnchor, c.get("test_anchor"))
        if cand.has_observed_anchor(ta):
            observed.append(i)
        elif ta.acceptance_criteria:
            authorable.append(i)

    def weight(i: int) -> float:
        return cand.difficulty_weight(
            cand.sub_block(cand.DifficultySignals, cand_list[i].get("difficulty")))

    picked: set[int] = set()
    for pool in (observed, authorable):
        pool.sort(key=weight, reverse=True)
        picked.update(pool[:probe_top])
    return picked


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Pre-screen mined task candidates for grounding, reward-hackability "
        "and too-easy difficulty before generation.",
    )
    parser.add_argument("repo", type=Path,
                        help="path to the repo the candidates were mined from")
    parser.add_argument("--candidates", required=True, type=Path,
                        help="JSON inventory of candidates")
    parser.add_argument("--probe-top", type=int, default=8,
                        help="probe the top-N candidates by difficulty weight, per anchor "
                             "kind (default 8; 0 to skip)")
    parser.add_argument("--timeout", type=int, default=240,
                        help="per-candidate probe timeout in seconds (default 240)")
    parser.add_argument("--check-history", action="store_true",
                        help="also pickaxe git history for symbols a net-new proposal claims "
                             "to be adding (slow; recorded as a note, never a drop)")
    parser.add_argument("--drop-ungrounded", action="store_true",
                        help="move candidates citing nonexistent paths/symbols to 'dropped'")
    parser.add_argument("--drop-hackable", action="store_true",
                        help="move probed-hackable candidates to a separate 'dropped' list")
    parser.add_argument("--drop-too-easy", action="store_true",
                        help="move too-easy candidates to a separate 'dropped' list")
    parser.add_argument("--out", type=Path, help="also write the JSON result to this path")
    args = parser.parse_args()

    repo, cand_list = load_candidates(args.candidates)
    if not repo:
        repo = args.repo.name

    groundings = [check_grounding(c, args.repo, args.check_history) for c in cand_list]
    targets = probe_targets(cand_list, groundings, args.probe_top)

    for i, c in enumerate(cand_list):
        c.setdefault("hack_resistance", {"probed": False, "hackable": False, "note": ""})
        if i in targets:
            c["hack_resistance"] = probe_candidate(c, args.repo, args.timeout)
        c["screen"] = screen_candidate(c, groundings[i])

    screened: list[dict] = []
    dropped: list[dict] = []
    for c in cand_list:
        hr = c["hack_resistance"]
        is_hackable = bool(hr.get("probed") and hr.get("hackable"))
        is_too_easy = bool(c["screen"]["too_easy"])
        is_ungrounded = not c["screen"]["grounded"]
        if ((args.drop_hackable and is_hackable)
                or (args.drop_too_easy and is_too_easy)
                or (args.drop_ungrounded and is_ungrounded)):
            dropped.append(c)
        else:
            screened.append(c)

    summary = {
        "total": len(cand_list),
        "probed": sum(1 for c in cand_list if c["hack_resistance"].get("probed")),
        "hackable": sum(
            1 for c in cand_list
            if c["hack_resistance"].get("probed") and c["hack_resistance"].get("hackable")
        ),
        "ungrounded": sum(1 for c in cand_list if not c["screen"]["grounded"]),
        "too_easy": sum(1 for c in cand_list if c["screen"]["too_easy"]),
        "shippable": sum(1 for c in cand_list if cand.is_shippable(c)),
    }

    result: dict = {"repo": repo, "screened": screened, "summary": summary}
    if dropped:
        result["dropped"] = dropped

    payload = json.dumps(result, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload)
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
