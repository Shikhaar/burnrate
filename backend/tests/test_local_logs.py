"""Reading Claude Code and Codex logs: each reply counted once, and no conversation text kept."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from burnrate.connectors import local_logs
from burnrate.connectors.local_logs import project_name, read_claude_code, read_codex
from burnrate.pricing import PriceBook, sync_registry
from burnrate.services.ingest import ingest_events

NOW = datetime.now(UTC).replace(microsecond=0)
SINCE = NOW - timedelta(days=30)
SECRET = "my secret prompt"


def at(minutes=0):
    return (NOW - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def write(path, *lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines) + "\n")
    return path


def reply(mid, output=100, minutes=10, session="s1", cwd="/work/shop", text=SECRET, usage=None, **line):
    return {
        "type": "assistant", "requestId": f"req_{mid}", "sessionId": session, "cwd": cwd, "timestamp": at(minutes),
        "gitBranch": SECRET, "isSidechain": False,
        "message": {"id": mid, "model": "claude-opus-5-6", "content": [{"type": "text", "text": text}], "usage": {
            "input_tokens": 10, "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 1000,
            "cache_creation": {"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 900},
            "output_tokens": output, **(usage or {})}}, **line}


def test_a_reply_is_counted_once_however_often_it_is_logged(tmp_path):
    write(tmp_path / "p" / "a.jsonl", {"type": "user", "message": {"content": f'{SECRET} "usage"'}},
          reply("m1"), reply("m1"), reply("m1"),  # one line per piece of the reply
          reply("m2", output=5), reply("m2", output=80),  # older versions logged it while it grew
          reply("m3", minutes=60 * 24 * 40),  # before the window
          {**reply("m4"), "message": {"id": "m4", "model": "<synthetic>", "usage": {"output_tokens": 0}}},
          '{"type":"assistant","message":{"usage":')  # still being written
    write(tmp_path / "p" / "b.jsonl", reply("m1", session="s2", cwd="/work/other"), reply("m5", session="s2"))
    write(tmp_path / "p" / "s1" / "subagents" / "x.jsonl", reply("m6", isSidechain=True))
    found = read_claude_code(SINCE, [tmp_path, tmp_path / "missing"])

    by_id = {k.split(":")[1]: e for k, e in found.events.items()}
    assert set(by_id) == {"m1", "m2", "m5", "m6"} and found.unreadable == found.fast == 0
    assert by_id["m2"].output_tokens == 80
    m1 = by_id["m1"]
    assert (m1.input_tokens, m1.cached_input_tokens, m1.cache_write_tokens, m1.cache_write_1h_tokens) == (
        10, 5000, 1000, 900)
    assert (m1.provider, m1.model, m1.project, m1.trace_id) == ("anthropic", "claude-opus-5-6", "shop", "s1")
    assert by_id["m6"].feature == "claude-code:subagent" and m1.feature == "claude-code:main"


def test_no_text_from_a_conversation_is_kept(tmp_path, session):
    write(tmp_path / "c" / "a.jsonl", reply("m1", cwd=f"/work/{SECRET} folder/shop"))
    write(tmp_path / "x" / "rollout-1.jsonl", *codex_session("t1"), record("r1", note=SECRET),
          {"type": "response_item", "payload": {"text": f"{SECRET} token_count"}})
    events = [*read_claude_code(SINCE, [tmp_path / "c"]).events.values(),
              *read_codex(SINCE, [tmp_path / "x"]).events.values()]
    assert len(events) == 2
    assert SECRET not in " ".join(e.model_dump_json() for e in events)


def test_fast_mode_is_pointed_out_because_it_costs_more(tmp_path):
    write(tmp_path / "a.jsonl", reply("m1", usage={"speed": "fast"}), reply("m2", usage={"speed": "standard"}))
    assert read_claude_code(SINCE, [tmp_path]).fast == 1


def test_cost_uses_the_hour_long_cache_price(tmp_path, session):
    sync_registry(session)
    write(tmp_path / "a.jsonl", reply("m1"))
    (event,) = read_claude_code(SINCE, [tmp_path]).events.values()
    ingest_events(session, [event], source=local_logs.SOURCE)
    price = PriceBook.from_session(session).resolve("anthropic", "claude-opus-5-6", NOW.date())
    cost = session.connection().exec_driver_sql("select total_cost_usd from event_costs").scalar()
    assert cost == pytest.approx((10 * price.input_per_mtok + 5000 * price.cached_rate + 100 * price.write_rate
                                  + 900 * 2 * price.input_per_mtok + 100 * price.output_per_mtok) / 1e6)


# Codex ---------------------------------------------------------------------------------------------------


def codex_session(sid, parent=None, provider="openai", model="gpt-6-sol", cwd="/work/api"):
    meta = {"id": sid, "cwd": cwd, "model_provider": provider, "base_instructions": {"text": SECRET}}
    return ({"timestamp": at(9), "type": "session_meta", "payload": {**meta, "forked_from_id": parent}},
            {"timestamp": at(9), "type": "turn_context", "payload": {"model": model, "cwd": cwd}})


def tokens(inp, cached, out, reasoning=0):
    return {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out,
            "reasoning_output_tokens": reasoning, "total_tokens": inp + out}


def record(rid, inp=1000, cached=600, out=50, **extra):
    return {"timestamp": at(8), "type": "token_usage_record",
            "payload": {"response_id": rid, "model": "gpt-6-luna", "usage": tokens(inp, cached, out, 20), **extra}}


def total(total_, last, minutes=8):
    return {"timestamp": at(minutes), "type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": tokens(*total_), "last_token_usage": tokens(*last)}, "rate_limits": None}}


def usage_of(found):
    return sorted((e.input_tokens, e.cached_input_tokens, e.output_tokens) for e in found.events.values())


def test_codex_records_are_used_when_there_are_any(tmp_path):
    write(tmp_path / "2026" / "rollout-1.jsonl", *codex_session("t1"),
          record("r1"), total((1000, 600, 50), (1000, 600, 50)),
          record("r2", inp=2000, cached=1500), total((3000, 2100, 100), (2000, 1500, 50)))
    found = read_codex(SINCE, [tmp_path])
    assert usage_of(found) == [(400, 600, 50), (500, 1500, 50)]
    e = found.events["codex:r1"]
    assert (e.provider, e.model, e.project, e.feature, e.trace_id, e.reasoning_tokens) == (
        "openai", "gpt-6-luna", "api", "codex", "t1", 20)


def test_codex_totals_from_older_versions(tmp_path):
    parent = write(tmp_path / "rollout-1.jsonl", *codex_session("t1"),
                   total((1000, 600, 50), (1000, 600, 50)),
                   total((1000, 600, 50), (1000, 600, 50)),  # only the rate limits changed
                   {"timestamp": at(8), "type": "event_msg", "payload": {"type": "token_count", "info": None}},
                   total((3000, 2100, 90), (2000, 1500, 40)),
                   total((3500, 2100, 95), (2000, 1500, 40)))  # spent outside the conversation: `last` is stale
    # A fork copies the parent's lines, with new times, then goes its own way.
    copied = [json.loads(x) for x in parent.read_text().splitlines()]
    write(tmp_path / "rollout-2.jsonl", codex_session("t2", parent="t1")[0],
          *[{**x, "timestamp": at(1)} for x in copied], total((4500, 3000, 100), (1000, 900, 5), minutes=1))
    # A fork that only refers to its parent starts from the parent's totals.
    write(tmp_path / "rollout-3.jsonl", *codex_session("t3", parent="t1"),
          total((3600, 2150, 99), (100, 50, 4)), total((10, 0, 1), (10, 0, 1)))
    found = read_codex(SINCE, [tmp_path])
    assert usage_of(found) == sorted([(400, 600, 50), (500, 1500, 40), (500, 0, 5), (100, 900, 5), (50, 50, 4),
                                      (10, 0, 1)])
    assert sum(e.trace_id == "t1" for e in found.events.values()) == 3


def test_codex_with_another_provider_is_not_priced_as_openai(tmp_path):
    write(tmp_path / "rollout-1.jsonl", *codex_session("t1", provider="ollama", model="qwen3"),
          total((10, 0, 5), (10, 0, 5)))
    (event,) = read_codex(SINCE, [tmp_path]).events.values()
    assert (event.provider, event.model) == ("ollama", "qwen3")


@pytest.mark.skipif(not local_logs.zstd, reason="needs Python 3.14")
def test_codex_compresses_its_older_logs(tmp_path):
    plain = write(tmp_path / "plain", *codex_session("t1"), record("r1"))
    (tmp_path / "rollout-1.jsonl.zst").write_bytes(local_logs.zstd.compress(plain.read_bytes()))
    assert set(read_codex(SINCE, [tmp_path]).events) == {"codex:r1"}


def test_unreadable_files_are_counted_not_fatal(tmp_path):
    (tmp_path / "rollout-1.jsonl.zst").write_bytes(b"not really compressed")
    write(tmp_path / "rollout-2.jsonl", *codex_session("t1"), record("r1"))
    found = read_codex(SINCE, [tmp_path])
    assert (len(found.events), found.unreadable) == (1, 1)


def test_projects_are_named_after_the_repository(tmp_path, monkeypatch):
    repo = tmp_path / "shop"
    (repo / ".git").mkdir(parents=True)
    (repo / "web" / "app").mkdir(parents=True)
    assert project_name(str(repo / "web" / "app")) == "shop"
    assert project_name(str(repo / ".claude" / "worktrees" / "happy-cat" / "web")) == "shop"
    assert project_name("/gone/scripts") == "scripts"
    monkeypatch.setenv("HOME", str(tmp_path))
    project_name.cache_clear()
    assert project_name(str(tmp_path)) == "home folder"
    assert project_name(None) == "unknown"


def test_folders_follow_each_tools_own_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "c"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "x"))
    assert local_logs.claude_folders() == [tmp_path / "c" / "projects"]
    assert local_logs.codex_folders() == [tmp_path / "x" / "sessions", tmp_path / "x" / "archived_sessions"]
