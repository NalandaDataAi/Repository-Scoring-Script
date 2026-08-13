#!/usr/bin/env python3
"""
inventory_report.py — merge miner outputs into the repo's task-candidate inventory
and compute the headline `yield_capacity`.

Usage:
    python inventory_report.py --input PATH [--input PATH ...] [options]
    python inventory_report.py --input-dir DIR [options]

Options:
    --input PATH        A miner or screener output JSON. Repeatable. Accepts any of:
                        a miner output {"strategy","repo","candidates":[...]}, a
                        screener output {"screened":[...]}, a bare list, or a plain
                        {"candidates":[...]} object.
    --input-dir DIR     Directory of *.json miner/screener outputs; all are added to
                        the --input list. (Named for a directory of miner outputs, not
                        a directory of tasks — this is not the repo's `tasks_dir`.)
    --repo NAME         Repo name for the report header. Defaults to the `repo` field
                        of the first input that carries one.
    --env-fitness PATH  JSON {buildable, testable, env_fitness} — or a score.py sealed
                        bundle, or an excision_miner output carrying `env_probe`. A
                        repo that cannot be built or tested is an EVAL-infra dead end,
                        so this HARD-GATES yield_capacity to 0 no matter how good the
                        candidates look. Repeatable, and normally passed twice, because
                        no single file carries the whole gate: excision_miner's
                        `env_probe` is the only measured buildable/testable evidence in
                        the skill, while the 0-100 hygiene number comes from score.py.
                        An explicit buildable/testable in any input overrides the probe.
    --out PATH          Where to write the full inventory JSON
                        (default ./candidate_inventory.json).
    --report PATH       Where to write the human-readable markdown report
                        (default ./candidate_inventory.md).

Environment:
    None.

This is the skill's PRIMARY output. The old 0-100 hygiene grade is uncorrelated with
how many good tasks a repo actually yields (r ~= 0.08 vs delivered tasks); the signal
that matters is: how many long-horizon / nuanced / difficult candidates, anchored by a
deterministic verifier, can this repo yield? This script answers that concretely — a
ranked inventory of candidates (each with its source commits, difficulty, and
rationale) plus a single `yield_capacity` derived from them.

Two adjustments are applied before summing, both for the agent-proposal lanes
(`net_new`, `agentic`) and neither for the measured lanes:

  * A rated window. Only the top `_RATED_WINDOW` proposals per lane count toward
    yield_capacity. An LLM will emit as many proposals as you ask it for, so without
    this the headline would be a function of somebody's `--n` rather than of the repo,
    and two people scoring the same repo would disagree.
  * Geometric rank-decay inside that window. A model's twelfth idea is not as good as
    its first, and the score should say so.

The decayed value is written back into each row's `yield_contribution`, so
`yield_capacity` stays exactly the sum of the per-candidate numbers the report prints.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import candidates as cand

# How many proposals per agent-driven lane count toward the headline. A constant, not
# a flag: yield_capacity must describe the repo, not the invocation.
_RATED_WINDOW = 12

# Per-lane decay for agent proposals. net_new decays more gently than agentic because
# its candidates are checked for grounding and carry N assertable acceptance criteria;
# an agentic proposal carries neither. The measured lanes (excision, bug_repair,
# feature_tree) are not decayed at all — their counts are facts about the repo.
_DECAY = {"net_new": 0.85, "agentic": 0.75}


def _extract_candidates(obj) -> list[dict]:
    """Pull candidate dicts out of any accepted input shape.

    Deliberately does NOT read a screener's `dropped` list: dropping is what
    --drop-hackable / --drop-too-easy / --drop-ungrounded are for, and harvesting
    them back here silently undid the flags."""
    if isinstance(obj, list):
        return [c for c in obj if isinstance(c, dict) and "strategy" in c]
    if isinstance(obj, dict):
        out = []
        for key in ("screened", "candidates"):
            if isinstance(obj.get(key), list):
                out.extend(c for c in obj[key] if isinstance(c, dict) and "strategy" in c)
        return out
    return []


def _merge(inputs: list[dict]) -> dict[str, dict]:
    """Dedup candidates by id; a screened copy (hack_resistance.probed=True) wins
    over an unscreened one so we don't lose the probe verdict."""
    by_id: dict[str, dict] = {}
    for obj in inputs:
        for c in _extract_candidates(obj):
            cid = c.get("candidate_id") or cand.from_dict(c).candidate_id
            prev = by_id.get(cid)
            if prev is None:
                by_id[cid] = c
                continue
            prev_probed = prev.get("hack_resistance", {}).get("probed")
            cur_probed = c.get("hack_resistance", {}).get("probed")
            if cur_probed and not prev_probed:
                by_id[cid] = c
    return by_id


