#!/usr/bin/env python3
"""
sealing.py — shared sealing / integrity primitives for the repo-quality-score skill.

This is a LIBRARY module (no CLI). It is imported by score.py and aggregate_org.py
(which seal their output by default), by seal.py (manual / re-sealing CLI), and by
verify.py (so the canonicalization and digest are byte-for-byte identical on both
sides). Standard library only; reads no env vars and no secrets.

A "sealed bundle" wraps a scored result with everything needed to RE-DERIVE it on
trusted infrastructure:
  - generated_at   : ISO-8601 timestamp (so time-derived signals are reproducible)
  - tool_version   : SHA-256 fingerprint of the skill's scripts
  - provenance     : repo identity + git head_sha + commit counts/dates
  - evidence       : the raw repo_stats / git_stats signals (or nested per-repo
                     bundles, for an org rollup)
  - result         : the scored output
  - integrity      : a SHA-256 over the canonical payload — CHANGE-DETECTION ONLY,
                     not a trust anchor (a self-contained client can recompute it).
Trust comes from re-derivation (verify.py), not from this digest.
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "repo-quality-score/sealed/1"


def canonical(obj) -> str:
    """Stable serialization for digesting: sorted keys, compact, ASCII."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def tool_version() -> dict:
    """Fingerprint the skill's scripts so a verifier can tell whether the client ran
    unmodified code. Best-effort (a self-contained client could fake it); its real
    value is cross-checked against the verifier's own known-good copy."""
    scripts_dir = Path(__file__).resolve().parent
    files: dict[str, str] = {}
    for p in sorted(scripts_dir.glob("*.py")):
        try:
            files[p.name] = sha256_hex(p.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
    return {"algo": "sha256", "scripts_digest": sha256_hex(canonical(files)), "files": files}


def is_sealed(obj) -> bool:
    return isinstance(obj, dict) and obj.get("schema") == SCHEMA


def unwrap_result(obj):
    """Return the scored result whether `obj` is a sealed bundle or a raw result."""
    return obj["result"] if is_sealed(obj) else obj


def _looks_like_git_stats(obj) -> bool:
    return isinstance(obj, dict) and "repo_stats" in obj and "confirmed_candidate_count" in obj


def provenance_from_evidence(evidence: dict) -> list:
    """Pull the facts needed to re-clone and re-run (repo identity + HEAD). Looks one
    level into nested sealed bundles, so an org rollup inherits per-repo provenance."""
    prov = []
    for name, obj in evidence.items():
        if _looks_like_git_stats(obj):
            rs = obj["repo_stats"]
            prov.append({
                "source": name,
                "repo_path": obj.get("repo_path"),
                "head_sha": rs.get("head_sha"),
                "total_commits": rs.get("total_commits"),
                "first_commit": rs.get("first_commit"),
                "last_commit": rs.get("last_commit"),
            })
        elif is_sealed(obj):
            prov.extend(obj.get("provenance", []))
    return prov


def resolve_class_sizes(classes: list, total_loc) -> list:
    """LOC weight per class for monorepo rollups. Classes with an explicit size_loc
    keep it; classes missing one split the REMAINDER (total_loc - sum of known sizes)
    rather than each taking a full even share — so partial size_loc data doesn't
    over-weight the unspecified components. Falls back to an even split of total_loc
    (or 1.0 each) when nothing is known.

    Returns the raw per-class sizes; it does not invent an entry for orphan
    (unclassified) LOC. Scoring normalizes the monorepo rollup over Σ size (sum of
    these returned sizes) per scoring-math.md, so the component weights sum to 1 —
    orphan LOC (total_loc beyond the sum of explicit sizes) is NOT folded into the
    score; it is surfaced only in aggregate_org's loc_by_class report."""
    explicit = [c.get("size_loc") for c in classes]
    missing = [i for i, s in enumerate(explicit) if s is None]
    if not missing:
        return [float(s) for s in explicit]
    known = sum(float(s) for s in explicit if s is not None)
    if total_loc:
        share = max(0.0, float(total_loc) - known) / len(missing)
    else:
        share = 1.0
    return [float(s) if s is not None else share for s in explicit]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_bundle(result: dict, evidence: dict, generated_at: str | None = None) -> dict:
    """Wrap `result` + `evidence` into a sealed bundle with provenance and integrity."""
    payload = {
        "schema": SCHEMA,
        "generated_at": generated_at or now_iso(),
        "tool_version": tool_version(),
        "provenance": provenance_from_evidence(evidence),
        "evidence": evidence,
        "result": result,
    }
    digest = sha256_hex(canonical(payload))
    payload["integrity"] = {
        "algo": "sha256",
        "canonical": "json sort_keys compact ascii, over payload excluding this block",
        "digest": digest,
        "note": "change-detection only; trust comes from re-derivation (see verify.py)",
    }
    return payload


def recompute_digest(bundle: dict) -> str:
    """Digest of a bundle's payload excluding its own integrity block."""
    payload = {k: v for k, v in bundle.items() if k != "integrity"}
    return sha256_hex(canonical(payload))


def load_json(path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8", errors="ignore"))


def zip_paths(file_paths: list, archive_path) -> dict:
    """Compress the given files into one DEFLATE zip (JSON bundles shrink ~80-95%).
    Returns {archive, raw_bytes, zipped_bytes, ratio}. Files are stored flat (by
    basename) so the archive is self-contained and easy to unzip-and-verify."""
    archive = Path(archive_path)
    archive.parent.mkdir(parents=True, exist_ok=True)
    raw = 0
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in file_paths:
            p = Path(p)
            raw += p.stat().st_size
            z.write(p, arcname=p.name)
    zipped = archive.stat().st_size
    return {
        "archive": str(archive),
        "raw_bytes": raw,
        "zipped_bytes": zipped,
        "ratio": round(zipped / raw, 4) if raw else 0.0,
    }
