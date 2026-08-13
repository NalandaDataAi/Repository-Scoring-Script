#!/usr/bin/env python3
"""
feature_tree_miner.py — mine long-horizon feature candidates (strategy: feature_tree).

Thin client over the `feature_tree` engine that lives in the unified_synth_pipeline
repo. FeatureTree recovers multi-commit features from a repo's history and scores
each with an agent-difficulty profile (see feature_tree/classify/{complexity,stats}.py).
This miner keeps only the leaf clusters that make good *long-horizon* tasks — Large,
dense-logic, non-decomposable features spanning several subsystems — and maps each to
the shared Candidate schema. No difficulty math is re-implemented here; we consume the
engine's own signals.

Usage:
    python feature_tree_miner.py <repo-path> [options]
    python feature_tree_miner.py --tree-json PATH [options]

Arguments:
    repo-path           Path to the git repo. Optional if --tree-json is given.

Options:
    --tree-json PATH        Consume a pre-built serialized tree
                            (feature_tree.serialize_tree output, or the pipeline's
                            tree.json) instead of building one. Cheap — needs none
                            of the scientific stack.
    --repo-slug OWNER/NAME  owner/name for PR-mode; empty (default) for commit-mode.
    --run-llm               Use the LLM diff summarizer rather than the
                            deterministic one. Requires a provider key in the env.
    --summarizer-spec SPEC  e.g. 'vercel' or 'deterministic' (default: engine's).
    --embedder-spec SPEC    e.g. 'tfidf' or 'st:<model>@<commit>' (default: engine's).
    --min-complexity BAND   Keep only leaves at or above this band
                            (Small|Medium|Large; default Large).
    --min-logic-density F   Medium leaves are kept only above this logic density or
                            atomic interdependence (default 0.5).
    --out PATH              Also write the JSON result to PATH (stdout always gets it).

Environment:
    None read by this script. Building a tree live needs the `feature_tree` engine
    from unified_synth_pipeline importable (run inside its venv, or set PYTHONPATH,
    plus the `[feature]` extras). That engine reads its own provider keys —
    ANTHROPIC_API_KEY / OPENAI_API_KEY / GEMINI_API_KEY / AI_GATEWAY_API_KEY — from
    the environment, and only when --run-llm or a neural embedder is in play. No key
    is ever read from argv here.

Output: JSON {strategy, repo, candidates:[…], notes} to stdout (and --out if given).

Note on anchoring: feature_tree measures difficulty, not tests. These candidates
carry no test anchor at all — not even the authorable kind, since the engine has no
way to write acceptance criteria — so they floor at the weakest anchor_strength until
a verifier is authored or an excision anchor is found for them. See
references/difficulty-and-anchoring.md.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import candidates as cand

try:
    from feature_tree.pipeline import run_pipeline, serialize_tree
    _FT_OK = True
    _FT_ERR = ""
except ImportError as e:
    _FT_OK = False
    _FT_ERR = repr(e)


def _iter_leaves(groups: list[dict]):
    """Walk the serialized forest, yielding leaf nodes (features)."""
    stack = list(groups)
    while stack:
        n = stack.pop()
        if n.get("is_leaf"):
            yield n
        else:
            stack.extend(n.get("children", []))


def _keep(node: dict, min_complexity: str, min_logic_density: float) -> bool:
    """Long-horizon filter: always keep Large; keep Medium only when it carries
    dense logic or is genuinely non-decomposable (the traits that make a Medium
    feature a real task, not a chore). Never keep Small."""
    order = {"Small": 0, "Medium": 1, "Large": 2}
    complexity = node.get("complexity", "Small")
    if order.get(complexity, 0) >= order.get(min_complexity, 2):
        return True
    if complexity == "Medium":
        stats = node.get("stats", {})
        return (stats.get("logic_density", 0.0) >= min_logic_density
                or stats.get("atomic_interdependence", 0.0) >= 0.5)
    return False


def node_to_candidate(node: dict, repo_id: str, head_sha: str) -> dict:
    stats = node.get("stats", {}) or {}
    units = node.get("units", []) or []
    # commit-mode units carry the commit sha as `uid`; PR-mode carry PR ids.
    shas = [u.get("uid") for u in units if u.get("uid")]
    n_sub = int(stats.get("n_subsystems", 0) or 0)
    true_loc = int(stats.get("true_loc", 0) or 0)
    label = node.get("label") or node.get("interpreted_label") or node["id"]

    c = cand.Candidate(
        strategy="feature_tree",
        source_commit_shas=shas,
        locus=cand.Locus(subsystems=list(stats.get("subsystems", []))[:12]),
        difficulty=cand.DifficultySignals(
            complexity=node.get("complexity", "Small"),
            agent_score=float(node.get("agent_score", 0.0) or 0.0),
            logic_density=float(stats.get("logic_density", 0.0) or 0.0),
            context_burden=float(stats.get("context_burden", 0.0) or 0.0),
            atomic_interdependence=float(stats.get("atomic_interdependence", 0.0) or 0.0),
            n_subsystems=n_sub,
            true_loc=true_loc,
            excision_scope_loc=true_loc,   # whole feature is the (re)build scope
            est_tokens=int(stats.get("est_tokens", 0) or 0),
        ),
        # FeatureTree does not measure tests — a net-new/replay feature needs a
        # verifier authored (or an excision anchor found) before it's shippable.
        # Left empty on purpose so anchor_strength stays low until that happens.
        test_anchor=cand.TestAnchor(),
        why_interesting=(
            f"long-horizon feature '{label}' ({node.get('complexity')}, "
            f"{len(shas)} commits, {n_sub} subsystems, "
            f"logic_density={stats.get('logic_density', 0)})"
        ),
        provenance={"repo": repo_id, "head_sha": head_sha, "mined_from": "history",
                    "feature_cluster_id": node.get("id")},
    )
    return c.to_dict()


def load_tree(args) -> tuple[dict, str]:
    """Return (serialized_tree, note). Either read --tree-json or build live."""
    if args.tree_json:
        data = json.loads(Path(args.tree_json).read_text())
        return data, f"loaded pre-built tree {args.tree_json}"
    if not _FT_OK:
        raise SystemExit(
            "feature_tree is not importable. Run this miner inside the "
            "unified_synth_pipeline venv (pip install -e '.[feature]') or set "
            "PYTHONPATH to that checkout, or pass --tree-json a pre-built tree. "
            f"(import error: {_FT_ERR})"
        )
    result = run_pipeline(
        repo=Path(args.repo).name,
        slug=args.repo_slug,
        repo_path=args.repo,
        run_llm=args.run_llm,
        summarizer_spec=args.summarizer_spec,
        embedder_spec=args.embedder_spec,
    )
    return serialize_tree(result), "built tree live via feature_tree.run_pipeline"


def main() -> int:
    p = argparse.ArgumentParser(description="Mine long-horizon feature candidates via FeatureTree.")
    p.add_argument("repo", nargs="?", help="Path to the git repo (omit if --tree-json given).")
    p.add_argument("--tree-json", help="Pre-built serialized tree to consume instead of building.")
    p.add_argument("--repo-slug", default="", help="owner/name for PR-mode; empty for commit-mode.")
    p.add_argument("--run-llm", action="store_true", help="Use the LLM diff summarizer (keys from env).")
    p.add_argument("--summarizer-spec", default=None, help="e.g. 'vercel' or 'deterministic'.")
    p.add_argument("--embedder-spec", default=None, help="e.g. 'tfidf' or 'st:<model>@<commit>'.")
    p.add_argument("--min-complexity", default="Large", choices=cand.COMPLEXITY_BANDS,
                   help="Lowest band always kept (default Large; Medium kept only if dense).")
    p.add_argument("--min-logic-density", type=float, default=0.5,
                   help="Medium features are kept when logic_density >= this (default 0.5).")
    p.add_argument("--out", help="Also write the JSON result here.")
    args = p.parse_args()

    if not args.repo and not args.tree_json:
        p.error("provide a repo path or --tree-json")

    tree, note = load_tree(args)
    meta = tree.get("meta", {}) or {}
    repo_id = meta.get("repo") or (Path(args.repo).name if args.repo else "unknown")
    head_sha = meta.get("head_sha") or meta.get("target_commit") or ""

    leaves = list(_iter_leaves(tree.get("groups", [])))
    kept = [n for n in leaves if _keep(n, args.min_complexity, args.min_logic_density)]
    cands = [node_to_candidate(n, repo_id, head_sha) for n in kept]

    result = {
        "strategy": "feature_tree",
        "repo": repo_id,
        "candidates": cands,
        "notes": f"{note}; {len(leaves)} leaf features, {len(cands)} kept as long-horizon candidates.",
    }
    payload = json.dumps(result, indent=2)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload)
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
