#!/usr/bin/env python3
"""
verify.py — re-derive and tamper-check a sealed repo-quality-score bundle, for the
methodology owner to run on TRUSTED infrastructure (not in the third-party env).

Usage:
    python verify.py <sealed-bundle.json> [--repo <path>] [--tolerance F]

Positional arguments:
    sealed-bundle.json  A bundle produced by seal.py and returned by the third party.

Options:
    --repo PATH         Path to a trusted checkout of the scored repository (re-clone
                        at the bundle's recorded head_sha first). When given, the
                        verifier re-runs repo_stats.py / git_stats.py here and diffs
                        the re-collected signals against the bundle's embedded signals.
                        Without it, only the digest, tool-version, and score-math
                        checks run.
    --tolerance F       Absolute tolerance for float comparisons (default 0.5).

Environment variables: none. Read-only, no network, no secrets.

WHY THIS IS THE TRUST ANCHOR:
    A self-contained client cannot prove its own integrity (it controls both the file
    and any digest it emits). So verification does not trust the returned digest — it
    RE-DERIVES: re-runs the deterministic collectors on a trusted checkout at the
    recorded commit and diffs, and recomputes the weighted score from the embedded
    per-dimension scores using THIS copy of the weights. Tampering with the headline
    number (score math) or the raw signals (re-collection diff) is caught here.

    What re-derivation cannot fully check: the agent-assigned dimension scores are
    judgment, not deterministic. Their plausibility is checked by spot-reading the
    embedded evidence strings and by re-scoring with a trusted agent run.

Exit code: 0 if all automatic checks PASS, 1 if any FAIL.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import sealing

SCRIPTS_DIR = Path(__file__).resolve().parent

_spec = importlib.util.spec_from_file_location("score", SCRIPTS_DIR / "score.py")
score = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(score)

# aggregate_org is the source of truth for the org rollup math (fork/demo inflation,
# adjusted score); reuse it so verify re-derives those the same way.
_aspec = importlib.util.spec_from_file_location("aggregate_org", SCRIPTS_DIR / "aggregate_org.py")
aggregate_org = importlib.util.module_from_spec(_aspec)
_aspec.loader.exec_module(aggregate_org)

# Stable (deterministic) signals to diff. recency_days is intentionally excluded
# (it depends on wall-clock at collection time).
STABLE_REPO_FIELDS = [
    "primary_language", "total_loc", "total_source_files", "test_spec_files",
    "god_files_over_500_loc", "god_files_over_1000_loc", "median_file_size_loc",
    "has_lint_config", "ci_present", "ci_runs_tests", "ci_runs_lint", "ci_runs_typecheck",
    "ci_has_deploy",
    "direct_runtime_deps", "direct_dev_deps", "hardcoded_secret_hits",
    "dep_audit_in_ci", "has_dockerfile", "has_docker_compose",
    "has_health_endpoint", "has_metrics",
]
STABLE_GIT_FIELDS = [
    "head_sha", "total_commits", "human_authors", "bot_commit_ratio",
    "conventional_rate_last_200", "tag_count", "first_commit", "last_commit",
]


def run_json(cmd: list[str]):
    """Run a collector and parse its JSON stdout. Raises RuntimeError on a non-zero
    exit or non-JSON output, so a failed re-collection is reported as a check
    failure rather than silently comparing against empty/garbage output."""
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"{Path(cmd[-2]).name} exited {p.returncode}: {p.stderr.strip()[:200]}")
    try:
        return json.loads(p.stdout)
    except (json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"{Path(cmd[-2]).name} produced non-JSON output: {exc}")


def find_evidence(bundle: dict):
    repo_stats = git_stats = None
    for obj in bundle.get("evidence", {}).values():
        if isinstance(obj, dict) and "total_loc" in obj and "class_signals" in obj:
            repo_stats = repo_stats or obj
        if isinstance(obj, dict) and "repo_stats" in obj and "confirmed_candidate_count" in obj:
            git_stats = git_stats or obj
    return repo_stats, git_stats


def cmp_fields(label, embedded, fresh, fields, tol, checks):
    for f in fields:
        a = embedded.get(f)
        b = fresh.get(f)
        ok = (abs(a - b) <= tol) if isinstance(a, (int, float)) and isinstance(b, (int, float)) else (a == b)
        checks.append((f"{label}.{f}", "PASS" if ok else "FAIL",
                       "" if ok else f"embedded={a!r} re-collected={b!r}"))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Re-derive and tamper-check a sealed bundle.",
        epilog=(
            "IN-HOUSE trust check. Recomputes the result from the bundle's embedded\n"
            "evidence and compares against the sealed values (detects tampering /\n"
            "cherry-picked scores). Run on TRUSTED infra, ideally against a checkout.\n\n"
            "  python verify.py sealed.json                      # digest + self-consistency\n"
            "  python verify.py org-sealed.json --repo <checkout>  # full re-derivation\n\n"
            "Then render a readable table:  python report.py <dir-of-sealed> --report report.md"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("bundle")
    parser.add_argument("--repo")
    parser.add_argument("--tolerance", type=float, default=0.5)
    args = parser.parse_args()

    bundle = json.loads(Path(args.bundle).read_text(encoding="utf-8", errors="ignore"))
    checks: list[tuple[str, str, str]] = []

    # 1. Integrity digest (change-detection): recompute over payload minus integrity.
    stated = bundle.get("integrity", {}).get("digest")
    recomputed = sealing.recompute_digest(bundle)
    checks.append(("integrity.digest",
                   "PASS" if stated == recomputed else "FAIL",
                   "" if stated == recomputed else f"stated={stated} recomputed={recomputed}"))

    # 2. Tool-version: did the client run unmodified scripts (vs our known-good copy)?
    ours = sealing.tool_version()["scripts_digest"]
    theirs = bundle.get("tool_version", {}).get("scripts_digest")
    checks.append(("tool_version.scripts_digest",
                   "PASS" if ours == theirs else "WARN",
                   "" if ours == theirs else f"ours={ours[:12]}.. bundle={str(theirs)[:12]}.. (client may have modified scripts, or version differs)"))

    result = bundle.get("result", {})
    is_org = "org_score" in result
    repo_stats_ev, git_stats_ev = find_evidence(bundle)

    # 3. Re-collection diff (needs a trusted checkout of a SINGLE repo).
    if is_org:
        # An org bundle embeds one sealed bundle PER repo; a single --repo can't
        # re-collect them all. Be explicit rather than silently skipping: the owner
        # extracts each per-repo bundle (under result.evidence) and verifies it with
        # its own --repo. See references/verification.md.
        checks.append(("re_collection", "SKIP",
                       "org bundle: re-collect per-repo — verify each embedded "
                       "bundle in `evidence` separately with its own --repo"))
    elif args.repo and (repo_stats_ev or git_stats_ev):
        try:
            if repo_stats_ev:
                fresh_rs = run_json(["python3", str(SCRIPTS_DIR / "repo_stats.py"), args.repo])
                cmp_fields("repo_stats", repo_stats_ev, fresh_rs, STABLE_REPO_FIELDS, args.tolerance, checks)
                # class signals (scalars + keyword-hit sets)
                ecs = (repo_stats_ev.get("class_signals") or {})
                fcs = (fresh_rs.get("class_signals") or {})
                for f in ["terraform_file_count", "k8s_manifest_count", "notebook_count",
                          "ui_component_file_count", "sql_file_count"]:
                    ok = ecs.get(f) == fcs.get(f)
                    checks.append((f"class_signals.{f}", "PASS" if ok else "FAIL",
                                   "" if ok else f"embedded={ecs.get(f)} re-collected={fcs.get(f)}"))
                # css_loc_ratio is a 0-1 float (frontend detection); compare with
                # tolerance, not exact equality.
                cmp_fields("class_signals", ecs, fcs, ["css_loc_ratio"], args.tolerance, checks)
                eh = {k: sorted(v) for k, v in (ecs.get("dep_keyword_hits") or {}).items()}
                fh = {k: sorted(v) for k, v in (fcs.get("dep_keyword_hits") or {}).items()}
                checks.append(("class_signals.dep_keyword_hits", "PASS" if eh == fh else "FAIL",
                               "" if eh == fh else "keyword hits differ"))
                e_env = bool(repo_stats_ev.get("env_files_committed"))
                f_env = bool(fresh_rs.get("env_files_committed"))
                checks.append(("repo_stats.env_files_committed(bool)", "PASS" if e_env == f_env else "FAIL",
                               "" if e_env == f_env else f"embedded={e_env} re-collected={f_env}"))
            if git_stats_ev:
                # Re-scan the SAME commit window the bundle used (analyzed_commits),
                # not the default 200 — otherwise a bundle sealed with a larger
                # --limit falsely mismatches on analyzed_commits/confirmed_candidate_count.
                gs_limit = git_stats_ev.get("analyzed_commits") or 200
                fresh_gs = run_json(["python3", str(SCRIPTS_DIR / "git_stats.py"), args.repo,
                                     "--limit", str(gs_limit)])
                cmp_fields("git_stats", git_stats_ev["repo_stats"], fresh_gs["repo_stats"],
                           STABLE_GIT_FIELDS, args.tolerance, checks)
                for f in ["confirmed_candidate_count", "analyzed_commits"]:
                    ok = abs((git_stats_ev.get(f) or 0) - (fresh_gs.get(f) or 0)) <= args.tolerance
                    checks.append((f"git_stats.{f}", "PASS" if ok else "FAIL",
                                   "" if ok else f"embedded={git_stats_ev.get(f)} re-collected={fresh_gs.get(f)}"))
        except RuntimeError as exc:
            checks.append(("re_collection", "FAIL", f"collector failed on --repo: {exc}"))
    elif args.repo:
        checks.append(("re_collection", "SKIP",
                       "no embedded repo_stats/git_stats evidence found in bundle"))
    else:
        checks.append(("re_collection", "SKIP", "no --repo given; signal re-derivation not run"))

    # 4. Score math: recompute overall from the embedded per-dimension scores.
    if "classes" in result and "overall_score" in result:
        sc = {"total_loc": result.get("total_loc"),
              "classes": [{"name": c["name"], "size_loc": c.get("size_loc"),
                           "dimensions": c.get("dimension_scores", {})} for c in result["classes"]]}
        # Carry through the effective monorepo-bonus params so the recompute matches
        # even when the original scoring used non-default overrides.
        for k in ("monorepo_bonus_per_extra_class", "monorepo_bonus_cap"):
            if k in result:
                sc[k] = result[k]
        gi = (git_stats_ev or {})
        # Reproduce capacity the same way it was scored: an explicit capacity
        # override (capacity_basis == "explicit_override") must be passed straight
        # through — rebuilding capacity_inputs from git_stats would yield a
        # different capacity/mining_rank and fail a legitimate sealed bundle.
        if result.get("capacity_basis") == "explicit_override" and isinstance(result.get("capacity"), (int, float)):
            sc["capacity"] = result["capacity"]
        elif gi:
            sc["capacity_inputs"] = {
                "confirmed_candidate_count": gi.get("confirmed_candidate_count"),
                "analyzed_commits": gi.get("analyzed_commits"),
                "total_commits": gi.get("repo_stats", {}).get("total_commits"),
            }
        recomputed_res = score.compute(sc)
        ok = abs(recomputed_res["overall_score"] - result["overall_score"]) <= args.tolerance
        checks.append(("score_math.overall_score", "PASS" if ok else "FAIL",
                       "" if ok else f"stated={result['overall_score']} recomputed={recomputed_res['overall_score']}"))
        # Grade must match the numeric score's threshold band (a sealed letter that
        # disagrees with its score would otherwise pass unnoticed).
        if result.get("overall_grade") is not None:
            want_g = aggregate_org.grade_for(round(result["overall_score"], 1))
            gok = result["overall_grade"] == want_g
            checks.append(("score_math.overall_grade", "PASS" if gok else "FAIL",
                           "" if gok else f"stated={result['overall_grade']} expected={want_g}"))
        # Also re-derive the ranking metrics when capacity data was available, so
        # mining_rank/capacity can't be edited and re-sealed without detection.
        for f in ("mining_rank", "capacity"):
            if f in result and recomputed_res.get(f) is not None:
                ok = abs((result.get(f) or 0) - (recomputed_res.get(f) or 0)) <= args.tolerance
                checks.append((f"score_math.{f}", "PASS" if ok else "FAIL",
                               "" if ok else f"stated={result[f]} recomputed={recomputed_res[f]}"))
        # Re-derive is_likely_demo from the embedded signals (repo_stats.demo_signals
        # + git_stats burst-copy) so a flipped sealed flag — which drives org yield
        # exclusion, demo/padding counts, and adjusted_org_score — is caught.
        if "is_likely_demo" in result and (repo_stats_ev or git_stats_ev):
            want_demo = bool(score.detect_demo(repo_stats_ev or {}, git_stats_ev or {})["is_likely_demo"])
            dok = bool(result.get("is_likely_demo")) == want_demo
            checks.append(("score_math.is_likely_demo", "PASS" if dok else "FAIL",
                           "" if dok else f"stated={result.get('is_likely_demo')} recomputed={want_demo}"))
    elif "org_score" in result:
        repos = result.get("repos", [])
        wtot = sum((r.get("total_loc") or 1) for r in repos) or 1
        # Round to 4 decimals to match aggregate_org's stored org_score precision
        # (rounding to 1 here caused legitimate bundles to fail at tolerance < ~0.05).
        recomputed_org = round(sum(r["overall_score"] * (r.get("total_loc") or 1) for r in repos) / wtot, 4)
        ok = abs(recomputed_org - result["org_score"]) <= args.tolerance
        checks.append(("score_math.org_score", "PASS" if ok else "FAIL",
                       "" if ok else f"stated={result['org_score']} recomputed={recomputed_org}"))
        # Org letter grades must match their (verified) numeric scores.
        for score_key, grade_key in (("org_score", "org_grade"),
                                     ("adjusted_org_score", "adjusted_org_grade")):
            if grade_key in result and isinstance(result.get(score_key), (int, float)):
                want_g = aggregate_org.grade_for(round(result[score_key], 1))
                gok = result[grade_key] == want_g
                checks.append((f"score_math.{grade_key}", "PASS" if gok else "FAIL",
                               "" if gok else f"stated={result[grade_key]} expected={want_g}"))
        # Cross-check each row against its embedded per-repo bundle so inflated rows
        # can't pass while the embedded bundles stay untouched. Batched summaries
        # carry a batch manifest (no per-repo evidence) and are verified per batch
        # file instead, so rows with no matching embedded bundle are simply skipped.
        ev = bundle.get("evidence", {}) or {}
        # For a non-batched org bundle (evidence holds per-repo bundles), rows must
        # correspond 1:1 with the embedded bundles — otherwise an editor could
        # inject a fake row or drop a repo to move the rollup without changing any
        # embedded bundle. (Batched summaries carry {"batches": ...}; skip them.)
        if ev and "batches" not in ev:
            row_names = {row.get("repo_name") for row in repos}
            ev_names = set(ev.keys())
            cov_ok = row_names == ev_names
            checks.append(("org_repo.coverage", "PASS" if cov_ok else "FAIL",
                           "" if cov_ok else
                           f"rows_without_evidence={sorted(row_names - ev_names)} "
                           f"evidence_without_row={sorted(ev_names - row_names)}"))
        # Each rollup row's own letter grade must match its numeric score (catches a
        # tampered row grade even when the numbers still agree with the embedded
        # bundle). Independent of embedded evidence, so it also covers batched rows.
        for row in repos:
            if row.get("overall_grade") is not None and isinstance(row.get("overall_score"), (int, float)):
                want = aggregate_org.grade_for(round(row["overall_score"], 1))
                gok = row["overall_grade"] == want
                checks.append((f"org_repo.{row.get('repo_name')}.row_grade",
                               "PASS" if gok else "FAIL",
                               "" if gok else f"row={row['overall_grade']} expected={want}"))
        for row in repos:
            emb = ev.get(row.get("repo_name"))
            if not isinstance(emb, dict):
                continue
            emb_res = sealing.unwrap_result(emb)
            # Compare every load-bearing field against the embedded bundle (the
            # source of truth): the org_score recompute reads total_loc and the
            # yield recompute reads mining_rank from the rows, so checking only
            # overall_score would let a tampered row stay internally consistent.
            for f in ("overall_score", "total_loc", "mining_rank", "yield_capacity"):
                es, rs = emb_res.get(f), row.get(f)
                if isinstance(es, (int, float)) and isinstance(rs, (int, float)):
                    ok = abs(es - rs) <= args.tolerance
                    checks.append((f"org_repo.{row.get('repo_name')}.{f}",
                                   "PASS" if ok else "FAIL",
                                   "" if ok else f"row={rs} embedded={es}"))
            # is_likely_demo drives yield exclusion + demo/padding counts, so a
            # flipped row flag must be caught against the embedded bundle.
            ed, rd = bool(emb_res.get("is_likely_demo")), bool(row.get("is_likely_demo"))
            checks.append((f"org_repo.{row.get('repo_name')}.is_likely_demo",
                           "PASS" if ed == rd else "FAIL",
                           "" if ed == rd else f"row={rd} embedded={ed}"))
            # The embedded per-repo grade must match its own score's band.
            eg, es2 = emb_res.get("overall_grade"), emb_res.get("overall_score")
            if eg is not None and isinstance(es2, (int, float)):
                want = aggregate_org.grade_for(round(es2, 1))
                checks.append((f"org_repo.{row.get('repo_name')}.overall_grade",
                               "PASS" if eg == want else "FAIL",
                               "" if eg == want else f"embedded={eg} expected={want}"))
        # Recompute the ranking total from the rows. Must mirror aggregate_org.py,
        # which ranks by yield_capacity when a repo has one and falls back to
        # mining_rank otherwise (hence the shared mining_score), and which EXCLUDES
        # is_likely_demo repos from the yield (a demo/scaffold yields ~0 real tasks);
        # summing every row would false-fail a legitimate bundle that scored demo repos.
        if "total_expected_task_yield" in result:
            ry = round(sum(s for s in (aggregate_org.mining_score(r) for r in repos
                                       if not r.get("is_likely_demo"))
                           if s is not None), 2)
            ok = abs(ry - (result.get("total_expected_task_yield") or 0)) <= args.tolerance
            checks.append(("score_math.total_expected_task_yield", "PASS" if ok else "FAIL",
                           "" if ok else f"stated={result['total_expected_task_yield']} recomputed={ry}"))

        # Re-derive the fork/demo INFLATION metrics from the rows (same math as
        # aggregate_org) so adjusted_org_score / padding / counts can't be edited in
        # the org result while rows + embedded bundles stay untouched.
        if "adjusted_org_score" in result:
            fork = aggregate_org.detect_fork_families([r.get("repo_name") or "" for r in repos])
            redundant_names = set()
            for fam in fork["fork_families"]:
                redundant_names.update(fam["members"][1:])
            # Mirror aggregate_org exactly: only truthy names count (a None/empty
            # repo_name must not enter demo_names, or the recomputed padding would
            # disagree with the sealed values).
            demo_names = {n for r in repos if r.get("is_likely_demo") and (n := r.get("repo_name"))}
            padded = redundant_names | demo_names
            src = fork["source_repo_count"]
            substantive = src - len(padded)
            padding_fraction = round(len(padded) / src, 4) if src else 0.0
            org_sc = result.get("org_score") or 0
            adjusted = round(max(0.0, min(100.0, org_sc * (1.0 - aggregate_org.FORK_PENALTY_WEIGHT * padding_fraction))), 4)
            expected = {
                "adjusted_org_score": adjusted,
                "padding_fraction": padding_fraction,
                "source_repo_count": src,
                "consolidated_repo_count": fork["consolidated_repo_count"],
                "substantive_repo_count": substantive,
                "redundant_repo_count": fork["redundant_repo_count"],
                "demo_repo_count": len(demo_names),
            }
            for k, want in expected.items():
                if k not in result:
                    continue
                got = result.get(k)
                ok = abs((got or 0) - want) <= args.tolerance if isinstance(want, float) else got == want
                checks.append((f"inflation.{k}", "PASS" if ok else "FAIL",
                               "" if ok else f"stated={got} recomputed={want}"))

    failed = [c for c in checks if c[1] == "FAIL"]
    print(f"{'CHECK':<42}{'RESULT':<7}DETAIL")
    print("-" * 80)
    for name, res, detail in checks:
        print(f"{name:<42}{res:<7}{detail}")
    print("-" * 80)
    verdict = "TAMPER DETECTED" if failed else "VERIFIED (all automatic checks passed)"
    print(f"VERDICT: {verdict}  ({len(failed)} FAIL, "
          f"{sum(1 for c in checks if c[1]=='WARN')} WARN, "
          f"{sum(1 for c in checks if c[1]=='PASS')} PASS)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
