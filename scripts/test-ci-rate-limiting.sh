#!/bin/bash

# Clean CI Rate Limiting Test Script
# Focuses only on testing rate limits without extra noise

set -e

# Configuration
COMPOSE_FILES="production.yml compose/test-production-ci.yml"

# Parse command line arguments
while [[ $# -gt 0 ]]; do
  case $1 in
    --compose-files)
      COMPOSE_FILES="$2"
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [--compose-files 'file1 file2']"
      exit 0
      ;;
    *)
      shift
      ;;
  esac
done

# Build compose command
COMPOSE_CMD="docker compose"
for file in $COMPOSE_FILES; do
  COMPOSE_CMD="$COMPOSE_CMD -f $file"
done

echo "============================================="
echo "🧪 Rate Limiting Test (Clean Output)"
echo "============================================="
echo ""

# Function to make HTTP request (silent version)
make_request() {
  local url="$1"
  curl -s -w "%{http_code}" "$url" -o /dev/null --connect-timeout 5 --max-time 10 2>/dev/null || echo "000"
}

# Send all requests at once and count the rejected ones. One after the other,
# they would be too slow to reach the limit.
# Usage: test_rate_limit <url> <name> <middleware>
REQUESTS=300  # more than the burst in compose/production/traefik/traefik-ci.yml
test_rate_limit() {
  local limited keys
  limited=$(curl -s -Z --parallel-immediate --parallel-max $REQUESTS --max-time 60 \
    -o /dev/null -w '%{http_code}\n' "$1?[1-$REQUESTS]" | grep -c '^429$' || true)
  echo "$2: $limited of $REQUESTS requests rejected"
  if [ "$limited" -eq 0 ] || [ "$limited" -eq "$REQUESTS" ]; then
    echo "❌ Expected some requests to pass and some to be rejected"
    FAILED=1
  fi

  # Traefik counts under "rate:<middleware>@file:<client address>". Without an
  # address, all visitors share one count. A count lasts two seconds, and the
  # answers above can take longer, so look while a new request is under way.
  make_request "$1" > /dev/null &
  for _ in 1 2 3 4 5; do
    keys=$($COMPOSE_CMD exec -T redis redis-cli -n 1 --scan --pattern "rate:$3@file:*")
    [ -n "$keys" ] && break
    sleep 0.2
  done
  wait
  echo "   Counted as: ${keys:-nothing}"
  if ! echo "$keys" | grep -q "^rate:$3@file:."; then
    echo "❌ Expected one count per client address"
    FAILED=1
  fi
}

# Quick health check
echo "Checking services..."
response=$(make_request "http://localhost/")
if [ "$response" == "000" ]; then
  echo "❌ Services not accessible. Ensure stack is running:"
  echo "   $COMPOSE_CMD up -d"
  exit 1
fi

if [ "$response" == "502" ] || [ "$response" == "503" ]; then
  echo "⚠️  Backend services starting... waiting 10s"
  sleep 10
fi

echo "✅ Services accessible"
echo ""

FAILED=0
test_rate_limit "http://localhost/" "Frontend" "frontend-ratelimit"
test_rate_limit "http://localhost/graphql" "API" "api-ratelimit"

if [ $FAILED -ne 0 ]; then
  echo ""
  echo "Debug: Check Traefik logs with:"
  echo "   $COMPOSE_CMD logs traefik --tail=50"
  exit 1
fi
echo "✅ Rate limiting is working correctly!"