def _load_env_fitness(paths: list[str]) -> dict:
    """Read the build/test gate from one or more inputs.

    Takes a LIST because no single file carries the whole gate. score.py's bundle has
    the hygiene number and nothing measured about building or testing; the only measured
    buildable/testable evidence in this skill is excision_miner's `env_probe`. While the
    flag took one path, the documented workflow fed it the score bundle alone — so the
    gate had no producer and could not fire, which is the state this signature fixes.

    `buildable`/`testable` are tri-state: None means nobody could find out, which is
    reported as unknown rather than quietly assumed either way. The gate used to default
    to True and so never fired at all; then the producer collapsed "couldn't run the
    suite" into False and fired it on everything."""
    stated: dict = {}
    probe: dict = {}
    fitness = None
    for path in paths:
        data = json.loads(Path(path).read_text())
        # accept an explicit dict, a score.py sealed bundle, or an excision_miner env_probe
        result = data.get("result", data)
        for key in ("buildable", "testable"):
            if result.get(key) is not None and key not in stated:
                stated[key] = result[key]
        if not probe:
            probe = result.get("env_probe") or data.get("env_probe") or {}
        for key in ("env_fitness", "overall_score"):
            if fitness is None:
                fitness = result.get(key)
    # A suite observed green at HEAD implies the repo built to run it, so one probe
    # answers both. An explicit value in any input always wins over the inference.
    green = probe.get("green_at_head")
    return {
        "buildable": stated.get("buildable", green),
        "testable": stated.get("testable", green),
        "env_fitness": fitness,
        "known": bool(paths),
        # What the probe alone concluded, kept separate from the possibly-overridden
        # verdict above so its note is only ever used to explain its own finding.
        "probe_green": green,
        "env_note": str(probe.get("note") or ""),
    }


def _gated(env: dict) -> bool:
    """Only an explicit False gates — an unbuildable or genuinely red repo has to be
    repaired before it can be mined, and its anchors can't be trusted meanwhile.
    Unknown is not a failing grade: a runner we failed to install is our problem."""
    return env["buildable"] is False or env["testable"] is False


def _gate_reason(env: dict) -> str:
    """Why the gate fired, in words a human can act on.

    The probe's note is used only when the probe is what tripped the gate — an explicit
    buildable/testable in the input overrides the probe, and pairing that override with
    the probe's (contradictory) note would report the opposite of what happened. `env`
    may also be hand-assembled by a caller, so both keys are optional."""
    if env.get("probe_green") is False and env.get("env_note"):
        return env["env_note"]
    if env["testable"] is False:
        return "suite red at HEAD — repo needs repair before mining"
    if env["buildable"] is False:
        return "repo does not build"
    return ""


def _raw_contribution(row: dict, gated: bool) -> float:
    if gated:
        return 0.0
    # `is False` and not falsy: an inventory that was never screened has no `grounded`
    # key at all, and that must not zero it.
    if (row.get("screen") or {}).get("grounded") is False:
        return 0.0
    return cand.candidate_yield_contribution(cand.from_dict(row))


def _apply_lane_decay(enriched: list[dict]) -> int:
    """Rate the agent-proposal lanes on a windowed, decayed basis, in place.
    Returns how many candidates fell outside their lane's window."""
    unrated = 0
    for strategy, decay in _DECAY.items():
        lane = [r for r in enriched if r["strategy"] == strategy]
        # candidate_id tiebreak so equal contributions order reproducibly
        lane.sort(key=lambda r: (-r["yield_contribution"], r["candidate_id"]))
        for rank, row in enumerate(lane):
            if rank >= _RATED_WINDOW:
                row["yield_contribution"] = 0.0
                unrated += 1
            else:
                row["yield_contribution"] = round(row["yield_contribution"] * (decay ** rank), 3)
    return unrated


