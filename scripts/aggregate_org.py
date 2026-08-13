#!/usr/bin/env python3
"""
aggregate_org.py — roll up per-repo quality scores into a single organization
score plus a distribution and class mix, for the repo-quality-score skill.

Usage:
    # small orgs (<= batch-size): one sealed bundle
    python aggregate_org.py <score-json-or-dir> ... --report PATH [--zip]
    # large orgs (> batch-size): batched output dir
    python aggregate_org.py <score-json-or-dir> ... --out-dir DIR [--batch-size 500] [--zip]

Positional arguments:
    score-json-or-dir   One or more paths. Each is a per-repo score.py output — a
                        sealed bundle (the default) or a raw result — or a directory
                        (every *.json directly inside it is read). Sealed inputs are
                        unwrapped for aggregation. Repos de-dup by repo_name (first wins).

Options:
    --report PATH       Single-file output path (used when not batching).
    --out-dir DIR       Directory for batched output. When the repo count exceeds
                        --batch-size, repos are processed in batches: each batch is a
                        sealed bundle batch-NNN.json (embedding that batch's evidence),
                        plus a final summary.json that rolls up ALL repos (exact flat
                        numbers) and references the batch files by name + sha256.
    --batch-size N      Batch when repo count exceeds N (default 500).
    --as-of ISO         Generation timestamp recorded in the bundle (default: now).
    --no-seal           Write raw rollups instead of sealed bundles (debug).
    --zip               Also write a single .zip of the output (JSON bundles compress
                        ~80-95%); the archive path is printed as the thing to download.

Output: BY DEFAULT output is sealed (re-derivable + tamper-evident; see sealing.py /
verify.py). Small orgs → one bundle that embeds every per-repo input as evidence.
Large orgs → per-batch bundles (heavy evidence sharded ~batch_size per file) + a small
summary.json (references batches by digest, holds lightweight per-repo rows). Scores
are never echoed to stdout — only file paths go to stderr.

Environment variables: none. Read-only, no network, no secrets.

Org score model:
  * Headline org_score = size(LOC)-weighted mean of per-repo overall_score. A repo
    with no total_loc is weighted as 1. This reflects where the code actually lives.
  * Also reported: simple (unweighted) mean, and the distribution (min / max /
    median / population stdev / count).
  * Class mix: how many repos and how much LOC fall under each detected class.
  * Grade uses the same thresholds as a single repo (A >= 85 ... F < 40). Scores are
    on a 0-100 scale, matching score.py.

Task-mining ranking:
  * mining_ranked: repos ordered by mining_score — a repo's `yield_capacity` (summed
    from its actual candidate inventory) when it has one, falling back to the legacy
    mining_rank = overall_score * capacity for repos scored before the candidate
    miners existed. yield_capacity is preferred because the generic quality grade
    turned out ~uncorrelated with delivered task yield.
  * total_expected_task_yield: sum of mining_score across repos — the org's overall
    expected good-task yield. This is the headline number for ranking where to mine.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

import sealing

GRADE_THRESHOLDS = [
    (85.0, "A"),
    (70.0, "B"),
    (55.0, "C"),
    (40.0, "D"),
    (0.0, "F"),
]


def grade_for(score: float) -> str:
    for threshold, letter in GRADE_THRESHOLDS:
        if score >= threshold:
            return letter
    return "F"


def mining_score(row: dict):
    """The number a repo is ranked to mine by, or None if it carries neither signal.

    `yield_capacity` (summed from the repo's real candidate inventory) wins whenever
    it exists; `mining_rank` is the legacy fallback for repos scored before the
    candidate miners existed. Defined here rather than inline so verify.py can
    recompute the org's yield total through the same function — the two drifting apart
    is exactly how a legitimate sealed bundle starts failing verification."""
    if row.get("yield_capacity") is not None:
        return row["yield_capacity"]
    return row.get("mining_rank")


# --- Fork-inflation detection ------------------------------------------------
# Some orgs pad their apparent repo count with per-developer copies of the same
# project — the <author>-<component> pattern (e.g. Karim-carts, marwen-carts,
# ewan-carts are three copies of one "carts" service). This overstates breadth
# and floods the org with tiny single-author repos. We detect these "fork
# families" by repo-name pattern, report source vs consolidated repo counts, and
# emit an adjusted org score that discounts the redundant fraction.
FORK_PENALTY_WEIGHT = 0.5   # adjusted = org_score * (1 - W * redundancy_fraction)
# Components too generic to treat as a shared project identity.
_GENERIC_COMPONENTS = {
    "app", "api", "apis", "service", "services", "backend", "back-end", "frontend",
    "front-end", "web", "core", "server", "client", "ui", "lib", "libs", "tool",
    "tools", "utils", "util", "common", "code", "test", "tests", "demo", "main",
}
# Leading tokens that are project/domain QUALIFIERS, not per-author handles. A
# genuine fork family is per-author copies of one project (`isaac-<proj>`,
# `khmayes-<proj>`), so the varying leading token must look like an owner. Names
# whose lead is one of these are shared-stem coincidences (`all-flux`, `devops-flux`,
# `config-management`), not author copies, and must not count toward a family.
_GENERIC_LEADS = frozenset({
    "all", "devops", "ops", "dev", "staging", "stage", "prod", "prd", "utils", "util",
    "common", "shared", "main", "core", "base", "backend", "frontend", "infra",
    "config", "admin", "user", "data", "misc", "sandbox", "example", "sample",
    "template", "demo", "new", "old", "legacy", "temp", "tmp", "poc", "test", "tests",
})


def _strip_company_prefix(name: str) -> str:
    """Drop the anonymized company namespace: everything up to and including the
    last '__' (e.g. 'SignalLynx__Karim-carts' -> 'Karim-carts',
    'ZippoTuk__supply-backend__Tukna' -> 'Tukna')."""
    return name.rsplit("__", 1)[-1] if "__" in name else name


def _distinctive_component(comp_key: str) -> bool:
    """Whether a shared component names a SPECIFIC project (so 2 author copies are
    already convincing) vs. a common single word (`management`, `pipeline`, `flux`)
    where 2 unrelated repos coincidentally collide. Specific == multi-word
    (`anomaly_detection_benchmark`, `metrics_jupyter_notebooks`) or long."""
    return ("-" in comp_key) or ("_" in comp_key) or (len(comp_key) >= 12)


def detect_fork_families(names: list[str]) -> dict:
    """Group repos that look like per-author copies of one project and quantify the
    inflation. A family = a distinctive <component> owned by recurring authors.

    Purely name-pattern based (no history/content). Precision-first: a shared
    component is a family ONLY when all three hold, so ordinary distinct services
    that merely share a common word are left alone:
      1. the component is DISTINCTIVE (multi-word/long — see `_distinctive_component`);
         a bare common word like `management`/`flux`/`carts` can never anchor a
         family, no matter how many repos share it;
      2. it is owned by >=2 distinct AUTHOR-LIKE leads (empty/qualifier leads like
         `all`/`devops`/`config` don't count — see `_GENERIC_LEADS`);
      3. at least one of those leads is a RECURRING OWNER — a token that leads >=2
         distinct components in the set (a person who cloned several projects). A
         lead tied to exactly one component is a domain qualifier, not an author.
    This keeps genuine per-author copies (isaac/khmayes/valentinl, where isaac
    recurs across two benchmarks) while dropping shared-stem false positives
    (`config-management` vs `assessment-management`, `foo-user-management` vs
    `bar-user-management`). Tradeoff: a per-author family on a single common word
    (hypothetical `alice-carts`/`bob-carts`) is intentionally NOT flagged, since at
    scale that shape is dominated by coincidental shared English words. Returns
    source/consolidated/redundant counts and the family list."""
    groups: dict[str, list[tuple[str, str]]] = {}   # component -> [(leading, name)]
    singletons: list[str] = []
    for name in names:
        base = _strip_company_prefix(name)
        tokens = [t for t in base.split("-") if t]
        if len(tokens) >= 2:
            leading, component = tokens[0], "-".join(tokens[1:])
        else:
            leading, component = "", base
        comp_key = component.lower()
        substantial = (len(comp_key) >= 4 and not comp_key.isdigit()
                       and comp_key not in _GENERIC_COMPONENTS)
        if substantial:
            groups.setdefault(comp_key, []).append((leading.lower(), name))
        else:
            singletons.append(name)

    # A recurring owner leads >=2 distinct components across the whole set — the
    # signature of a person cloning several projects, vs. a one-off domain token.
    lead_components: dict[str, set[str]] = {}
    for comp_key, members in groups.items():
        for lead, _ in members:
            if lead and lead not in _GENERIC_LEADS:
                lead_components.setdefault(lead, set()).add(comp_key)

    families = []
    consolidated = 0
    for comp_key, members in groups.items():
        # Only AUTHOR-LIKE leads count toward a family; qualifier/empty leads
        # (`all-flux`, bare `flux`, `config-management`) are shared-stem noise.
        real_leads = {lead for lead, _ in members
                      if lead and lead not in _GENERIC_LEADS}
        has_recurring_owner = any(len(lead_components.get(lead, ())) >= 2
                                  for lead in real_leads)
        if (_distinctive_component(comp_key) and len(members) >= 2
                and len(real_leads) >= 2 and has_recurring_owner):
            families.append({
                "component": comp_key,
                "count": len(members),
                "members": sorted(n for _, n in members),
            })
            consolidated += 1   # the whole family collapses to one logical repo
        else:
            consolidated += len(members)   # distinct repos that merely share a stem
    consolidated += len(singletons)

    source = len(names)
    redundant = source - consolidated
    families.sort(key=lambda f: f["count"], reverse=True)
    return {
        "source_repo_count": source,
        "consolidated_repo_count": consolidated,
        "redundant_repo_count": redundant,
        "redundancy_fraction": round(redundant / source, 4) if source else 0.0,
        "fork_families": families,
    }


def collect_score_files(paths: list[str]) -> list[Path]:
    files: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            files.extend(sorted(p.glob("*.json")))
        elif p.exists():
            files.append(p)
        else:
            sys.stderr.write(f"warning: path not found, skipping: {p}\n")
    return files


def load_repo_scores(files: list[Path]) -> tuple[list[dict], dict]:
    """Return (results, evidence). Inputs may be raw score.py results or sealed
    bundles (the default); sealed inputs are unwrapped for aggregation and embedded
    whole as evidence so the org bundle carries each repo's re-derivation chain."""
    seen: set[str] = set()
    repos: list[dict] = []
    evidence: dict = {}
    for f in files:
        try:
            data = sealing.load_json(f)
        except (json.JSONDecodeError, ValueError):
            sys.stderr.write(f"warning: not valid JSON, skipping: {f}\n")
            continue
        result = sealing.unwrap_result(data)
        ov = result.get("overall_score")
        if not isinstance(ov, (int, float)):
            sys.stderr.write(f"warning: missing/invalid overall_score, skipping: {f}\n")
            continue
        name = result.get("repo_name") or str(f)
        if name in seen:
            continue
        seen.add(name)
        # Stamp the resolved identifier back onto the result so the rollup ROW and the
        # evidence key are always the same string. Without this, a bundle missing
        # repo_name yields a row with a null name while evidence is keyed by the file
        # path — breaking the org coverage check and per-repo embedded lookups in
        # verify.py (which key on the row's repo_name).
        result["repo_name"] = name
        repos.append(result)
        evidence[name] = data
    return repos, evidence


def aggregate(repos: list[dict]) -> dict:
    if not repos:
        return {"error": "no valid per-repo score files found"}

    rows = []
    for i, r in enumerate(repos):
        loc = r.get("total_loc") or 0
        # Every row gets a stable non-empty identifier. load_repo_scores already
        # stamps one (repo_name or file path); this fallback also covers direct
        # callers, so an unnamed demo/fork row is never silently dropped from
        # demo_repo_count / padding — and verify.py, which recomputes from these same
        # rows, stays consistent by construction.
        rows.append({
            "repo_name": r.get("repo_name") or f"__unnamed_repo_{i}",
            "overall_score": float(r.get("overall_score", 0.0)),
            # Always derive the letter from the numeric score with score.py's
            # thresholds — do NOT trust a sealed overall_grade that may disagree with
            # its score (grade drives org tables + distribution + report.py).
            "overall_grade": grade_for(float(r.get("overall_score", 0.0))),
            "total_loc": loc,
            "is_monorepo": bool(r.get("is_monorepo")),
            "classes": [c.get("name") for c in r.get("classes", [])],
            "capacity": r.get("capacity"),
            "mining_rank": r.get("mining_rank"),
            "yield_capacity": r.get("yield_capacity"),
            "is_likely_demo": bool(r.get("is_likely_demo")),
        })

    scores = [row["overall_score"] for row in rows]
    weights = [row["total_loc"] if row["total_loc"] else 1 for row in rows]
    weight_total = sum(weights)
    org_score = sum(s * w for s, w in zip(scores, weights)) / weight_total

    # Class mix: repo count and LOC per class. Use each class's per-component
    # size_loc (not the repo's full total_loc) so a multi-class monorepo doesn't
    # count its whole LOC under every class. Classes missing size_loc split the
    # remainder of total_loc (sealing.resolve_class_sizes), not a full even share.
    class_repo_count: dict[str, int] = {}
    class_loc: dict[str, float] = {}
    for r in repos:
        classes = r.get("classes", []) or []
        rloc = float(r.get("total_loc") or 0)
        sizes = sealing.resolve_class_sizes(classes, rloc)
        raw = sum(s or 0 for s in sizes)
        # Reconcile per-class LOC to the repo's authoritative total_loc so the org
        # class mix never diverges from the footprint:
        #  - sizes summing ABOVE total_loc (over-specified) are scaled down to it,
        #    so class totals can't exceed the org's total_loc;
        #  - sizes summing BELOW total_loc leave a positive remainder of orphan
        #    (unclassified) LOC, recorded so the mix reflects the full footprint.
        # total_loc unknown (0) -> use sizes as-is (no scaling, no orphan).
        scale = (rloc / raw) if (rloc and raw > rloc) else 1.0
        seen_in_repo: set[str] = set()
        for c, size in zip(classes, sizes):
            cname = c.get("name")
            # Count each class at most once per repository (a monorepo can carry
            # several components of the same class); loc still sums every component.
            if cname not in seen_in_repo:
                class_repo_count[cname] = class_repo_count.get(cname, 0) + 1
                seen_in_repo.add(cname)
            class_loc[cname] = class_loc.get(cname, 0.0) + (size or 0) * scale
        orphan = rloc - min(raw, rloc) if rloc else 0.0
        if orphan > 0:
            class_loc["unclassified"] = class_loc.get("unclassified", 0.0) + orphan
    class_loc = {k: round(v) for k, v in class_loc.items()}

    ranked = sorted(rows, key=lambda x: x["overall_score"], reverse=True)

    # Task-mining ranking: the org's expected good-task yield, and the order to mine
    # in. `yield_capacity` (summed from the actual candidate inventory) is the headline
    # and is preferred whenever a repo carried one; the legacy `mining_rank`
    # (overall_score x capacity) is the fallback for repos scored before the candidate
    # miners existed. Ranking by mining_rank while the skill reports yield_capacity
    # meant the org table and the per-repo reports disagreed. Demo/template copies are
    # EXCLUDED either way — a scaffold/exercise repo yields ~0 genuine tasks.
    for row in rows:
        row["mining_score"] = mining_score(row)
    mining_rows = [row for row in rows
                   if row.get("mining_score") is not None and not row.get("is_likely_demo")]
    mining_ranked = sorted(mining_rows, key=lambda x: x["mining_score"], reverse=True)
    total_expected_yield = round(sum(row["mining_score"] for row in mining_rows), 2)
    demo_excluded_from_mining = sum(
        1 for row in rows if row.get("mining_score") is not None and row.get("is_likely_demo"))

    org_score = round(org_score, 4)

    # Repo-count inflation: (a) per-author duplicate FORKS and (b) DEMO/template
    # copies both pad the count with low-value repos. We report source vs
    # consolidated/substantive counts and an adjusted score that discounts the
    # padded fraction. org_score itself is left UNADJUSTED (both are reported).
    fork = detect_fork_families([row["repo_name"] or "" for row in rows])
    # Redundant fork copies = every family member except one representative each.
    redundant_names: set[str] = set()
    for fam in fork["fork_families"]:
        redundant_names.update(fam["members"][1:])
    # Guard against a demo row with no repo_name: a None in the set would make the
    # later sorted(demo_names) raise TypeError (None vs str) and abort org sealing.
    demo_names = {n for row in rows if row.get("is_likely_demo") and (n := row.get("repo_name"))}
    padded_names = redundant_names | demo_names          # union: never double-count
    source = fork["source_repo_count"]
    substantive = source - len(padded_names)
    padding_fraction = round(len(padded_names) / source, 4) if source else 0.0

    # Single penalty over the combined padded fraction (forks + demos).
    adjusted = org_score * (1.0 - FORK_PENALTY_WEIGHT * padding_fraction)
    adjusted = max(0.0, min(100.0, adjusted))
    adjusted_org_score = round(adjusted, 4)

    return {
        "org_score": org_score,
        # Grade on the 1-decimal value so the org letter matches how per-repo
        # scores are graded/displayed (org_score itself stays 4-dp for verify).
        "org_grade": grade_for(round(org_score, 1)),
        # Inflation-adjusted org score: penalizes duplicate forks AND demo/template
        # copies (the combined padded fraction). Base org_score is left unadjusted.
        "adjusted_org_score": adjusted_org_score,
        "adjusted_org_grade": grade_for(round(adjusted_org_score, 1)),
        "source_repo_count": source,
        "consolidated_repo_count": fork["consolidated_repo_count"],
        "substantive_repo_count": substantive,
        "redundant_repo_count": fork["redundant_repo_count"],
        "redundancy_fraction": fork["redundancy_fraction"],
        "demo_repo_count": len(demo_names),
        "demo_fraction": round(len(demo_names) / source, 4) if source else 0.0,
        "demo_excluded_from_mining": demo_excluded_from_mining,
        "padding_fraction": padding_fraction,
        "penalty_weight": FORK_PENALTY_WEIGHT,
        "fork_families": fork["fork_families"],
        "demo_repos": sorted(demo_names),
        "repo_count": len(rows),
        "monorepo_count": sum(1 for row in rows if row["is_monorepo"]),
        "total_loc": sum(row["total_loc"] for row in rows),
        "total_expected_task_yield": total_expected_yield,
        "repos_with_capacity": len(mining_rows),
        "mining_ranked": [
            {"repo_name": row["repo_name"], "mining_score": row["mining_score"],
             "yield_capacity": row.get("yield_capacity"),
             "mining_rank": row["mining_rank"],
             "overall_score": row["overall_score"], "capacity": row["capacity"]}
            for row in mining_ranked
        ],
        "distribution": {
            "simple_mean": round(statistics.fmean(scores), 4),
            "size_weighted_mean": round(org_score, 4),
            "min": round(min(scores), 4),
            "max": round(max(scores), 4),
            "median": round(statistics.median(scores), 4),
            "stdev": round(statistics.pstdev(scores), 4) if len(scores) > 1 else 0.0,
        },
        "class_mix": {
            "repo_count_by_class": dict(sorted(class_repo_count.items(), key=lambda x: -x[1])),
            "loc_by_class": dict(sorted(class_loc.items(), key=lambda x: -x[1])),
        },
        "best_repos": ranked[:5],
        "worst_repos": ranked[-5:][::-1],
        "repos": rows,
    }


def run_batched(files: list[Path], out_dir: Path, batch_size: int,
                as_of: str | None, seal: bool) -> dict:
    """Process repos in batches of `batch_size`. Each batch becomes its own sealed
    bundle (embedding that batch's evidence) written as batch-NNN.json. A final
    summary.json rolls up ALL repos (exact flat numbers, from lightweight per-repo
    rows) and references the batch files by name + sha256 — it does NOT re-embed the
    heavy evidence, so the summary stays small even at tens of thousands of repos."""
    out_dir.mkdir(parents=True, exist_ok=True)
    n_batches = (len(files) + batch_size - 1) // batch_size
    all_results: list[dict] = []
    seen: set[str] = set()
    manifest: list[dict] = []
    written: list[Path] = []

    for i in range(n_batches):
        shard = files[i * batch_size:(i + 1) * batch_size]
        repos, evidence = load_repo_scores(shard)
        fresh = []
        for r in repos:
            name = r.get("repo_name")
            if name in seen:
                evidence.pop(name, None)
                continue
            seen.add(name)
            fresh.append(r)
        batch_result = aggregate(fresh)
        batch_obj = batch_result if not seal else sealing.build_bundle(batch_result, evidence, as_of)
        path = out_dir / f"batch-{i + 1:03d}.json"
        text = json.dumps(batch_obj, indent=2) + "\n"
        path.write_text(text, encoding="utf-8")
        written.append(path)
        manifest.append({
            "file": path.name,
            # SHA-256 of the file bytes — equals `sha256sum batch-NNN.json`, which is
            # the reviewer check documented in references/verification.md (detects a
            # swapped/edited batch). Each batch's own integrity.digest lives inside
            # the file for verify.py.
            "sha256": sealing.sha256_hex(text),
            "repo_count": len(fresh),
            "total_loc": batch_result.get("total_loc"),
            "batch_org_score": batch_result.get("org_score"),
        })
        all_results.extend(fresh)
        sys.stderr.write(f"  wrote {path.name} ({len(fresh)} repos)\n")

    summary_result = aggregate(all_results)
    summary_result["batch_count"] = n_batches
    summary_result["batch_size"] = batch_size
    # Summary evidence is the lightweight batch manifest (refs + digests), NOT the
    # per-repo signals — those live in the batch files. Keeps summary.json small.
    summary_obj = summary_result if not seal else sealing.build_bundle(
        summary_result, {"batches": manifest}, as_of)
    summary_path = out_dir / "summary.json"
    summary_path.write_text(json.dumps(summary_obj, indent=2) + "\n", encoding="utf-8")
    written.append(summary_path)
    return {"summary": summary_path, "written": written, "result": summary_result,
            "sealed_obj": summary_obj}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Aggregate per-repo quality scores into an org score (batched for scale).",
        epilog=(
            "Rolls up sealed per-repo bundles into a sealed org bundle with: org_score\n"
            "(size-weighted) AND adjusted_org_score (discounts fork + demo inflation),\n"
            "source/consolidated/substantive repo counts, class mix, and mining yield.\n\n"
            "  python aggregate_org.py <dir-of-sealed> --report org-sealed.json [--zip]\n"
            "  # >500 repos: --out-dir DIR [--batch-size N]  (batch files + summary.json)\n\n"
            "IN-HOUSE next steps:\n"
            "  python verify.py org-sealed.json --repo <trusted-checkout>   # tamper check\n"
            "  python report.py <dir-of-sealed> --report report.md          # grade table"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "paths", nargs="+",
        help="per-repo score.py outputs (sealed bundles or raw) and/or dirs of them.",
    )
    parser.add_argument("--report", help="Single-file output path (when not batching).")
    parser.add_argument("--out-dir", help="Directory for batched output (batch-NNN.json + summary.json).")
    parser.add_argument("--batch-size", type=int, default=500,
                        help="Batch when repo count exceeds this (default 500).")
    parser.add_argument("--as-of", help="generation timestamp recorded in the bundle.")
    parser.add_argument("--no-seal", action="store_true",
                        help="write raw rollups instead of sealed bundles (debug).")
    parser.add_argument("--zip", dest="do_zip", action="store_true",
                        help="also write a single .zip of the output (saves bytes).")
    args = parser.parse_args()

    seal = not args.no_seal
    files = collect_score_files(args.paths)
    if not files:
        print(json.dumps({"error": "no input files found"}))
        return 1

    # Batched path: more repos than batch_size AND an --out-dir to write into.
    if len(files) > args.batch_size and args.out_dir:
        out_dir = Path(args.out_dir).resolve()
        sys.stderr.write(
            f"Batching {len(files)} repos into batches of {args.batch_size} "
            f"-> {out_dir}\n")
        res = run_batched(files, out_dir, args.batch_size, args.as_of, seal)
        sr = res["result"]
        # Mirror the non-batched exit-code contract: a failed roll-up (no valid
        # repos) must return non-zero so CI/automation doesn't read it as success.
        if "error" in sr:
            print(json.dumps(sr))
            sys.stderr.write(f"ERROR: batched aggregation failed: {sr['error']}\n")
            return 1
        sys.stderr.write(f"\nSUMMARY FILE (download this and send it back): {res['summary']}\n")
        if seal:
            sys.stderr.write(f"  sha256: {res['sealed_obj']['integrity']['digest']}\n")
        sys.stderr.write(f"  {sr['repo_count']} repos across {sr['batch_count']} batch files\n")
        if args.do_zip:
            info = sealing.zip_paths(res["written"], out_dir.with_suffix(".zip"))
            sys.stderr.write(
                f"ZIP ARCHIVE (download this instead): {info['archive']}  "
                f"({info['zipped_bytes']:,} B, {info['ratio']:.1%} of {info['raw_bytes']:,} B)\n")
        return 0

    # Single-file path (<= batch_size, or no --out-dir).
    repos, evidence = load_repo_scores(files)
    if len(files) > args.batch_size:
        sys.stderr.write(
            f"warning: {len(files)} repos exceed batch-size {args.batch_size} but no "
            f"--out-dir given; writing a single (large) file. Pass --out-dir to batch.\n")
    result = aggregate(repos)
    output = result if (args.no_seal or "error" in result) else sealing.build_bundle(result, evidence, args.as_of)
    text = json.dumps(output, indent=2)
    if args.report:
        out = Path(args.report).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
        sys.stderr.write(f"\nRESULT FILE (download this and send it back): {out}\n")
        if seal and "error" not in result:
            sys.stderr.write(f"  sha256: {output['integrity']['digest']}\n")
        if args.do_zip:
            info = sealing.zip_paths([out], out.with_suffix(".zip"))
            sys.stderr.write(
                f"ZIP ARCHIVE (download this instead): {info['archive']}  "
                f"({info['zipped_bytes']:,} B, {info['ratio']:.1%} of {info['raw_bytes']:,} B)\n")
    else:
        print(text)
    return 0 if "error" not in result else 1


if __name__ == "__main__":
    sys.exit(main())
