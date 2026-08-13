#!/usr/bin/env python3
"""
agent_io.py — the one way this skill talks to a headless Claude Code agent.

Library module, not a CLI. Three callers need the same three things — spawn
`claude -p` against a repo, pull JSON out of whatever the model actually said,
and read a repo's HEAD sha — and each had grown its own copy with slightly
different error handling and a different `--allowedTools` spelling. This is that
code, once.

Every failure mode (no CLI on PATH, timeout, non-zero exit, unparseable output)
returns `(None, note)` rather than raising, because a miner that dies because one
subprocess hiccupped is worse than a miner that reports zero candidates and says
why.

Auth is the subprocess's own business: Claude Code reads ANTHROPIC_API_KEY (or a
logged-in session) from the environment it inherits. Nothing here accepts, logs,
or persists a key. Commands are always built as argv lists — never a shell string
— so a repo path or symbol name can't be read as shell syntax.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

_HEAD_SHA_TIMEOUT = 30


def head_sha(repo: Path) -> str:
    """Current HEAD sha, or "" if this isn't a git repo / git isn't available."""
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=_HEAD_SHA_TIMEOUT,
        )
    except (subprocess.SubprocessError, OSError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def extract_json(text: str):
    """Pull a JSON array/object out of possibly-prose, possibly-fenced model text.

    Tries a direct parse, then a fenced ```json block, then the widest [..]/{..}
    span. Returns the parsed value, or None if nothing parses."""
    if not text:
        return None
    text = text.strip()
    for chunk in _json_chunks(text):
        try:
            return json.loads(chunk)
        except (json.JSONDecodeError, ValueError):
            continue
    return None


def _json_chunks(text: str):
    yield text
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        yield fence.group(1).strip()
    for open_ch, close_ch in (("[", "]"), ("{", "}")):
        start = text.find(open_ch)
        end = text.rfind(close_ch)
        if 0 <= start < end:
            yield text[start:end + 1]


def build_cmd(prompt: str, tools: list[str], model: str | None = None,
              add_dir: Path | None = None) -> list[str]:
    """The exact argv used to invoke the agent. Pure, so callers can assert on the
    tool grant — `net_new_miner` withholding Bash is a load-bearing guarantee, not
    a preference, and a test has to be able to see it."""
    cmd = ["claude", "-p", prompt, "--output-format", "json"]
    if add_dir is not None:
        cmd += ["--add-dir", str(add_dir)]
    cmd += ["--allowedTools", " ".join(tools)]
    if model:
        cmd += ["--model", model]
    return cmd


def run_claude(prompt: str, cwd: Path, tools: list[str], timeout: int,
               model: str | None = None,
               add_dir: Path | None = None) -> tuple[str | None, str]:
    """Run one headless agent turn. Returns (model_text, note); model_text is None
    on any failure, and `note` always explains what happened."""
    cmd = build_cmd(prompt, tools, model=model, add_dir=add_dir)
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout,
        )
    except FileNotFoundError:
        return None, "claude CLI not found on PATH; is Claude Code installed?"
    except subprocess.TimeoutExpired:
        return None, f"claude agent timed out after {timeout}s"
    except OSError as e:
        return None, f"claude agent could not run: {e}"

    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()[:300]
        return None, f"claude exited {proc.returncode}: {detail}"

    envelope = extract_json(proc.stdout)
    if isinstance(envelope, dict) and isinstance(envelope.get("result"), str):
        return envelope["result"], "agent completed"
    return proc.stdout, "agent completed (raw stdout; no json envelope)"
