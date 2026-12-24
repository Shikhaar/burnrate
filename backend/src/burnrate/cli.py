"""burnrate CLI: `burnrate <command>`."""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from sqlalchemy import select

from burnrate.db import SessionLocal, init_db
from burnrate.pricing import reprice, sync_registry
from burnrate.services.audit import record_audit


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="burnrate", description="Without a command, does the same as `local`.")
    sub = parser.add_subparsers(dest="cmd", metavar="command")

    sub.add_parser("init", help="Create tables and load the default price registry")

    lo = sub.add_parser("local", help="Open the dashboard on this computer's own Claude Code and Codex usage, or on "
                                      "example data if there is none")
    lo.add_argument("--days", type=int, default=90, help="How far back to read (default: 90)")
    lo.add_argument("--plan-price", type=_price, metavar="USD",
                    help="What your plan costs a month, e.g. 25, to show next to the API prices")
    d = sub.add_parser("demo", help="Try Burnrate on made-up data: opens the dashboard, touches nothing else")
    for x in (lo, d):
        x.add_argument("--port", type=int, default=8000, help="Default: 8000, or any free port if it's taken")
        x.add_argument("--no-browser", action="store_true", help="Print the address instead of opening it")

    s = sub.add_parser("seed", help="Load the deterministic demo dataset (replaces existing data)")
    s.add_argument("--days", type=int, default=90)

    k = sub.add_parser("create-key", help="Create an ingest API key")
    k.add_argument("name")

    sub.add_parser("list-keys", help="List ingest API keys with when each was last used")
    sub.add_parser("generate-secret-key", help="Print a new BURNRATE_SECRET_KEY for encrypting saved secrets")

    u = sub.add_parser("create-user", help="Create a dashboard login (login becomes required once one exists)")
    u.add_argument("email")
    u.add_argument("--name")
    u.add_argument("--role", choices=["superadmin", "admin", "member", "viewer"],
                   help="Default: superadmin if there's no super admin yet, otherwise admin")
    u.add_argument("--teams", help="Comma-separated teams this user may see (default: all). Not for admins.")
    u.add_argument("--password-stdin", action="store_true", help="Read the password from stdin instead of prompting")

    sub.add_parser("list-users", help="List dashboard users")

    sr = sub.add_parser("set-role", help="Change a user's role; `superadmin` hands the one super admin role over")
    sr.add_argument("email")
    sr.add_argument("role", choices=["superadmin", "admin", "member", "viewer"])

    rp = sub.add_parser("reset-password", help="Set a new password for a user and sign them out everywhere")
    rp.add_argument("email")
    rp.add_argument("--password-stdin", action="store_true")

    for cmd, help_ in (("disable-user", "Block a user from signing in and end their sessions"),
                       ("enable-user", "Let a disabled user sign in again")):
        x = sub.add_parser(cmd, help=help_)
        x.add_argument("email")

    r = sub.add_parser("revoke-key", help="Revoke an ingest API key immediately")
    r.add_argument("key", help="Key id from list-keys, or the full br_live_ key")

    p = sub.add_parser("pricing", help="Load a price registry YAML and reprice events")
    p.add_argument("file", type=Path, nargs="?")
    p.add_argument("--since", type=date.fromisoformat)

    sub.add_parser("check-prices", help="Compare the price list with genai-prices (downloads public data, changes "
                                        "nothing)")

    sub.add_parser("price-changes", help="Show announced price changes and what they add to your monthly bill")

    b = sub.add_parser("billing-check", help="Report where a provider's bill looks too high, with evidence to send")
    b.add_argument("--days", type=int, default=30)
    b.add_argument("--provider", help="Only this provider (default: every provider with a bill)")
    b.add_argument("--out", type=Path, help="File to write (default: print to the terminal)")
    b.add_argument("--csv", action="store_true", help="The daily figures as a CSV instead of the report")

    f = sub.add_parser("export-focus", help="Write usage and list cost as a FOCUS 1.5 CSV for FinOps tools")
    f.add_argument("--days", type=int, default=30)
    f.add_argument("--out", type=Path, help="File to write (default: print to the terminal)")
    f.add_argument("--include", action="append", choices=["customer", "user"], default=[],
                   help="Also tag rows with the customer or user, which identify people; repeat for both")
    f.add_argument("--estimate-as-billed", action="store_true",
                   help="Put the estimate in BilledCost and EffectiveCost too (not standard; double counts if the "
                        "provider's own bill is loaded as well)")

    c = sub.add_parser("sync", help="Pull billed costs (openai, anthropic, google), coding-tool usage (cursor, "
                                    "copilot), OpenRouter spend, or calls logged in an LLM gateway (litellm, "
                                    "langfuse)")
    c.add_argument("provider", choices=["openai", "anthropic", "google", "cursor", "copilot", "openrouter", "litellm",
                                        "langfuse", "all"])
    c.add_argument("--days", type=int, default=31)

    sub.add_parser("alerts", help="Evaluate budgets, anomalies, runaway runs and price rises, and send new alerts "
                                  "to the webhook")

    argv = sys.argv[1:] if argv is None else argv
    args = parser.parse_args(argv or ["local"])
    if args.cmd == "generate-secret-key":  # needs no database
        from burnrate.services.secrets import generate_key

        print(generate_key())
        print("Set it as BURNRATE_SECRET_KEY on the API and sync jobs. Keep it out of the database and backups.",
              file=sys.stderr)
        return 0
    if args.cmd in ("local", "demo"):  # these have their own database
        from burnrate import demo

        if args.cmd == "demo":
            return demo.run(args.port, not args.no_browser)
        return demo.run(args.port, not args.no_browser, args.days, args.plan_price)
    init_db()
    with SessionLocal() as session:
        sync_registry(session)
        if args.cmd == "init":
            print("Database ready.")
        elif args.cmd == "seed":
            from burnrate.seed import generate

            stats = generate(session, days=args.days)
            print(f"Seeded {stats['events']:,} events (${stats['estimated_cost_usd']:,.2f} estimated spend).")
        elif args.cmd == "create-key":
            from burnrate.models import ApiKey
            from burnrate.security import create_api_key, hash_key

            raw = create_api_key(session, args.name)
            key = session.scalar(select(ApiKey).where(ApiKey.key_hash == hash_key(raw)))
            record_audit(
                session,
                action="key.create",
                actor_type="cli",
                actor_email="server command",
                target_type="api_key",
                target_id=str(key.id) if key else None,
                details={"name": args.name, "prefix": key.prefix if key else None},
            )
            session.commit()
            print(raw)
            print("Store this key now; it cannot be shown again.", file=sys.stderr)
        elif args.cmd == "list-keys":
            from burnrate.security import list_api_keys

            keys = list_api_keys(session)
            if not keys:
                print("No API keys. Create one with `burnrate create-key <name>`.")
            for key in keys:
                print(_key_row(key))
        elif args.cmd == "revoke-key":
            from burnrate.security import find_api_key, revoke_api_key

            found = find_api_key(session, args.key)
            already_revoked = found is not None and found.revoked_at is not None
            key = revoke_api_key(session, args.key)
            if key is None:
                # Don't echo the argument: it may be a raw key.
                print("No matching key. Use the id from `burnrate list-keys` or the full key.", file=sys.stderr)
                return 1
            if already_revoked:
                print(f"Already revoked: {_key_row(key)}")
                return 0
            record_audit(
                session,
                action="key.revoke",
                actor_type="cli",
                actor_email="server command",
                target_type="api_key",
                target_id=str(key.id),
                details={"name": key.name, "prefix": key.prefix},
            )
            session.commit()
            print(f"Revoked: {_key_row(key)}")
        elif args.cmd in ("create-user", "list-users", "set-role", "reset-password", "disable-user",
                          "enable-user"):
            return _users(session, args)
        elif args.cmd == "pricing":
            added = sync_registry(session, args.file) if args.file else 0
            n = reprice(session, since=args.since)
            print(f"Added {added} price entries; repriced {n:,} events.")
        elif args.cmd == "check-prices":
            return _check_prices(session)
        elif args.cmd == "price-changes":
            from burnrate.services import price_changes

            result = price_changes.upcoming(session)
            for c in result["items"]:
                print(f"{c['effective_from']}  {c['provider']}/{c['model']}: ${c['current_monthly_usd']:,.2f} to "
                      f"${c['new_monthly_usd']:,.2f} a month ({c['delta_monthly_usd']:+,.2f})")
            print(f"{len(result['items'])} announced price change(s) in the next {result['horizon_days']} days affect "
                  f"your last 30 days of usage: {result['total_delta_monthly_usd']:+,.2f} USD a month.")
        elif args.cmd == "billing-check":
            from burnrate.services import overcharges

            report = overcharges.find(session, args.days, args.provider)
            if not report["providers"]:
                print("No bills to check. Load them with `burnrate sync`.", file=sys.stderr)
                return 1
            text = overcharges.to_csv(report) if args.csv else overcharges.to_markdown(report)
            if args.out:
                args.out.write_text(text, encoding="utf-8")
                print(f"Wrote {args.out}: ${report['claim_usd']:,.2f} worth claiming, ${report['ask_usd']:,.2f} worth "
                      f"asking about, ${report['check_first_usd']:,.2f} to check in your own logs first.")
            else:
                sys.stdout.write(text)
        elif args.cmd == "export-focus":
            from burnrate.services import focus
            from burnrate.services.analytics import Window

            rows = focus.rows(session, Window.last(args.days), args.include, args.estimate_as_billed)
            if args.out:
                with args.out.open("w", newline="", encoding="utf-8") as out:
                    n = focus.write_csv(out, rows)
                print(f"Wrote {n:,} FOCUS {focus.FOCUS_VERSION} rows to {args.out}.")
            else:
                focus.write_csv(sys.stdout, rows)
        elif args.cmd == "alerts":
            from burnrate.services.alerts import evaluate

            fired = evaluate(session)
            for a in fired:
                print(f"[{a.severity}] {a.title} — {a.detail}")
            print(f"{len(fired)} new alert(s).")
        elif args.cmd == "sync":
            from burnrate.config import get_settings
            from burnrate.connectors import (
                FETCHERS,
                USAGE_PROVIDERS,
                billing_configured,
                sync_billing,
                sync_langfuse_scores,
                sync_usage,
            )

            start = datetime.now(UTC).date() - timedelta(days=args.days)
            if args.provider == "all":
                # "all" covers whatever is configured, so a missing key skips that provider.
                s = get_settings()
                configured = {**{p: billing_configured(p) for p in FETCHERS},
                              "cursor": s.cursor_admin_key, "copilot": s.github_token and s.github_org,
                              "openrouter": s.openrouter_key,
                              "litellm": s.litellm_url and s.litellm_api_key,
                              "langfuse": s.langfuse_public_key and s.langfuse_secret_key}
                providers = [p for p in (*FETCHERS, *USAGE_PROVIDERS) if configured[p]]
                if not providers:
                    raise SystemExit("No connector is configured; see `burnrate sync --help` and docs/deploy.md.")
            else:
                providers = [args.provider]
            for name in providers:
                if name in USAGE_PROVIDERS:
                    r = sync_usage(session, name, start)
                    print(f"{name}: imported {r.accepted} usage events ({r.duplicates} already present)")
                    if name == "langfuse":
                        sc = sync_langfuse_scores(session, start)
                        print(f"langfuse: imported {sc.accepted} trace scores ({sc.duplicates} already present)")
                else:
                    rows = sync_billing(session, name, start)
                    print(f"{name}: stored {rows} billed-cost rows")
                    if name == "google" and not rows:
                        print("google: no charges found. BURNRATE_GOOGLE_BILLING_SERVICES must list service names "
                              "exactly as your bill shows them.", file=sys.stderr)
    return 0


