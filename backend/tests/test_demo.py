"""`burnrate demo`, and the dashboard served from the package."""

import json
import socket
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import burnrate.main as main
from burnrate import cli, demo
from burnrate.config import get_settings
from burnrate.models import Budget
from burnrate.schemas import EventIn
from burnrate.services import alerts, anomalies
from burnrate.services.ingest import ingest_events


@pytest.fixture
def built(tmp_path, monkeypatch):
    for name, text in {"index.html": "home", "explore.html": "explore page", "explore.txt": "data",
                       "404.html": "x"}.items():
        (tmp_path / name).write_text(text)
    (tmp_path / "explore").mkdir()  # Next.js puts a page's data in a folder of the same name
    (tmp_path.parent / "secret.html").write_text("outside")
    monkeypatch.setattr(main, "DASHBOARD", tmp_path)
    return TestClient(main.create_app())


def test_pages_open_directly_and_the_api_still_wins(built):
    assert built.get("/").text == "home"
    assert built.get("/explore?days=7").text == "explore page"
    assert built.get("/explore.txt").text == "data"
    assert built.get("/docs").status_code == 200
    assert built.get("/metrics").headers["content-type"].startswith("text/plain")
    for missing in ("/nope", "/nope.js", "/api/nope", "/../secret", "/%2e%2e/secret", "/..%2fsecret.html"):
        assert built.get(missing).status_code == 404, missing


def test_no_dashboard_in_the_package_means_api_only(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DASHBOARD", tmp_path / "missing")
    assert TestClient(main.create_app()).get("/").status_code == 404


def test_demo_ignores_real_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("BURNRATE_ALERT_WEBHOOK_URL", "https://hooks.example/LIVE")
    monkeypatch.setenv("burnrate_openai_admin_key", "sk-admin-LIVE")
    env = demo.environment(str(tmp_path))
    assert "LIVE" not in " ".join(v for k, v in env.items() if k.upper().startswith("BURNRATE_"))
    assert env["BURNRATE_DATABASE_URL"] == f"sqlite:///{tmp_path.as_posix()}/demo.db"
    assert "PATH" in env


def test_demo_never_opens_the_real_database(monkeypatch):
    monkeypatch.setattr(cli, "init_db", lambda: pytest.fail("the demo touched the configured database"))
    seen = []
    monkeypatch.setattr(demo, "run", lambda port, browser, days=None, plan=None: seen.append(
        (port, browser, days, plan)) or 0)
    assert cli.main(["demo", "--port", "9001", "--no-browser"]) == 0
    assert cli.main(["local", "--days", "7", "--plan-price", "25"]) == 0
    assert cli.main([]) == 0  # `burnrate` alone shows your own usage
    assert seen == [(9001, False, None, None), (8000, True, 7, 25.0), (8000, True, 90, None)]


@pytest.mark.parametrize("price", ["0", "-5", "nan", "free"])
def test_plan_price_must_be_a_real_price(price, capsys):
    with pytest.raises(SystemExit):
        cli.main(["local", f"--plan-price={price}"])
    assert "--plan-price" in capsys.readouterr().err


@pytest.fixture
def local_view(monkeypatch):
    monkeypatch.setattr(get_settings(), "local_view", True)
    monkeypatch.setattr(get_settings(), "plan_price_usd", 25.0)


def test_usage_on_a_plan_is_not_called_spend(client, session, local_view):
    """Nobody on a plan spent these amounts, so no label, alert or anomaly may say they did."""
    days = [EventIn(provider="anthropic", model="claude-opus-5-6", project="shop", output_tokens=n,
                    timestamp=datetime.now(UTC) - timedelta(days=ago))
            for ago, n in [(0, 5_000_000), *((d, 500_000) for d in range(1, 15))]]
    ingest_events(session, days)
    session.add(Budget(name="All", monthly_limit_usd=1.0))
    session.commit()
    meta = client.get("/api/meta", headers={"host": "localhost"}).json()
    assert meta["local"] is True and meta["plan_price_usd"] == 25
    texts = [a["message"] for a in anomalies.detect(session, 7)]
    assert texts and all("at API prices" in t for t in texts)
    texts += [f"{a.title} {a.detail}" for a in alerts._candidates(session)]
    assert any("Usage spike" in t for t in texts) and any("Budget exceeded" in t for t in texts)
    assert not [t for t in texts if "spen" in t.lower()]


@pytest.mark.parametrize("found, local", [
    ({"claude_code": 2, "codex": 1, "fast": 1, "unreadable": 0}, True),
    ({"claude_code": 0, "codex": 0, "fast": 0, "unreadable": 3}, False),  # then it falls back to example data
])
def test_what_the_logs_held_is_reported(found, local, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(demo.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=json.dumps(found)))
    assert demo._read_logs(str(tmp_path), {}, 90) is local
    out = capsys.readouterr().out
    assert "never your prompts" in out
    assert ("2 Claude Code and 1 Codex" in out and "fast mode" in out) if local else (
        "example data" in out and "Skipped 3" in out)


def test_local_view_refuses_other_websites(monkeypatch):
    """With no login, a site could point its own name at 127.0.0.1 and read the page's data."""
    monkeypatch.setenv("BURNRATE_LOCAL_VIEW", "true")
    get_settings.cache_clear()
    try:
        app = main.create_app()
        assert TestClient(app, base_url="http://127.0.0.1:8000").get("/healthz").status_code == 200
        assert TestClient(app, base_url="http://evil.example").get("/healthz").status_code == 400
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_demo_without_a_dashboard_says_what_to_do(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(demo, "DASHBOARD", tmp_path)
    assert demo.run() == 1
    assert "make demo" in capsys.readouterr().err


def test_port_of_a_demo_that_just_stopped_is_reused():
    with socket.socket() as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as uvicorn does; Linux needs it on both
        server.bind((demo.HOST, 0))
        server.listen()
        port = server.getsockname()[1]
        with socket.create_connection((demo.HOST, port)) as client:
            accepted, _ = server.accept()
            accepted.close()  # the server side closes first, which leaves the port waiting
            client.recv(1)
    assert demo.free_port(port) == port


@pytest.mark.parametrize("address", [demo.HOST, "0.0.0.0"])
def test_taken_port_falls_back_to_a_free_one(address):
    with socket.socket() as s:
        s.bind((address, 0))
        s.listen()
        taken = s.getsockname()[1]
        assert demo.free_port(taken) not in (0, taken)
