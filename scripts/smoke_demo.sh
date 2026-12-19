#!/usr/bin/env bash
# Logs into a running demo panel and checks that the main pages render with data.
#   scripts/smoke_demo.sh [base_url]
set -euo pipefail

BASE="${1:-http://localhost:8000}"
JAR="$(mktemp)"
trap 'rm -f "$JAR"' EXIT

for _ in $(seq 1 60); do
  curl -fsS "$BASE/healthz" >/dev/null 2>&1 && break
  sleep 2
done
curl -fsS "$BASE/healthz"; echo

csrf="$(curl -fsS -c "$JAR" -b "$JAR" "$BASE/login" | grep -o 'name="csrf_token" value="[^"]*"' | head -1 | cut -d'"' -f4)"
[ -n "$csrf" ] || { echo "no CSRF token on /login"; exit 1; }

curl -fsS -o /dev/null -c "$JAR" -b "$JAR" \
  --data-urlencode "email=demo@example.com" \
  --data-urlencode "password=demo-pass-1234" \
  --data-urlencode "csrf_token=$csrf" \
  "$BASE/login"

check() {
  local path="$1" needle="$2" body
  body="$(curl -fsS -b "$JAR" "$BASE$path")"
  if ! grep -q -- "$needle" <<<"$body"; then
    echo "FAIL $path: expected \"$needle\""
    exit 1
  fi
  echo "ok   $path"
}

check /               "Демо-режим"
check /portfolio      "bybit"
check /market/bybit/BTC-USDT "BTC/USDT"
check /signals        "EMA"
check /alerts         "BTC/USDT"
echo "Demo smoke test passed"
