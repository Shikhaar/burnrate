from datetime import date
from types import SimpleNamespace

import pytest

from burnrate.models import PriceEntry
from burnrate.pricing import PriceBook, compute_cost


def ev(**kw):
    base = dict(provider="openai", model="gpt-4o", day=date(2026, 6, 1), input_tokens=0, cached_input_tokens=0,
                cache_write_tokens=0, cache_write_1h_tokens=0, output_tokens=0, provider_reported_cost_usd=None)
    return SimpleNamespace(**{**base, **kw})


def book(*entries):
    return PriceBook([PriceEntry(id=i, **e) for i, e in enumerate(entries, 1)])


GPT4O = dict(provider="openai", model="gpt-4o", input_per_mtok=2.5, output_per_mtok=10.0,
             cached_input_per_mtok=1.25, cache_write_per_mtok=None, effective_from=date(2025, 1, 1))


def test_cost_splits_input_cached_and_output():
    c = compute_cost(ev(input_tokens=1_000_000, cached_input_tokens=1_000_000, output_tokens=500_000), book(GPT4O))
    assert c.input_cost_usd == pytest.approx(2.5)
    assert c.cached_input_cost_usd == pytest.approx(1.25)
    assert c.output_cost_usd == pytest.approx(5.0)
    assert c.total_cost_usd == pytest.approx(8.75)
    assert c.method == "priced"


def test_hour_long_cache_writes_cost_twice_the_input_price_at_anthropic():
    claude = dict(provider="anthropic", model="claude-opus-5-6", input_per_mtok=4.0, output_per_mtok=20.0,
                  cached_input_per_mtok=0.2, cache_write_per_mtok=5.0, effective_from=date(2025, 1, 1))
    call = dict(provider="anthropic", model="claude-opus-5-6", cache_write_tokens=1_000_000)
    assert compute_cost(ev(**call), book(claude)).cache_write_cost_usd == pytest.approx(5.0)
    c = compute_cost(ev(**call, cache_write_1h_tokens=750_000), book(claude))
    assert c.cache_write_cost_usd == c.total_cost_usd == pytest.approx(0.25 * 5 + 0.75 * 8)
    # The same rule when tokens are priced in bulk, which is how forecasts and savings do it.
    price = book(claude).resolve("anthropic", "claude-opus-5-6", date(2026, 1, 1))
    assert price.cost(0, 0, 1_000_000, 0, 750_000) == pytest.approx(c.total_cost_usd)
    # Nobody else publishes such a rule, so their writes keep the one listed rate.
    other = ev(cache_write_tokens=1_000_000, cache_write_1h_tokens=1_000_000)
    assert compute_cost(other, book({**GPT4O, "cache_write_per_mtok": 3.0})).total_cost_usd == pytest.approx(3.0)


def test_dated_snapshot_resolves_by_longest_prefix():
    mini = {**GPT4O, "model": "gpt-4o-mini", "input_per_mtok": 0.15}
    b = book(GPT4O, mini)
    assert b.resolve("openai", "gpt-4o-mini-2024-07-18", date(2026, 1, 1)).model == "gpt-4o-mini"
    assert b.resolve("openai", "gpt-4o-2024-08-06", date(2026, 1, 1)).model == "gpt-4o"


def test_price_versions_apply_by_effective_date():
    cut = {**GPT4O, "input_per_mtok": 1.0, "effective_from": date(2026, 3, 1)}
    b = book(GPT4O, cut)
    assert b.resolve("openai", "gpt-4o", date(2026, 2, 28)).input_per_mtok == 2.5
    assert b.resolve("openai", "gpt-4o", date(2026, 3, 1)).input_per_mtok == 1.0


def test_unknown_model_falls_back_to_provider_reported_cost():
    c = compute_cost(ev(model="mystery-1", provider_reported_cost_usd=0.42), book(GPT4O))
    assert c.method == "provider_reported" and c.total_cost_usd == pytest.approx(0.42)
    assert compute_cost(ev(model="mystery-1"), book(GPT4O)).method == "unpriced"


def test_missing_cache_rate_bills_cached_tokens_at_input_rate():
    no_cache = {**GPT4O, "cached_input_per_mtok": None}
    c = compute_cost(ev(cached_input_tokens=1_000_000), book(no_cache))
    assert c.cached_input_cost_usd == pytest.approx(2.5)


