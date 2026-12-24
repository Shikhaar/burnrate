"""`burnrate local` and `burnrate demo`: the whole product from one command, on your own Claude Code and Codex
usage or on made-up data.

It runs apart from any real install. It has its own temporary database, and ignores every BURNRATE_ setting
and .env file, so it can't touch your data, use your keys or send anyone an alert. It listens on this
computer only, and everything it made is deleted when it stops. The coding tools' logs are only read.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

DASHBOARD = Path(__file__).parent / "dashboard"
HOST = "127.0.0.1"
START_TIMEOUT_S = 60


def free_port(wanted: int) -> int:
    """`wanted` if nothing is using it, otherwise any free port."""
    for port in (wanted, 0):
        with socket.socket() as probe:
            probe.settimeout(1)
            if port and probe.connect_ex((HOST, port)) == 0:
                continue  # something answers there, perhaps a real Burnrate listening on every address
        with socket.socket() as s:
            if os.name == "posix":
                # A port closed moments ago is fine to take again, so restarting the demo keeps its address.
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((HOST, port))
            except OSError:
                continue
            return s.getsockname()[1]
    raise OSError("No free port")


def environment(folder: str, local: bool = False, plan_price: float | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("BURNRATE_")}
    return env | {
        "BURNRATE_DATABASE_URL": f"sqlite:///{Path(folder).as_posix()}/demo.db",
        "BURNRATE_COOKIE_SECURE": "false",  # plain http on this computer
        "BURNRATE_ALERT_INTERVAL_MINUTES": "0",
        "BURNRATE_LOG_LEVEL": "WARNING",
        "BURNRATE_LOCAL_VIEW": str(local).lower(),
        **({"BURNRATE_PLAN_PRICE_USD": str(plan_price)} if plan_price else {}),
    }


def _read_logs(folder: str, env: dict[str, str], days: int) -> bool:
    """Load the coding tools' logs. False if there is nothing in them."""
    print("Reading your Claude Code and Codex logs. Burnrate takes token counts, models, times, session ids and "
          "project folder names from them, never your prompts or code, and sends nothing anywhere.", flush=True)
    done = subprocess.run([sys.executable, "-m", "burnrate.connectors.local_logs", "--days", str(days)], cwd=folder,
                          env=env, check=True, stdout=subprocess.PIPE, text=True)
    found = json.loads(done.stdout)
    if found["unreadable"]:
        print(f"Skipped {found['unreadable']:,} log files that couldn't be read. Compressed Codex logs need "
              "Python 3.14 or later.")
    if not found["claude_code"] + found["codex"]:
        print(f"Found no usage in the last {days} days, so here is example data instead.")
        return False
    print(f"Found {found['claude_code']:,} Claude Code and {found['codex']:,} Codex replies from the last {days} days.")
    if found["fast"]:
        print(f"{found['fast']:,} of them used fast mode, which costs more than the standard price shown.")
    return True


def _make_example(folder: str, env: dict[str, str]) -> None:
    print("Making 90 days of example data. This takes about 10 seconds.", flush=True)
    subprocess.run([sys.executable, "-m", "burnrate.cli", "seed"], cwd=folder, env=env, check=True,
                   stdout=subprocess.DEVNULL)


def _wait_until_up(url: str, server: subprocess.Popen) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never through a proxy
    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline and server.poll() is None:
        try:
            with opener.open(f"{url}/healthz", timeout=2) as r:
                return r.status == 200
        except (urllib.error.URLError, OSError):
            time.sleep(0.2)
    return False


def run(port: int = 8000, open_browser: bool = True, local_days: int | None = None,
        plan_price: float | None = None) -> int:
    """Show the last `local_days` days of your own coding-tool usage, or example data if that is None.

    `plan_price` is what your plan costs a month, shown next to the API prices."""
    if not (DASHBOARD / "index.html").is_file():
        print("This copy of Burnrate was installed without its dashboard. From a clone, run `make demo`.",
              file=sys.stderr)
        return 1
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # so a plain `kill` cleans up too
    # On Windows the database can stay locked for a moment after the server stops.
    with tempfile.TemporaryDirectory(prefix="burnrate-demo-", ignore_cleanup_errors=True) as folder:
        env = environment(folder, local=True, plan_price=plan_price)
        local = local_days is not None and _read_logs(folder, env, local_days)
        if not local:
            env = environment(folder)
            _make_example(folder, env)
        subprocess.run([sys.executable, "-m", "burnrate.cli", "alerts"], cwd=folder, env=env, check=True,
                       stdout=subprocess.DEVNULL)
        port = free_port(port)
        url = f"http://{HOST}:{port}"
        server = subprocess.Popen([sys.executable, "-m", "uvicorn", "burnrate.main:app", "--host", HOST, "--port",
                                   str(port), "--log-level", "warning"], cwd=folder, env=env)
        try:
            if not _wait_until_up(url, server):
                print("Burnrate didn't start; see the message above.", file=sys.stderr)
                return 1
            paid = f"${plan_price:,.2f} a month" if plan_price else "your plan's price"
            about = ("Amounts are what this usage would cost at public API prices. On a plan you pay "
                     f"{paid} instead.\nPress Ctrl+C to stop. That deletes Burnrate's copy; your logs stay as "
                     "they are." if local else "All of the data is made up. Press Ctrl+C to stop and delete it.")
            print(f"\nBurnrate is running at {url}\n{about}", flush=True)
            if open_browser:
                webbrowser.open(url)
            server.wait()
        except KeyboardInterrupt:
            print("\nStopped.")
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
    return 0
