"""Usage from the coding-tool logs already on this computer: Claude Code and Codex.

The logs hold whole conversations. Only numbers and labels are taken from them: token counts, model, time, session
id and the name of the project folder. Prompts, answers, commands and file contents are never stored or sent.

Claude Code writes one line per piece of a reply (text, each tool call), all with the reply's full usage, and a
resumed session copies earlier lines into a new file. So a reply is counted once, by its id, across all files.

Codex writes `token_usage_record` lines, one per response. Older versions only have running totals in
`token_count` events, which are also repeated when nothing was used, so the difference between totals is counted.
A forked session copies its parent's lines with new times; the family of sessions and the totals identify those.

This feeds `burnrate local`, which has its own database. Logs don't say whether a call was paid per token or
covered by a subscription, so mixing them into a database that is checked against real bills would mislead.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path

from pydantic import ValidationError

from burnrate.connectors.providers import resolve
from burnrate.schemas import EventIn

try:
    from compression import zstd  # Python 3.14+; Codex compresses its older logs
except ImportError:
    zstd = None

SOURCE = "local"
USER = "you"
WORKTREE = re.compile(r"[/\\]\.claude[/\\]worktrees[/\\]")
READ_ERRORS = (OSError, EOFError, *((zstd.ZstdError,) if zstd else ()))
CODEX_LINES = (b"session_meta", b"turn_context", b"token_usage_record", b"token_count")


@dataclass
class Found:
    events: dict[str, EventIn] = field(default_factory=dict)
    unreadable: int = 0  # files
    fast: int = 0  # replies in fast mode, which costs more than the list price used here


def claude_folders() -> list[Path]:
    custom = os.environ.get("CLAUDE_CONFIG_DIR")
    roots = [Path(p).expanduser() for p in custom.split(",") if p.strip()] if custom else [
        Path.home() / ".claude", Path.home() / ".config" / "claude"]
    return [r / "projects" for r in roots]


def codex_folders() -> list[Path]:
    root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    return [root / "sessions", root / "archived_sessions"]


@cache
def project_name(cwd: str | None) -> str:
    """The repository a session ran in, or its folder. Only the last part of the path is kept."""
    if not cwd:
        return "unknown"
    path = folder = Path(WORKTREE.split(cwd)[0])
    if path == Path.home():
        return "home folder"  # its name is usually the person's
    try:
        while folder not in (Path.home(), folder.parent):
            if (folder / ".git").exists():
                path = folder
                break
            folder = folder.parent
    except OSError:
        pass
    return path.name[:100] or "unknown"


def _lines(path: Path, needles: tuple[bytes, ...], found: Found) -> Iterator[dict]:
    """The JSON lines that contain one of `needles`. The rest, most of the file, is skipped without parsing."""
    compressed = path.suffix == ".zst"
    if compressed and not zstd:
        found.unreadable += 1
        return
    try:
        with zstd.open(path, "rb") if compressed else path.open("rb") as stream:
            for raw in stream:
                if any(n in raw for n in needles):
                    try:
                        line = json.loads(raw)
                    except ValueError:  # half-written, as the tool may be running
                        continue
                    if isinstance(line, dict):
                        yield line
    except READ_ERRORS:
        found.unreadable += 1


def _int(value) -> int:
    return max(0, value) if isinstance(value, int) else 0


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _modified(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _event(found: Found, key: str, since: datetime, **fields) -> None:
    try:
        event = EventIn(request_id=key, operation="coding_agent", environment="development", user_id=USER, **fields)
    except ValidationError:
        return
    if event.timestamp and event.timestamp >= since:
        found.events[key] = event


def read_claude_code(since: datetime, folders: list[Path] | None = None) -> Found:
    found = Found()
    files = {p: _modified(p) for f in (claude_folders() if folders is None else folders) for p in f.glob("**/*.jsonl")}
    recent = sorted((p for p, t in files.items() if t >= since.timestamp()), key=files.__getitem__)
    outputs: dict[str, int] = {}
    fast = set()
    for path in recent:
        project = None
        for line in _lines(path, (b'"usage"',), found):
            message = _dict(line.get("message"))
            usage, model = _dict(message.get("usage")), message.get("model")
            if line.get("type") != "assistant" or not message.get("id") or not usage or model == "<synthetic>":
                continue
            project = project or project_name(line.get("cwd"))
            key = f"claude-code:{message['id']}:{line.get('requestId') or ''}"[:128]
            output = _int(usage.get("output_tokens"))
            if outputs.get(key, -1) >= output:  # older versions logged a reply while it was still growing
                continue
            outputs[key] = output
            first = found.events.get(key)
            written = _int(usage.get("cache_creation_input_tokens"))
            if usage.get("speed") == "fast":
                fast.add(key)
            _event(
                found, key, since, timestamp=line.get("timestamp"), provider="anthropic", model=model or "unknown",
                project=first.project if first else project,
                feature="claude-code:subagent" if line.get("isSidechain") else "claude-code:main",
                trace_id=str(line.get("sessionId") or "")[:64] or None,
                input_tokens=_int(usage.get("input_tokens")),
                cached_input_tokens=_int(usage.get("cache_read_input_tokens")), cache_write_tokens=written,
                cache_write_1h_tokens=min(written, _int(_dict(usage.get("cache_creation"))
                                                        .get("ephemeral_1h_input_tokens"))),
                output_tokens=output,
            )
    found.fast = len(fast & found.events.keys())
    return found


def _codex_counts(usage: dict) -> tuple[int, int, int, int, int]:
    return tuple(_int(usage.get(k)) for k in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                                              "output_tokens", "reasoning_output_tokens"))


def read_codex(since: datetime, folders: list[Path] | None = None) -> Found:
    found = Found()
    files = [p for f in (codex_folders() if folders is None else folders)
             for pattern in ("**/*.jsonl", "**/*.jsonl.zst") for p in f.glob(pattern)]
    family: dict[str, str] = {}  # session -> the first session it was forked from
    seen: set[str] = set()
    # Every file is read, however old: a fork's copied lines are recognized by its parent's. Names start with the
    # date, so parents come first.
    for path in sorted(files, key=lambda p: p.name):
        session = project = model = hint = totals = None
        exact = False
        for line in _lines(path, CODEX_LINES, found):
            kind, body = line.get("type"), _dict(line.get("payload"))
            if kind == "session_meta":
                if session is None:  # a fork repeats its parent's, after its own
                    session = str(body.get("id") or path.stem)
                    parent = body.get("forked_from_id")
                    family[session] = family.get(parent, parent) if parent else session
                    project, hint = project_name(body.get("cwd")), body.get("model_provider")
                continue
            if kind == "turn_context":
                model = body.get("model") or model
                continue
            if kind == "token_usage_record" and body.get("response_id"):
                exact = True
                key, counts = f"codex:{body['response_id']}", _codex_counts(_dict(body.get("usage")))
                name = body.get("model") or model
            elif kind == "event_msg" and body.get("type") == "token_count" and not exact:
                info = _dict(body.get("info"))
                if not info.get("total_token_usage"):
                    continue
                now, before = _codex_counts(_dict(info["total_token_usage"])), totals
                totals = now
                counts = tuple(a - b for a, b in zip(now, before, strict=True)) if before else (-1,)
                if min(counts) < 0:  # the first total may include a parent's, and totals can start again
                    counts = _codex_counts(_dict(info.get("last_token_usage")))
                key, name = f"codex:{family.get(session, session)}:{':'.join(map(str, now))}", model
            else:
                continue
            key = key[:128]
            if not any(counts) or key in seen:
                continue
            seen.add(key)
            prompt, cached, written, output, reasoning = counts
            provider, name = resolve(name or "unknown", hint)
            _event(
                found, key, since, timestamp=line.get("timestamp"), provider=provider[:50], model=name[:120],
                project=project or "unknown", feature="codex", trace_id=(session or "")[:64] or None,
                input_tokens=max(0, prompt - cached - written), cached_input_tokens=cached, cache_write_tokens=written,
                output_tokens=output, reasoning_tokens=reasoning,
            )
    return found


def main(argv: list[str] | None = None) -> int:
    """Fill the configured database from the logs and print what was found. Run by `burnrate local`."""
    from burnrate.db import SessionLocal, init_db
    from burnrate.pricing import sync_registry
    from burnrate.services.ingest import ingest_events

    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=90)
    since = datetime.now(UTC) - timedelta(days=parser.parse_args(argv).days)
    claude, codex = read_claude_code(since), read_codex(since)
    events = [*claude.events.values(), *codex.events.values()]
    if events:
        init_db()
        with SessionLocal() as session:
            sync_registry(session)
            for i in range(0, len(events), 1000):
                ingest_events(session, events[i:i + 1000], source=SOURCE)
    json.dump({"claude_code": len(claude.events), "codex": len(codex.events), "fast": claude.fast,
               "unreadable": claude.unreadable + codex.unreadable}, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
