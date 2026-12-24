#!/usr/bin/env bash
# Install a built wheel into a clean environment and check `burnrate demo` and `burnrate` work: usage: check.sh <wheel> [port]
set -euo pipefail
wheel=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
port=${2:-8799}
work=$(mktemp -d)
export TMPDIR=$work/tmp  # so leftovers are easy to spot
mkdir "$TMPDIR" "$work/run"
pid=
cleanup() { [ -z "$pid" ] || kill "$pid" 2>/dev/null || true; cat "$work/log" 2>/dev/null || true; rm -rf "$work"; }
trap cleanup EXIT

python3 -m venv "$work/venv"
"$work/venv/bin/pip" install -q "$wheel"
cd "$work/run"  # away from the source code

# Settings a real install might have. Both commands must ignore them.
export BURNRATE_DATABASE_URL="sqlite:///$work/run/real.db" BURNRATE_DASHBOARD_TOKEN=secret
url=http://127.0.0.1:$port
start() {
  "$work/venv/bin/burnrate" "$@" --no-browser --port "$port" >"$work/log" 2>&1 &
  pid=$!
  for _ in $(seq 1 120); do
    curl -fsS -o /dev/null "$url/healthz" 2>/dev/null && return
    kill -0 "$pid"
    sleep 1
  done
  return 1
}
stop() {
  kill -TERM "$pid"
  wait "$pid"
  pid=
  test ! -e "$work/run/real.db"
  test -z "$(ls "$TMPDIR")"
}
meta() { curl -fsS "$url/api/meta" | python3 -c "import json, sys; m = json.load(sys.stdin); assert $1, m"; }

start demo

for path in / /explore /requests /traces /budgets /forecast /reconciliation /insights /pricing /settings /login; do
  curl -fsS "$url$path" | grep -q "<title>.*Burnrate"
  echo "page $path ok"
done
script=$(curl -fsS "$url/" | grep -o '/_next/static/[^"]*\.js' | head -n1)
curl -fsS -o /dev/null "$url$script"
curl -fsS "$url/api/overview" | python3 -c 'import json, sys; assert json.load(sys.stdin)["total_cost_usd"] > 0'
meta 'm["demo"] and not m["local"]'
test "$(curl -s -o /dev/null -w '%{http_code}' "$url/api/nope")" = 404

stop
echo "demo ok, and it cleaned up after itself"

# `local` reads the coding tools' logs. Made-up ones here, never the real ones of whoever runs this.
export CLAUDE_CONFIG_DIR=$work/claude CODEX_HOME=$work/codex
start local
grep -q "example data instead" "$work/log"
meta 'm["demo"] and not m["local"]'
stop
echo "local without any logs ok: it shows the example data"

mkdir -p "$CLAUDE_CONFIG_DIR/projects/shop"
echo "{\"type\":\"assistant\",\"timestamp\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"sessionId\":\"s\",\"cwd\":\"/work/shop\",\
\"message\":{\"id\":\"m\",\"model\":\"claude-opus-5-6\",\"usage\":{\"input_tokens\":1000000,\"output_tokens\":10}}}" \
  >"$CLAUDE_CONFIG_DIR/projects/shop/s.jsonl"
start local --plan-price 25
meta 'm["local"] and not m["demo"] and m["projects"] == ["shop"] and m["plan_price_usd"] == 25'
curl -fsS "$url/api/overview" | python3 -c 'import json, sys; assert json.load(sys.stdin)["request_count"] == 1'
test "$(curl -s -o /dev/null -w '%{http_code}' -H "Host: example.com" "$url/api/overview")" = 400
stop
echo "local with logs ok, and it cleaned up after itself"
