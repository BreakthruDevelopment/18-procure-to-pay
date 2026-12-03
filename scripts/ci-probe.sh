#!/usr/bin/env bash
# Probe a running container: GET / and GET /api/health on $1, asserting the health body reports
# ok, a passing replay and the version in $2. Used by the `Lambda image` CI job.
#
# Every failure path exits non-zero on purpose. An earlier generation of checks in this project
# went green because a probe loop broke on the first failed curl and then never asserted
# anything, so: the readiness loop has a bounded number of tries and fails when they run out,
# and each assertion is a separate test with its own message.
set -euo pipefail

port="${1:?usage: ci-probe.sh <port> <expected-version>}"
expected="${2:?usage: ci-probe.sh <port> <expected-version>}"
base="http://localhost:${port}"

ready=""
for _ in $(seq 1 30); do
  if curl -fsS --max-time 5 -o /tmp/probe-root.html "${base}/" 2>/dev/null; then
    ready=yes
    break
  fi
  sleep 2
done
[ -n "$ready" ] || { echo "PROBE FAIL: the readiness path never answered on ${port}" >&2; exit 1; }
grep -q "Procure-to-Pay" /tmp/probe-root.html ||
  { echo "PROBE FAIL: / answered but is not the readiness page" >&2; exit 1; }
echo "ok - GET / answers on ${port}"

# The deploy gate reads this exact path and exit 3s on any non-200.
status=$(curl -s -o /tmp/probe-health.json -w '%{http_code}' --max-time 20 "${base}/api/health")
[ "$status" = "200" ] ||
  { echo "PROBE FAIL: /api/health answered HTTP ${status}" >&2; cat /tmp/probe-health.json >&2; exit 1; }
python3 - "$expected" <<'PY'
import json, pathlib, sys

expected = sys.argv[1]
raw = pathlib.Path("/tmp/probe-health.json").read_text(encoding="utf-8")
body = json.loads(raw)
for key, want in (("status", "ok"), ("replay", "ok"), ("version", expected)):
    if body.get(key) != want:
        sys.exit(f"PROBE FAIL: {key} was {body.get(key)!r}, expected {want!r}: {raw}")
print(f"ok - GET /api/health reports ok, replay ok, version {expected}")
PY

# What scripts/smoke.sh --url reads after the deploy. Running it here means the live smoke is
# exercised against a container before it is ever pointed at a deployed URL.
scripts/smoke.sh --url "$base" --version "$expected"