def build_inventory(candidate_dicts: list[dict], env: dict) -> dict:
    gated = _gated(env)
    enriched = []
    for d in candidate_dicts:
        row = dict(d)
        row["yield_contribution"] = _raw_contribution(d, gated)
        enriched.append(row)

    unrated = _apply_lane_decay(enriched)
    enriched.sort(key=lambda r: (-r["yield_contribution"], r["candidate_id"]))
    yield_capacity = round(sum(r["yield_contribution"] for r in enriched), 3)

    by_strategy: dict[str, int] = {}
    for r in enriched:
        by_strategy[r["strategy"]] = by_strategy.get(r["strategy"], 0) + 1

    def _count(pred) -> int:
        return sum(1 for r in enriched if pred(r))

    net_new = [r for r in enriched if r["strategy"] == "net_new"]

    return {
        "candidates": enriched,
        "yield_capacity": yield_capacity,
        "env_gated": gated,
        "env_gate_reason": _gate_reason(env),
        "rated_window": _RATED_WINDOW,
        "summary": {
            "total": len(enriched),
            "suite_red_at_head": env["testable"] is False,
            "by_strategy": by_strategy,
            "red_green_verified": _count(lambda r: r.get("test_anchor", {}).get("red_green_verified")),
            "hackable": _count(lambda r: r.get("hack_resistance", {}).get("hackable")),
            "ungrounded": _count(lambda r: (r.get("screen") or {}).get("grounded") is False),
            "too_easy": _count(lambda r: r.get("screen", {}).get("too_easy")),
            "shippable": _count(cand.is_shippable),
            "unrated_beyond_window": unrated,
            "net_new_count": len(net_new),
            "net_new_capacity": round(sum(r["yield_contribution"] for r in net_new), 3),
            "net_new_needs_verifier": sum(
                1 for r in net_new
                if cand.has_authorable_anchor(cand.sub_block(cand.TestAnchor, r.get("test_anchor")))
            ),
        },
    }


def _anchor_label(ta: dict) -> str:
    if ta.get("red_green_verified"):
        return "red→green"
    if ta.get("test_files"):
        return f"{len(ta['test_files'])} test file(s)"
    if ta.get("acceptance_criteria"):
        return f"{len(ta['acceptance_criteria'])} acceptance criteria (verifier to author)"
    return "no tests yet"


def _env_line(env: dict) -> str:
    def show(v):
        return "unknown" if v is None else str(v)
    line = f"- env fitness: buildable={show(env['buildable'])} testable={show(env['testable'])}"
    if env.get("env_fitness") is not None:
        line += f" (score {env['env_fitness']})"
    if env.get("env_note"):
        line += f" — {env['env_note']}"
    return line


def _md_report(repo: str, inv: dict, env: dict) -> str:
    s = inv["summary"]
    lines = [
        f"# Task-candidate inventory — `{repo}`",
        "",
        f"**yield_capacity: {inv['yield_capacity']}**"
        + (f"  _(HARD-GATED to 0 — {inv['env_gate_reason']})_" if inv["env_gated"] else ""),
        "",
        f"- candidates: **{s['total']}**  ({', '.join(f'{k}={v}' for k, v in sorted(s['by_strategy'].items())) or 'none'})",
        f"- red→green verified: **{s['red_green_verified']}**  ·  shippable: **{s['shippable']}**"
        f"  ·  hackable: {s['hackable']}  ·  too-easy: {s['too_easy']}  ·  ungrounded: {s['ungrounded']}",
        f"- net-new: **{s['net_new_count']}** proposed  ·  capacity {s['net_new_capacity']}"
        f"  ·  {s['net_new_needs_verifier']} awaiting an authored verifier",
        _env_line(env),
        "",
        f"_Agent-proposal lanes (net_new, agentic) are rated over their top "
        f"{inv['rated_window']} with rank-decay, so yield_capacity does not grow with how "
        f"many candidates were requested; {s['unrated_beyond_window']} fell outside the "
        f"window and contribute 0._",
        "",
        "## Top candidates",
        "",
    ]
    for r in inv["candidates"][:40]:
        d = r.get("difficulty", {})
        shas = ", ".join(x[:10] for x in r.get("source_commit_shas", [])[:4]) or "—"
        lines.append(
            f"### [{r['strategy']}] {r.get('why_interesting', r['candidate_id'])}\n"
            f"- id: `{r['candidate_id']}` · contribution: **{r['yield_contribution']}**\n"
            f"- difficulty: {d.get('complexity')} · logic_density={d.get('logic_density')} "
            f"· context_burden={d.get('context_burden')} · scope_loc={d.get('excision_scope_loc')}\n"
            f"- anchor: {_anchor_label(r.get('test_anchor', {}))} · commits: {shas}\n"
            f"- files: {', '.join(r.get('locus', {}).get('files', [])[:6]) or '—'}\n"
        )
    return "\n".join(lines)


