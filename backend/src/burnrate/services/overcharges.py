"""Where a provider's bill looks too high, with the evidence to ask about it.

Compares each itemized bill line with what the logged calls cost at list price, per model and day. A gap
alone proves nothing: calls that never reached Burnrate look the same on the total. So every finding says
how strong it is:

  wrong_rate       the bill is a steady multiple of the list price day after day, as a wrong rate would be
  uneven_gap       billed above list price, by an amount that changes from day to day, as missing logs would be
  no_calls_logged  billed for a model on days Burnrate saw no calls to it
  failed_calls     the bill fits much better if calls that failed were charged too

Only `wrong_rate` counts towards the amount to claim. Nothing here says a provider made a mistake; it says
which numbers don't add up and what to rule out first.
"""

from __future__ import annotations

import csv
import io
import statistics
from collections import defaultdict
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from burnrate.models import BilledCost, EventCost, UsageEvent
from burnrate.pricing import PriceBook
from burnrate.services.analytics import COST, REQUESTS, Window, _as_date, _base, _in, is_demo
from burnrate.services.price_changes import TOKEN_SUMS
from burnrate.services.reconciliation import BILLED_AT_SOURCE, TOLERANCE_PCT, listed_name

MIN_FINDING_USD = 1.0
MIN_DAY_USD = 0.01
STEADY_DAYS = 3  # a rate is only "steady" once it has repeated this often
STEADY_SPREAD = 0.03  # largest relative spread between days that still counts as one rate
MAX_MATCHES = 3
MAX_REQUEST_IDS = 50
STRENGTH = {"wrong_rate": "strong", "failed_calls": "ask", "uneven_gap": "check_first",
            "no_calls_logged": "check_first"}  # in the order the report lists them
ORDER = list(STRENGTH)

RULE_OUT = {
    "wrong_rate": "Check that Burnrate's price for this model is current, and that you log every call, not a sample. "
                  "Some options also cost more by design: very long prompts, priority or fast modes, regional "
                  "processing.",
    "uneven_gap": "The gap changes from day to day, which is what calls missing from Burnrate look like. Check that "
                  "every app using this model reports its calls before you ask about it.",
    "no_calls_logged": "An app, notebook or teammate may be using this model without Burnrate. Check which API key "
                       "was billed before you ask about it.",
    "failed_calls": "A call your app gave up on, such as a timeout, may still have finished on the provider's side, "
                    "and those are normally charged. Calls that returned an error are the ones to ask about.",
}
NOT_CLAIMED = ("Prices are the public list prices in Burnrate's price list. It doesn't know about discounts, "
               "commitments, long-prompt tiers, priority modes or regional prices.")


def _usage(session: Session, w: Window, book: PriceBook) -> dict[tuple[str, str], dict[date, dict]]:
    out: dict[tuple[str, str], dict[date, dict]] = defaultdict(dict)
    stmt = _in(_base(UsageEvent.provider, UsageEvent.model, UsageEvent.day, UsageEvent.status, EventCost.method,
                     COST, REQUESTS, *TOKEN_SUMS), w)
    for provider, model, d, status, method, cost, n, *tokens in session.execute(
        stmt.group_by(UsageEvent.provider, UsageEvent.model, UsageEvent.day, UsageEvent.status, EventCost.method)
    ):
        day = _as_date(d)
        row = out[(provider, listed_name(book, provider, model, day))].setdefault(
            day, {"requests": 0, "expected": 0.0, "failed": 0, "failed_usd": 0.0, "tokens": [0] * len(tokens),
                  "priced": True})
        row["requests"] += n
        row["expected"] += float(cost)
        row["priced"] &= method == "priced"
        row["tokens"] = [a + int(b or 0) for a, b in zip(row["tokens"], tokens, strict=True)]
        if status != "success":
            row["failed"] += n
            row["failed_usd"] += float(cost)
    return out


def _bills(session: Session, w: Window, book: PriceBook):
    """Token charges per (provider, model) and day, plus what can't be checked, per provider."""
    lines: dict[tuple[str, str], dict[date, float]] = defaultdict(lambda: defaultdict(float))
    itemized: dict[str, set[date]] = defaultdict(set)
    billed_days: dict[str, set[date]] = defaultdict(set)
    other: dict[str, float] = defaultdict(float)
    for provider, d, model, token_type, amount in session.execute(
        select(BilledCost.provider, BilledCost.day, BilledCost.model, BilledCost.token_type,
               func.sum(BilledCost.amount_usd))
        .where(BilledCost.day >= w.start, BilledCost.day <= w.end)
        .group_by(BilledCost.provider, BilledCost.day, BilledCost.model, BilledCost.token_type)
    ):
        day = _as_date(d)
        billed_days[provider].add(day)
        if model and token_type:
            itemized[provider].add(day)
            lines[(provider, listed_name(book, provider, model, day))][day] += float(amount)
        else:
            other[provider] += float(amount)
    return lines, itemized, billed_days, other