def _price(text: str) -> float:
    value = float(text.removeprefix("$"))
    if not 0 < value < 1e6:
        raise argparse.ArgumentTypeError("must be more than 0")
    return value


def _check_prices(session) -> int:
    from burnrate.models import PriceEntry
    from burnrate.services import price_check

    result = price_check.compare(list(session.scalars(select(PriceEntry))), price_check.fetch(),
                                 datetime.now(UTC).date())
    for d in result["differences"]:
        print(f"{d['provider']}/{d['model']}: {d['rate']} is ${d['burnrate']:g} here, ${d['genai_prices']:g} in "
              "genai-prices")
    print(f"Compared {result['compared']} models: {len(result['differences'])} different rates. "
          f"{result['unmatched']} models aren't in genai-prices. Check the provider's pricing page before changing a "
          "price.")
    return 0


def _read_password(from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\n")
    import getpass

    first = getpass.getpass("Password: ")
    if getpass.getpass("Repeat password: ") != first:
        raise SystemExit("Passwords don't match.")
    return first


def _users(session, args) -> int:
    from burnrate import auth

    if args.cmd == "list-users":
        users = session.scalars(select(auth.User).order_by(auth.User.id)).all()
        if not users:
            print("No users: the dashboard is open to anyone who can reach it. Add one with `burnrate create-user`.")
        for user in users:
            state = f"disabled {_when(user.disabled_at)}" if user.disabled_at else "active"
            teams = ",".join(user.teams) if user.teams is not None else "all teams"
            if not user.password_hash:
                state += " (invite pending)"
            print(f"{user.id:>4}  {user.email:<32}  {user.name or '':<20}  {user.role:<10}  {teams:<20}  "
                  f"last sign-in {_when(user.last_login_at)}  {state}")
        return 0
    if args.cmd == "create-user":
        try:
            teams = [t for t in args.teams.split(",")] if args.teams else None
            role = args.role or ("superadmin" if auth.current_superadmin(session) is None else "admin")
            user = auth.create_user(session, args.email, _read_password(args.password_stdin), args.name,
                                    role, teams)
            record_audit(
                session,
                action="user.create",
                actor_type="cli",
                actor_email="server command",
                target_type="user",
                target_id=str(user.id),
                details={"email": user.email, "name": user.name, "role": user.role, "teams": user.teams},
            )
            session.commit()
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
        print(f"Created {user.email} ({user.role}). The dashboard now requires signing in.")
        return 0

    user = auth.find_user(session, args.email)
    if user is None:
        print(f"No user with email {auth.normalize_email(args.email)}.", file=sys.stderr)
        return 1
    if args.cmd == "set-role":
        old = user.role
        if old == args.role:
            print(f"{user.email} is already {old}.")
            return 0
        if old == "superadmin":
            print("There must always be a super admin. Run `burnrate set-role <someone else> superadmin` to hand "
                  "it over; this user then becomes an admin.", file=sys.stderr)
            return 1
        diff = {"role": {"old": old, "new": args.role}}
        if args.role in auth.ADMIN_ROLES and user.teams is not None:
            diff["teams"] = {"old": user.teams, "new": None}  # admins always see every team
        previous = None
        if args.role == "superadmin":
            try:
                previous = auth.hand_over_superadmin(session, user)
            except ValueError as e:
                print(e, file=sys.stderr)
                return 1
        else:
            user.role = args.role
            if args.role in auth.ADMIN_ROLES:
                user.teams = None
        for target, details in ((user, diff), (previous, {"role": {"old": "superadmin", "new": "admin"},
                                                            "handed_over_to": user.email})):
            if target is not None:
                record_audit(session, action="user.update", actor_type="cli", actor_email="server command",
                             target_type="user", target_id=str(target.id), details=details)
        session.commit()
        print(f"{user.email}: {old} → {args.role}." + (f" {previous.email} is now an admin." if previous else ""))
    elif args.cmd == "reset-password":
        try:
            auth.set_password(session, user, _read_password(args.password_stdin))
            record_audit(
                session,
                action="user.password.reset",
                actor_type="cli",
                actor_email="server command",
                target_type="user",
                target_id=str(user.id),
                details={"email": user.email, "password": "changed"},
            )
            session.commit()
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
        print(f"Password updated for {user.email}; their existing sessions were signed out.")
    else:
        is_disable = args.cmd == "disable-user"
        if is_disable and user.role == "superadmin":
            print("Can't disable the super admin. Hand it over first with `burnrate set-role <someone> superadmin`.",
                  file=sys.stderr)
            return 1
        auth.set_disabled(session, user, is_disable)
        record_audit(
            session,
            action="user.disable" if is_disable else "user.enable",
            actor_type="cli",
            actor_email="server command",
            target_type="user",
            target_id=str(user.id),
            details={"email": user.email, "disabled": is_disable},
        )
        session.commit()
        print(f"{user.email} {'disabled and signed out' if is_disable else 'enabled'}.")
    return 0


def _when(ts: datetime | None) -> str:
    return ts.strftime("%Y-%m-%d %H:%M UTC") if ts else "never"


def _key_row(key) -> str:
    state = f"revoked {_when(key.revoked_at)}" if key.revoked_at else "active"
    return (f"{key.id:>4}  {key.prefix}…  {key.name:<24}  created {_when(key.created_at)}  "
            f"last used {_when(key.last_used_at)}  {state}")


if __name__ == "__main__":
    raise SystemExit(main())
