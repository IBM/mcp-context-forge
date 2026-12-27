#!/usr/bin/env bash
# Gateway health-check leader hand-off e2e (#7772): run the compose gateway as
# several replicas with Redis leader election, move the leader key away from
# the elected worker, and assert that:
#   1. no worker polls the leader key while another instance holds it, and
#   2. a gateway worker wins the key again after the other instance releases it.
#
# Observability: Redis MONITOR counts GET commands on the leader key.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

PROJECT="mcpgw-leader-e2e"
LEADER_KEY="gateway_service_leader"
FOREIGN_ID="e2e-foreign-leader"
LEASE_TTL=15
HEALTH_INTERVAL="${HEALTH_INTERVAL:-5}"
SAMPLE_SECONDS="${SAMPLE_SECONDS:-5}"
# A worker that keeps polling after lease loss makes thousands of GETs per second.
# A healthy leader makes a few GETs per health tick and heartbeat.
MAX_LEADER_GETS="${MAX_LEADER_GETS:-25}"
REPLICAS="${REPLICAS:-2}"
export GUNICORN_WORKERS="${GUNICORN_WORKERS:-4}"
export GATEWAY_CPU_RESERVATION="${GATEWAY_CPU_RESERVATION:-1}"
export GATEWAY_MEM_RESERVATION="${GATEWAY_MEM_RESERVATION:-1G}"
# KEEP_UP=1 leaves the stack running afterwards so you can inspect Redis.
KEEP_UP="${KEEP_UP:-0}"

# Preconditions.
command -v docker >/dev/null 2>&1 || { echo "SKIP: docker not found"; exit 0; }
docker compose version >/dev/null 2>&1 || { echo "SKIP: 'docker compose' not available"; exit 0; }
docker image inspect "${IMAGE_LOCAL:-mcpgateway/mcpgateway:latest}" >/dev/null 2>&1 \
  || { echo "SKIP: local image not found — build it from this branch with 'make docker' first"; exit 0; }

# The stack is private to this test and is removed with its volumes, so
# throwaway secrets are enough when no .env supplies them.
if [ ! -f .env ]; then
  export JWT_SECRET_KEY="${JWT_SECRET_KEY:-$(openssl rand -hex 32)}"
  export AUTH_ENCRYPTION_SECRET="${AUTH_ENCRYPTION_SECRET:-$(openssl rand -hex 32)}"  # pragma: allowlist secret
  export PLATFORM_ADMIN_PASSWORD="${PLATFORM_ADMIN_PASSWORD:-$(openssl rand -hex 16)}"  # pragma: allowlist secret
  export DEFAULT_USER_PASSWORD="${DEFAULT_USER_PASSWORD:-$(openssl rand -hex 16)}"  # pragma: allowlist secret
fi

# docker-compose.yml sets HEALTH_CHECK_INTERVAL=300. A shorter interval makes the
# old leader reach its next leadership check within the test window.
OVERRIDE="$(mktemp --suffix=.yml)"
cat >"$OVERRIDE" <<EOF
services:
  gateway:
    environment:
      - HEALTH_CHECK_INTERVAL=${HEALTH_INTERVAL}
EOF
COMPOSE="docker compose -p $PROJECT -f docker-compose.yml -f $OVERRIDE"
HOLDER_PID=""

rc() { $COMPOSE exec -T redis redis-cli "$@" | tr -d '\r'; }

leader_gets_in_sample() {
  { $COMPOSE exec -T redis timeout "$SAMPLE_SECONDS" redis-cli MONITOR || true; } \
    | { grep -ci "\"get\" \"$LEADER_KEY\"" || true; }
}

cleanup() {
  [ -n "$HOLDER_PID" ] && kill "$HOLDER_PID" 2>/dev/null || true
  if [ "$KEEP_UP" = "1" ]; then
    echo "▶ KEEP_UP=1: leaving the stack running. Inspect Redis with:"
    echo "    $COMPOSE exec redis redis-cli GET $LEADER_KEY"
    echo "  Tear down with:  $COMPOSE down --remove-orphans -v && rm -f $OVERRIDE"
    return
  fi
  $COMPOSE down --remove-orphans -v >/dev/null 2>&1 || true
  rm -f "$OVERRIDE"
}
trap cleanup EXIT

echo "▶ starting $REPLICAS gateway replicas × $GUNICORN_WORKERS workers (HEALTH_CHECK_INTERVAL=$HEALTH_INTERVAL)"
$COMPOSE up -d --scale gateway="$REPLICAS" gateway >/dev/null

echo "▶ waiting for $REPLICAS healthy gateways ..."
ready=0
for _ in $(seq 1 120); do
  healthy=$($COMPOSE ps gateway 2>/dev/null | grep -c "healthy" || true)
  if [ "$healthy" -ge "$REPLICAS" ]; then ready=1; break; fi
  sleep 2
done
[ "$ready" = 1 ] || { echo "❌ gateways did not become healthy in time"; $COMPOSE ps gateway; exit 1; }

leader="$(rc GET "$LEADER_KEY")"
[ -n "$leader" ] || { echo "❌ FAIL: no gateway worker holds $LEADER_KEY"; exit 1; }
echo "▶ elected leader: $leader"

echo "▶ another instance takes the leader key and renews it"
( while :; do rc SET "$LEADER_KEY" "$FOREIGN_ID" EX "$LEASE_TTL" >/dev/null || true; sleep 2; done ) &
HOLDER_PID=$!
# Wait for one leader heartbeat (5 s) and one health tick, with margin.
sleep $((HEALTH_INTERVAL + 10))

gets=$(leader_gets_in_sample)
echo "▶ GET $LEADER_KEY while another instance holds it: $gets in ${SAMPLE_SECONDS}s"
[ "$gets" -le "$MAX_LEADER_GETS" ] \
  || { echo "❌ FAIL: the old leader kept polling the leader key ($gets GETs in ${SAMPLE_SECONDS}s, limit $MAX_LEADER_GETS)"; exit 1; }

echo "▶ the other instance releases the leader key"
kill "$HOLDER_PID"; wait "$HOLDER_PID" 2>/dev/null || true; HOLDER_PID=""
rc DEL "$LEADER_KEY" >/dev/null

new_leader=""
for _ in $(seq 1 30); do
  new_leader="$(rc GET "$LEADER_KEY")"
  if [ -n "$new_leader" ] && [ "$new_leader" != "$FOREIGN_ID" ]; then break; fi
  new_leader=""
  sleep 1
done
[ -n "$new_leader" ] || { echo "❌ FAIL: no gateway worker won the leader key back within 30s"; exit 1; }
echo "▶ re-elected leader: $new_leader"

gets=$(leader_gets_in_sample)
echo "▶ GET $LEADER_KEY after re-election: $gets in ${SAMPLE_SECONDS}s"
[ "$gets" -le "$MAX_LEADER_GETS" ] \
  || { echo "❌ FAIL: leader-key polling is unbounded after re-election ($gets GETs in ${SAMPLE_SECONDS}s)"; exit 1; }

echo "✅ PASS: leadership moved away and back with bounded leader-key polling"