def _matches(book: PriceBook, provider: str, model: str, days: dict[date, dict], billed: float,
             used: set[str]) -> list[str]:
    """Other list prices that would give this bill for these tokens: another model's, or this one's on other dates."""
    found: dict[str, float] = {}
    for p in book.for_provider(provider):
        if p.model == model and all(book.resolve(provider, model, d) == p for d in days):
            continue
        cost = sum(p.cost(*row["tokens"]) for row in days.values())
        if cost and abs(billed / cost - 1) * 100 <= TOLERANCE_PCT:
            label = f"{model} from {p.effective_from.isoformat()}" if p.model == model else p.model
            found[label] = min(found.get(label, 1.0), abs(billed / cost - 1))
    # Likeliest first: the model's own price on another date, then a model you also use, then any other.
    return sorted(found, key=lambda k: (not k.startswith(f"{model} from "), k not in used, round(found[k], 3), k)
                  )[:MAX_MATCHES]


def _finding(kind: str, provider: str, model: str, amount: float, days: dict[date, dict], billed: dict[date, float],
             **extra) -> dict:
    return {
        "id": f"{kind}:{provider}:{model}", "kind": kind, "strength": STRENGTH[kind], "provider": provider,
        "model": model, "amount_usd": round(amount, 2),
        "expected_usd": round(sum(r["expected"] for r in days.values()), 2),
        "billed_usd": round(sum(billed.values()), 2),
        "requests": sum(r["requests"] for r in days.values()),
        "days": [{"date": d.isoformat(), "requests": days[d]["requests"] if d in days else 0,
                  "expected_usd": round(days[d]["expected"], 4) if d in days else 0.0,
                  "billed_usd": round(billed[d], 4)} for d in sorted(billed)],
        "ratio": None, "matches": [], "list_price": None, "failed_requests": None, "request_ids": [],
        "rule_out": RULE_OUT[kind], **extra,
    }


def find(session: Session, days: int, provider: str | None = None) -> dict:
    w = Window.last(days)
    book = PriceBook.from_session(session)
    usage = _usage(session, w, book)
    lines, itemized, billed_days, other = _bills(session, w, book)
    wanted = [p for p in sorted(billed_days) if provider in (None, p) and p not in BILLED_AT_SOURCE]

    findings, unpriced = [], []
    checked: dict[str, dict] = {p: {"expected": 0.0, "billed": 0.0} for p in wanted}
    for (p, model), bill in lines.items():
        if p not in checked:
            continue
        seen = {d: r for d, r in usage.get((p, model), {}).items() if d in itemized[p]}
        checked[p]["billed"] += sum(bill.values())
        checked[p]["expected"] += sum(r["expected"] for r in seen.values())

        silent = {d: a for d, a in bill.items() if d not in seen}
        if sum(silent.values()) >= MIN_FINDING_USD:
            findings.append(_finding("no_calls_logged", p, model, sum(silent.values()), {}, silent))

        if any(not r["priced"] for r in seen.values()):
            unpriced.append(f"{p}/{model}")  # no list price to hold the bill against
            continue
        over = {d for d, r in seen.items()
                if bill.get(d, 0.0) - r["expected"] >= MIN_DAY_USD
                and bill[d] > r["expected"] * (1 + TOLERANCE_PCT / 100)}
        # Charges can land on a neighbouring day, so an excess only counts as far as the whole window shows it.
        net = sum(bill.get(d, 0.0) - r["expected"] for d, r in seen.items())
        amount = min(sum(bill[d] - seen[d]["expected"] for d in over), net)
        if over and amount >= MIN_FINDING_USD:
            over_days, over_bill = {d: seen[d] for d in over}, {d: bill[d] for d in over}
            ratios = [bill[d] / seen[d]["expected"] for d in over if seen[d]["expected"]]
            steady = (len(ratios) >= STEADY_DAYS and len(ratios) == len(over)
                      and statistics.pstdev(ratios) / statistics.fmean(ratios) <= STEADY_SPREAD)
            price = book.resolve(p, model, max(over))
            findings.append(_finding(
                "wrong_rate" if steady else "uneven_gap", p, model, amount, over_days, over_bill,
                ratio=round(sum(over_bill.values()) / sum(r["expected"] for r in over_days.values()), 2)
                if steady else None,
                matches=_matches(book, p, model, over_days, sum(over_bill.values()),
                                 {m for q, m in usage if q == p}) if steady else [],
                list_price={"input_per_mtok": price.input_per_mtok, "cached_input_per_mtok": price.cached_rate,
                            "cache_write_per_mtok": price.write_rate, "output_per_mtok": price.output_per_mtok,
                            "effective_from": price.effective_from.isoformat()} if price else None,
            ))

        # Were failed calls charged? Compare the bill with both answers on the days that otherwise add up.
        rest = {d: r for d, r in seen.items() if d not in over and d in bill}
        failed = sum(r["failed_usd"] for r in rest.values())
        gap = sum(bill[d] - r["expected"] for d, r in rest.items())
        if failed >= MIN_FINDING_USD and abs(gap) * 2 < abs(gap + failed):
            hit = {d: r for d, r in rest.items() if r["failed"]}
            findings.append(_finding(
                "failed_calls", p, model, failed, hit, {d: bill[d] for d in hit},
                failed_requests=sum(r["failed"] for r in hit.values()),
                request_ids=_failed_ids(session, w, book, p, model, set(hit)),
            ))

    findings.sort(key=lambda f: (ORDER.index(f["kind"]), -f["amount_usd"]))
    by_strength: dict[str, float] = defaultdict(float)
    for f in findings:
        by_strength[f["strength"]] += f["amount_usd"]
    return {
        "period": {"start": w.start.isoformat(), "end": w.end.isoformat()},
        "claim_usd": round(by_strength["strong"], 2),
        "ask_usd": round(by_strength["ask"], 2),
        "check_first_usd": round(by_strength["check_first"], 2),
        "findings": findings,
        "providers": [{
            "provider": p, "expected_usd": round(v["expected"], 2), "billed_usd": round(v["billed"], 2),
            "days_checked": len(itemized[p]), "days_without_items": len(billed_days[p] - itemized[p]),
            "not_for_tokens_usd": round(other[p], 2),
        } for p, v in checked.items()],
        "unpriced_models": sorted(set(unpriced)),
        "note": NOT_CLAIMED,
        "demo": is_demo(session),
    }