def _spreadsheet_row(repo: str, inv: dict, env: dict) -> dict:
    s = inv["summary"]
    return {
        "repo": repo,
        "yield_capacity": inv["yield_capacity"],
        "candidates_total": s["total"],
        "candidates_by_strategy": s["by_strategy"],
        "red_green_verified_count": s["red_green_verified"],
        "shippable_count": s["shippable"],
        "hackable_count": s["hackable"],
        "ungrounded_count": s["ungrounded"],
        "too_easy_count": s["too_easy"],
        "net_new_count": s["net_new_count"],
        "net_new_capacity": s["net_new_capacity"],
        "net_new_needs_verifier": s["net_new_needs_verifier"],
        "env_fitness": env.get("env_fitness"),
        "env_buildable": env["buildable"],
        "env_testable": env["testable"],
        "suite_red_at_head": s["suite_red_at_head"],
        "env_gate_reason": inv["env_gate_reason"],
        "top_feature_summaries": [r.get("why_interesting", "")[:100] for r in inv["candidates"][:5]],
    }


def main() -> int:
    p = argparse.ArgumentParser(description="Merge miner outputs into a repo's task-candidate inventory.")
    p.add_argument("--input", action="append", default=[], help="A miner/screen output JSON (repeatable).")
    p.add_argument("--input-dir", help="Directory of *.json miner/screen outputs (added to --input).")
    p.add_argument("--repo", default="", help="Repo name for the report header.")
    p.add_argument("--env-fitness", action="append", default=[], metavar="PATH",
                   help="JSON with buildable/testable/env_fitness (or a score.py sealed "
                        "bundle, or an excision_miner env_probe). Repeatable — pass the "
                        "excision output for the measured gate and the score.py bundle "
                        "for the hygiene number.")
    p.add_argument("--out", default="candidate_inventory.json",
                   help="Where to write the inventory JSON (default ./candidate_inventory.json).")
    p.add_argument("--report", default="candidate_inventory.md",
                   help="Where to write the markdown report (default ./candidate_inventory.md).")
    args = p.parse_args()

    paths = list(args.input)
    if args.input_dir:
        paths.extend(str(pp) for pp in sorted(Path(args.input_dir).glob("*.json")))
    if not paths:
        p.error("provide at least one --input or --input-dir")

    inputs = [json.loads(Path(pp).read_text()) for pp in paths]
    repo = args.repo or next(
        (o.get("repo") for o in inputs if isinstance(o, dict) and o.get("repo")), "unknown"
    )
    env = _load_env_fitness(args.env_fitness)

    merged = list(_merge(inputs).values())
    inv = build_inventory(merged, env)
    inv["repo"] = repo
    inv["spreadsheet_row"] = _spreadsheet_row(repo, inv, env)

    out_json = Path(args.out)
    out_md = Path(args.report)
    for target in (out_json, out_md):
        target.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(inv, indent=2))
    out_md.write_text(_md_report(repo, inv, env))

    # stdout: the compact spreadsheet row + where the full artifacts landed
    print(json.dumps({
        "spreadsheet_row": inv["spreadsheet_row"],
        "inventory_json": str(out_json),
        "inventory_md": str(out_md),
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