def test_same_money_across_dimensions_is_one_incident():
    from burnrate.services.anomalies import group_incidents

    def a(dim, key, cost, base, date="2026-10-29"):
        return {"date": date, "dimension": dim, "key": key, "cost_usd": cost, "baseline_usd": base, "related": []}

    out = group_incidents([
        a("project", "support", 65, 27),     # +38 — same excess as the feature
        a("model", "sonnet", 58, 20),        # +38
        a("feature", "triage", 58, 20),      # +38 -> primary (most specific)
        a("model", "gpt-5", 90, 30),         # +60 — a different incident
        a("feature", "triage", 58, 20, date="2026-10-28"),
    ])
    primary = next(i for i in out if i["key"] == "triage" and i["date"] == "2026-10-29")
    assert sorted(primary["related"]) == ["model:sonnet", "project:support"]
    assert {(i["dimension"], i["key"], i["date"]) for i in out} == {
        ("feature", "triage", "2026-10-29"), ("model", "gpt-5", "2026-10-29"), ("feature", "triage", "2026-10-28")}


def test_registry_file_accepts_dated_versions_per_model(tmp_path):
    from burnrate.pricing import load_registry_file
    f = tmp_path / "prices.yaml"
    f.write_text(
        "defaults: {effective_from: '2025-01-01'}\n"
        "models:\n"
        "  google:\n"
        "    g-1: {input: 1, output: 2}\n"
        "    g-2:\n"
        "      - {input: 1, output: 2}\n"
        "      - {input: 3, output: 4, effective_from: '2026-12-01'}\n"
    )
    rows = {(r["model"], r["effective_from"]): r["input_per_mtok"] for r in load_registry_file(f)}
    assert rows == {("g-1", date(2025, 1, 1)): 1.0, ("g-2", date(2025, 1, 1)): 1.0, ("g-2", date(2026, 12, 1)): 3.0}


def test_bundled_registry_has_no_duplicate_versions():
    from burnrate.pricing import load_registry_file
    keys = [(r["provider"], r["model"], r["effective_from"]) for r in load_registry_file()]
    assert len(keys) == len(set(keys))


def test_promotional_and_scheduled_prices_switch_on_their_date(session):
    book = PriceBook.from_session(session)
    sol = [book.resolve("openai", "gpt-5.6-sol", d).output_per_mtok for d in (date(2026, 11, 30), date(2026, 12, 1))]
    assert sol == [20.0, 30.0]
    carbon = [book.resolve("google", "gemini-4-carbon", d).cache_write_per_mtok
              for d in (date(2027, 1, 11), date(2027, 1, 12))]
    assert carbon == [None, 5.0]


def test_savings_tips_cover_current_models_and_point_at_models_still_sold(session):
    from burnrate.services import insights

    book = PriceBook.from_session(session)
    for provider, large in insights.LARGE_MODELS.items():
        small = book.resolve(provider, insights.SMALL_MODEL[provider], date.today())
        assert small is not None
        for model in large:
            price = book.resolve(provider, model, date.today())
            assert price is not None, f"{model} has no price"
            assert small.input_per_mtok < price.input_per_mtok and small.output_per_mtok < price.output_per_mtok, model


def test_light_traffic_on_a_current_model_gets_a_tip(session):
    from burnrate.schemas import EventIn
    from burnrate.services import insights
    from burnrate.services.ingest import ingest_events

    ingest_events(session, [EventIn(provider="anthropic", model="claude-opus-5-6", project="p", feature="tag",
                                    input_tokens=1500, output_tokens=300) for _ in range(1200)])
    (tip,) = [i for i in insights.generate(session) if i["kind"] == "model_downgrade"]
    assert "claude-haiku-5-5" in tip["title"]
    # 1200 calls: $14.40 on Opus 5.6 against $0.36 on Haiku 5.5.
    assert tip["estimated_monthly_savings_usd"] == pytest.approx(14.04)


def test_price_check_reports_only_real_disagreements(session):
    from sqlalchemy import select

    from burnrate.models import PriceEntry
    from burnrate.services.price_check import compare

    theirs = [{"id": "openai", "models": [
        {"id": "gpt-4o", "prices": {"input_mtok": 2.5, "output_mtok": 12, "cache_read_mtok": 1.25}},
        {"id": "gpt-5.6-sol", "prices": [
            {"prices": {"input_mtok": 4, "output_mtok": 20}},
            {"constraint": {"start_date": "2026-12-01"}, "prices": {"input_mtok": 5, "output_mtok": 30}},
            {"constraint": {"start_time": "00:30:00Z"}, "prices": {"input_mtok": 1, "output_mtok": 1}}]},
        {"id": "not-in-burnrate", "prices": {"input_mtok": 1}}]},
        {"id": "google", "models": [{"id": "gemini-3.1-pro-preview", "prices": {
            "input_mtok": {"base": 2, "tiers": [{"start": 200000, "price": 4}]}, "output_mtok": 12}}]}]
    result = compare(list(session.scalars(select(PriceEntry))), theirs, date(2026, 12, 24))
    assert result["compared"] == 3
    assert result["differences"] == [{"provider": "openai", "model": "gpt-4o", "rate": "output", "burnrate": 10.0,
                                      "genai_prices": 12.0}]