def _failed_ids(session: Session, w: Window, book: PriceBook, provider: str, model: str, days: set[date]) -> list[dict]:
    rows = session.execute(
        _in(_base(UsageEvent.request_id, UsageEvent.timestamp, UsageEvent.status, UsageEvent.model, UsageEvent.day,
                  EventCost.total_cost_usd), w)
        .where(UsageEvent.provider == provider, UsageEvent.status != "success", UsageEvent.request_id.is_not(None),
               EventCost.total_cost_usd > 0)
        .order_by(EventCost.total_cost_usd.desc())
    )
    out = []
    for request_id, at, status, name, d, cost in rows:
        day = _as_date(d)
        if day in days and listed_name(book, provider, name, day) == model:
            out.append({"request_id": request_id, "at": at.isoformat(), "status": status, "cost_usd": round(cost, 6)})
            if len(out) == MAX_REQUEST_IDS:
                break
    return out


# --- The report -----------------------------------------------------------------------------------------------------

HEADING = {
    "wrong_rate": "Billed at a different rate",
    "failed_calls": "Failed calls that look charged",
    "uneven_gap": "Billed above list price, unevenly",
    "no_calls_logged": "Billed with no calls logged",
}
SECTION = (("strong", "Worth claiming"), ("ask", "Worth asking about"), ("check_first", "Check your own logs first"))


def _usd(n: float) -> str:
    return f"${n:,.2f}"


def _plain(v: str) -> str:
    """Names and ids come from outside, so keep them from being read as Markdown."""
    return "".join(c for c in str(v) if c.isprintable() and c not in "`|<>[]")


def explain(f: dict) -> str:
    n = len(f["days"])
    days = f"{n} day{'' if n == 1 else 's'}"
    if f["kind"] == "wrong_rate":
        text = (f"On {days} you were billed {f['ratio']:g}x the list price: {_usd(f['billed_usd'])} for calls that "
                f"cost {_usd(f['expected_usd'])}.")
        if f["matches"]:
            text += f" That is what the same tokens cost at the price of {' or '.join(map(_plain, f['matches']))}."
        return text
    if f["kind"] == "uneven_gap":
        return (f"On {days} you were billed {_usd(f['billed_usd'])} for calls that cost {_usd(f['expected_usd'])} at "
                "list price.")
    if f["kind"] == "no_calls_logged":
        return f"You were billed {_usd(f['billed_usd'])} on {days} when Burnrate saw no calls to this model."
    return (f"{f['failed_requests']:,} calls ended in an error or timeout. The bill fits better if they were charged, "
            f"which comes to {_usd(f['amount_usd'])}.")


