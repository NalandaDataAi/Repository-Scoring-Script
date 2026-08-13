#!/usr/bin/env python3
"""
report.py — render a human-readable Markdown quality report (score per repo +
overall org) from sealed score.py bundles. FOR IN-HOUSE USE (use case 2).

Letter grades (A–F) are NOT reported by default — the report shows numeric 0–100
scores only. Pass ``--grades`` to include the A–F letters (Grade column, org grade,
grade distribution). Grades always remain in the sealed bundle regardless.

This is the "in-house" companion to the sealed pipeline. The vendor path produces
sealed bundles and hands them back (scores never printed); in-house you then:

    python verify.py  <org-sealed.json> --repo <trusted-checkout>   # trust check
    python report.py  <dir-of-sealed-bundles>  --report report.md   # readable table

report.py does NOT recompute or re-grade — it only tabulates the results already
inside the sealed bundles (verify.py is what re-derives them). It reuses
aggregate_org.aggregate() for the org rollup, so the org score, adjusted score,
source/consolidated/substantive counts, and demo/fork inflation all match the
sealed org bundle.

Usage:
    python report.py <bundle-or-dir> ... [--report PATH] [--title TEXT] [--top N] [--grades]

Positional: one or more sealed per-repo bundles and/or directories of them (every
*.json directly inside a dir is read), exactly like aggregate_org.py.

Options:
    --report PATH   write Markdown here (default: stdout).
    --title  TEXT   report H1 title (default: "Repository Quality Report").
    --top    N      cap the per-repo table at the top N by score (default: all).
    --grades        include A–F letter grades. DEFAULT OFF — by default the report
                    shows numeric 0–100 scores only (no letter grades, no grade
                    distribution, no Grade column). The letters remain in the sealed
                    bundle; this flag only controls what the rendered report exposes.

Read-only, stdlib + local imports only. No network, no secrets.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aggregate_org as agg   # noqa: E402  (reuse collect/load/aggregate)


def _find_lang_commits(bundle: dict) -> tuple[str, object]:
    """Best-effort primary_language + real commit count from a bundle's embedded
    evidence (repo_stats / git_stats), identified by shape."""
    lang, commits = None, None
    for blob in (bundle.get("evidence") or {}).values():
        if not isinstance(blob, dict):
            continue
        if "class_signals" in blob or "demo_signals" in blob:
            lang = blob.get("primary_language") or lang
        rs = blob.get("repo_stats") if isinstance(blob.get("repo_stats"), dict) else None
        if rs and ("total_commits" in rs):
            commits = rs.get("total_commits")
    return lang or "—", commits if commits is not None else "—"


def _fmt(n):
    return f"{n:,}" if isinstance(n, (int, float)) else "—"


def _score(s):
    return f"{s:.1f}" if isinstance(s, (int, float)) else "—"


def build_markdown(org: dict, bundles_by_name: dict, title: str, top: int | None,
                   grades: bool = False) -> str:
    """Render the report. Letter grades (A–F) are omitted unless ``grades=True`` —
    numeric 0–100 scores are always shown; the A–F letters, grade distribution, and
    Grade column are opt-in (they stay in the sealed bundle regardless)."""
    rows = sorted(org.get("repos", []), key=lambda r: r.get("overall_score") or 0, reverse=True)

    def _g(letter: str | None) -> str:
        """' (A)' when grades are on, else ''."""
        return f" ({letter})" if (grades and letter) else ""

    L = []
    L.append(f"# {title}")
    L.append("")
    # ---- org summary ----
    L.append("## Organization summary")
    L.append("")
    L.append(f"- **Org score (size-weighted):** {_score(org.get('org_score'))}"
             f"{_g(org.get('org_grade'))}  — unadjusted")
    L.append(f"- **Adjusted org score:** {_score(org.get('adjusted_org_score'))}"
             f"{_g(org.get('adjusted_org_grade'))}  — after inflation penalty")
    L.append(f"- **Repos:** {org.get('source_repo_count')} source → "
             f"{org.get('consolidated_repo_count')} consolidated → "
             f"{org.get('substantive_repo_count')} substantive")
    # padding_fraction is the DEDUPED union of redundant forks and demos (a repo that
    # is both is counted once), so don't render it as "forks + demos = fraction".
    L.append(f"- **Inflation:** {org.get('padding_fraction')} of source is padding — "
             f"{org.get('redundant_repo_count')} redundant forks, "
             f"{org.get('demo_repo_count')} demo/template (overlap counted once)")
    dist = org.get("distribution", {})
    L.append(f"- **Distribution:** mean {_score(dist.get('simple_mean'))} · "
             f"median {_score(dist.get('median'))} · min {_score(dist.get('min'))} · "
             f"max {_score(dist.get('max'))} · stdev {_score(dist.get('stdev'))}")
    if grades:
        grade_dist = {g: 0 for g in ("A", "B", "C", "D", "F")}
        for r in rows:
            if r.get("overall_grade") in grade_dist:
                grade_dist[r["overall_grade"]] += 1
        L.append(f"- **Grade distribution (A/B/C/D/F):** "
                 f"{grade_dist['A']}/{grade_dist['B']}/{grade_dist['C']}/{grade_dist['D']}/{grade_dist['F']}")
    L.append(f"- **Total LOC:** {_fmt(org.get('total_loc'))}  ·  "
             f"**Expected task yield (demos excluded):** {_score(org.get('total_expected_task_yield'))}")
    L.append("")

    # ---- per-repo table ----
    # `top is None` = no cap (show all); an explicit --top N (incl. 0) caps to N.
    shown = rows if top is None else rows[:top]
    heading = "Repos by grade" if grades else "Repos by score"
    L.append(f"## {heading} ({len(shown)}{'' if top is None else f' of {len(rows)}'})")
    L.append("")
    if grades:
        L.append("| Rank | Repo | Grade | Score | Class(es) | Lang | LOC | Commits | Demo | Mining score |")
        L.append("|---:|---|:---:|---:|---|---|---:|---:|:---:|---:|")
    else:
        L.append("| Rank | Repo | Score | Class(es) | Lang | LOC | Commits | Demo | Mining score |")
        L.append("|---:|---|---:|---|---|---:|---:|:---:|---:|")
    for i, r in enumerate(shown, 1):
        name = r.get("repo_name") or "—"
        lang, commits = _find_lang_commits(bundles_by_name.get(name, {}))
        cls = "+".join(r.get("classes") or []) or "—"
        demo = "✓" if r.get("is_likely_demo") else ""
        grade_cell = f" {r.get('overall_grade') or '—'} |" if grades else ""
        L.append(f"| {i} | `{name}` |{grade_cell} "
                 f"{_score(r.get('overall_score'))} | {cls} | {lang} | {_fmt(r.get('total_loc'))} | "
                 f"{_fmt(commits)} | {demo} | {_score(r.get('mining_score', r.get('mining_rank')))} |")
    L.append("")

    # ---- inflation detail ----
    fams = org.get("fork_families") or []
    demos = org.get("demo_repos") or []
    if fams or demos:
        L.append("## Repo-count inflation")
        L.append("")
        if fams:
            L.append("**Fork families (per-author duplicates)**")
            L.append("")
            L.append("| Component | Copies | Members |")
            L.append("|---|---:|---|")
            for f in fams:
                L.append(f"| {f['component']} | {f['count']} | {', '.join(f['members'])} |")
            L.append("")
        if demos:
            L.append(f"**Demo / template / exercise copies ({len(demos)})**")
            L.append("")
            L.append(", ".join(f"`{d}`" for d in demos))
            L.append("")
    return "\n".join(L) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Render a Markdown score report (per repo + org) from sealed bundles. "
                    "Letter grades are omitted by default; pass --grades to include them.",
        epilog=(
            "USE CASES\n"
            "  Vendor (their environment) — produce sealed bundles, hand them back:\n"
            "    repo_stats.py <repo> > rs.json ; git_stats.py <repo> > gs.json\n"
            "    classify_repo.py rs.json --git-stats gs.json\n"
            "    score.py scores.json --report sealed.json --evidence rs.json --evidence gs.json\n"
            "    aggregate_org.py <dir-of-sealed> --report org-sealed.json   # then send org-sealed.json\n\n"
            "  In-house — verify trust, then read a table:\n"
            "    verify.py org-sealed.json --repo <trusted-checkout>\n"
            "    report.py <dir-of-sealed> --report report.md --title 'Acme Org'   # scores only\n"
            "    report.py <dir-of-sealed> --report report.md --grades             # add A-F letters\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("paths", nargs="+", help="sealed per-repo bundles and/or dirs of them")
    parser.add_argument("--report", help="write Markdown here (default: stdout)")
    parser.add_argument("--title", default="Repository Quality Report")
    parser.add_argument("--top", type=int, default=None, help="cap per-repo table at top N by score")
    parser.add_argument("--grades", action="store_true",
                        help="include A–F letter grades (default OFF: numeric scores only)")
    args = parser.parse_args()

    files = agg.collect_score_files(args.paths)
    repos, evidence = agg.load_repo_scores(files)
    if not repos:
        sys.stderr.write("no valid sealed bundles found\n")
        return 1
    org = agg.aggregate(repos)
    md = build_markdown(org, evidence, args.title, args.top, grades=args.grades)

    if args.report:
        out = Path(args.report).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md, encoding="utf-8")
        sys.stderr.write(f"wrote {out}\n")
    else:
        sys.stdout.write(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