def _message(report: dict, findings: list[dict]) -> list[str]:
    """A draft to send to the provider: only what was found, asked as a question."""
    lines = ["Hello,", "", f"We compared our usage logs with our bill for {report['period']['start']} to "
             f"{report['period']['end']} (UTC) and can't explain these charges:", ""]
    for f in findings:
        dates = f"{f['days'][0]['date']} to {f['days'][-1]['date']}"
        if f["kind"] == "wrong_rate":
            lines.append(f"- {_plain(f['model'])}, {dates}: billed {_usd(f['billed_usd'])}, but our logged tokens cost "
                         f"{_usd(f['expected_usd'])} at your list price ({f['ratio']:g}x). Difference: "
                         f"{_usd(f['amount_usd'])}.")
        else:
            lines.append(f"- {_plain(f['model'])}, {dates}: {f['failed_requests']:,} calls that returned an error or "
                         f"timed out look charged, about {_usd(f['amount_usd'])}.")
    return lines + ["", "Could you check these and credit anything charged by mistake? The daily figures and request "
                    "IDs are attached.",
                    "", "Thank you"]


def to_markdown(report: dict) -> str:
    out = ["# Billing check", "", f"{report['period']['start']} to {report['period']['end']} (UTC)", ""]
    if report["demo"]:
        out += ["**Made from Burnrate's example data. This is not a real bill, and no provider charged these "
                "amounts.**", ""]
    for p in report["providers"]:
        out.append(f"- **{_plain(p['provider'])}**: billed {_usd(p['billed_usd'])} for tokens, "
                   f"{_usd(p['expected_usd'])} at list price, over {p['days_checked']} itemized days.")
    if not report["findings"]:
        out += ["", "Nothing on these bills looks too high."]
    else:
        out += ["", f"**{_usd(report['claim_usd'])} worth claiming**, {_usd(report['ask_usd'])} worth asking about, "
                    f"{_usd(report['check_first_usd'])} to check in your own logs first."]
    for strength, title in SECTION:
        group = [f for f in report["findings"] if f["strength"] == strength]
        if not group:
            continue
        out += ["", f"## {title}"]
        for f in group:
            out += ["", f"### {_plain(f['provider'])} / {_plain(f['model'])}: {_usd(f['amount_usd'])}", "",
                    f"**{HEADING[f['kind']]}.** {explain(f)}", "", f"Rule out first: {f['rule_out']}", "",
                    "| Day | Calls logged | At list price | Billed |", "|---|---:|---:|---:|"]
            out += [f"| {d['date']} | {d['requests']:,} | {_usd(d['expected_usd'])} | {_usd(d['billed_usd'])} |"
                    for d in f["days"]]
            if f["request_ids"]:
                out += ["", f"The {len(f['request_ids'])} most expensive failed calls, as logged:", "",
                        "| Request ID | Time (UTC) | Result | Cost |", "|---|---|---|---:|"]
                out += [f"| {_plain(r['request_id'])} | {r['at'][:19].replace('T', ' ')} | {_plain(r['status'])} | "
                        f"${r['cost_usd']:.4f} |" for r in f["request_ids"]]
    for p in report["providers"]:
        ready = [f for f in report["findings"] if f["provider"] == p["provider"]
                 and f["strength"] in ("strong", "ask")]
        if ready:
            out += ["", f"## Draft message to {_plain(p['provider'])}", "",
                    *(f"> {line}".rstrip() for line in _message(report, ready))]
    out += ["", "## What this doesn't cover", "", f"- {report['note']}"]
    for p in report["providers"]:
        if p["not_for_tokens_usd"]:
            out.append(f"- {_plain(p['provider'])}: {_usd(p['not_for_tokens_usd'])} of charges that aren't for tokens, "
                       "or aren't itemized, have nothing to compare with.")
        if p["days_without_items"]:
            n = p["days_without_items"]
            out.append(f"- {_plain(p['provider'])}: {n} {'day has' if n == 1 else 'days have'} only a total, so not "
                       "checked.")
    if report["unpriced_models"]:
        out.append(f"- No list price for {', '.join(map(_plain, report['unpriced_models']))}.")
    return "\n".join(out) + "\n"


CSV_COLUMNS = ("provider", "model", "finding", "strength", "day", "calls_logged", "list_price_usd", "billed_usd",
               "difference_usd")


def _cell(v):
    """Spreadsheets run text that starts like a formula; a leading quote keeps it text."""
    return f"'{v}" if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def to_csv(report: dict) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for f in report["findings"]:
        for d in f["days"]:
            writer.writerow([_cell(v) for v in (
                f["provider"], f["model"], f["kind"], f["strength"], d["date"], d["requests"], d["expected_usd"],
                d["billed_usd"], round(d["billed_usd"] - d["expected_usd"], 4))])
    return buf.getvalue()
