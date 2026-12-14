#!/bin/bash
set -uo pipefail

# proxy-smoke.sh — container smoke test for the proxy, web, and the E2 panel + launch flow.
#
# OPT-IN, like toolbox-capability-smoke.sh. It needs a RUNNING dev stack with web and proxy:
#
#   cd docker && docker compose -f docker-compose.dev.yml up -d web proxy
#   bash docker/smoke/proxy-smoke.sh [--project <compose project, default: from docker/.env>]
#
# It proves, against the real containers:
#   1. the Caddyfile the proxy runs validates.
#   2. from cron (web's db-net peer), web's authorization endpoint answers 401 — with no header, with a
#      forged proxy secret plus identity headers, and with a forged X-Forwarded-Uri and a
#      made-up launch cookie; the launch redeem answers 403 to a made-up code.
#   3. /internal/* through the panel origin is 404; the panel shell is served with no-store on a
#      client route, a missing asset is 404, and the kit under /_ui/<v>/ on the apps origin is
#      immutable while a missing kit file is an uncached 404 (E8).
#   4. the apps origin reaches web's authorization endpoint (403 with no launch cookie), and
#      serves only /a/<code>/v/<id>/…: traversal, encoded traversal and a `current` path
#      are 404. A share host that is not a token is 404; with AGENTO_SHARE_HOST=bad_host
#      the proxy entrypoint refuses to start.
#   5. neither a `cap` value nor a launch exchange `code` reaches the proxy or web logs — with
#      web up, and with web stopped (the error-log path).
#   6. `artifacts` publishes no host port and does not resolve from runner-1.
#   7. the panel + launch flow (docker/smoke/panel-launch-smoke.py): log in, launch, redeem by
#      POST through the apps origin, file with / without the cookie, a spoofed
#      X-Forwarded-Uri, replay, a miniapp action (allowed, refused, and its audit row with
#      the app triple), a role change ending the session and the launch, and no credential
#      in the proxy or web logs.
#   8. shares (E6 §9): a real share token serves 200 with Basic, 401 without, 404 for an
#      unknown token, with `Referrer-Policy: no-referrer`, no `Access-Control-*`, and `/`
#      not a listing; a flood of bad credentials is answered 429. It runs last: the flood
#      limits this address on the artifacts server for one minute.
#
# It stops and restarts `web` once (step 5). Step 7 seeds, idempotently, at the agent_view
# SMOKE_AGENT_VIEW (default: dev_01): the user `e2-smoke-user@example.com` (a fresh random password
# each run, via stdin), two role grants, two tool gates, the artifact `e2-smoke`, and
# `e2-smoke` appended to that view's versioned_artifacts/allowed_artifacts; E6 adds the
# miniapp artifact `e6-smoke` (with a miniapp.json; the smoke approves it through the API),
# `e2-smoke-user@example.com` as a member with edit on both artifacts (D-MINIAPP-3), and a Basic credential
# (fresh random password each run) on `e2-smoke`.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$(dirname "$SCRIPT_DIR")")"
# Default to the project docker/.env names — the one `docker compose` in docker/ uses.
ENV_PROJECT="$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' "$PROJECT_DIR/docker/.env" 2>/dev/null | tail -1)"
PROJECT="${COMPOSE_PROJECT_NAME:-${ENV_PROJECT:-agento}}"
PORT="${AGENTO_PROXY_PORT:-8443}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) PROJECT="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    *) echo "Usage: $0 [--project <name>] [--port <proxy host port>]"; exit 1 ;;
  esac
done

resolve_container() {
  local service="$1" ids
  ids=$(docker ps -q \
    --filter "label=com.docker.compose.project=$PROJECT" \
    --filter "label=com.docker.compose.service=$service" 2>/dev/null)
  if [ "$(printf '%s\n' "$ids" | grep -c .)" != 1 ]; then
    echo "Expected exactly one running '$service' container in compose project '$PROJECT'." >&2
    echo "Start the stack, or pass --project <name>." >&2
    exit 1
  fi
  docker inspect --format '{{.Name}}' "$ids" | sed 's|^/||'
}
PROXY="$(resolve_container proxy)" || exit 1
WEB="$(resolve_container web)" || exit 1
RUNNER="$(resolve_container runner-1)" || exit 1
ARTIFACTS="$(resolve_container artifacts)" || exit 1
CRON="$(resolve_container cron)" || exit 1
TOOLBOX="$(resolve_container toolbox)" || exit 1
MYSQL="$(resolve_container mysql)" || exit 1

GREEN='\033[0;32m'; RED='\033[0;31m'; NC='\033[0m'
pass=0; fail=0
ok()  { echo -e "  ${GREEN}✓${NC} $1"; pass=$((pass+1)); }
bad() { echo -e "  ${RED}✗${NC} $1"; fail=$((fail+1)); }
expect() { [ "$2" = "$3" ] && ok "$1 ($3)" || bad "$1 (expected $2, got $3)"; }

# WS7: no agent container reaches web (runner-net-smoke.sh), so a db-net peer asks.
from_peer() { docker exec "$CRON" curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$@"; }
# --path-as-is: curl would otherwise resolve `..` itself, and the proxy would never see it.
via_proxy() {
  local host="$1" path="$2"; shift 2
  curl -sk --path-as-is -o /dev/null -w '%{http_code}' --max-time 5 \
    --resolve "$host:$PORT:127.0.0.1" "$@" "https://$host:$PORT$path"
}

echo "1. Caddyfile"
if docker exec "$PROXY" sh -c 'AGENTO_PROXY_SECRET="$(cat /run/agento/proxy-secret)" caddy validate --config /etc/agento-proxy/Caddyfile --adapter caddyfile' >/dev/null 2>&1; then
  ok "caddy validate"
else
  bad "caddy validate"
fi

# The Caddyfile's order is not the run order: Caddy sorts directives. Check the adapted
# config: in every site the identity strip runs before the authz subrequest, and no
# rewrite runs before it.
if docker exec "$PROXY" sh -c 'AGENTO_PROXY_SECRET=x caddy adapt --config /etc/agento-proxy/Caddyfile --adapter caddyfile 2>/dev/null' | python3 -c '
import json, sys
# Only one route of a `handle` group runs, so a sibling in the same group never precedes.
def kind(h):
    k = h.get("handler")
    if k == "headers" and "X-Agento-*" in h.get("request", {}).get("delete", []):
        return "strip"
    if k == "reverse_proxy" and h.get("rewrite", {}).get("uri", "").startswith("/internal/authz/"):
        return "auth"
    return "rewrite" if k == "rewrite" else None
def flat(handlers):
    out = []
    for h in handlers:
        out += [kind(h)] if kind(h) else []
        for r in h.get("routes", []):
            out += flat(r.get("handle", []))
    return out
def before_auth(handlers, prefix):
    order = list(prefix)
    for h in handlers:
        if kind(h) == "auth":
            yield order
        elif kind(h):
            order.append(kind(h))
        routes = h.get("routes", [])
        for i, r in enumerate(routes):
            earlier = [x for e in routes[:i] if not (r.get("group") and e.get("group") == r.get("group"))
                       for x in flat(e.get("handle", []))]
            yield from before_auth(r.get("handle", []), order + earlier)
bad = 0
auths = 0
for srv in json.load(sys.stdin)["apps"]["http"]["servers"].values():
    for route in srv["routes"]:
        for before in before_auth(route["handle"], []):
            auths += 1
            bad += "strip" not in before or "rewrite" in before
sys.exit(1 if bad or auths != 1 else 0)
'; then
  ok "strip runs before each authz subrequest, no rewrite before it"
else
  bad "adapted config runs the authz subrequest out of order"
fi

echo "2. web from a db-net peer"
expect "/internal/authz/app, no header" 401 "$(from_peer http://web:8000/internal/authz/app)"
expect "/internal/authz/app, forged secret + identity headers" 401 "$(from_peer \
  -H 'X-Agento-Proxy-Auth: forged' -H 'X-Agento-User: admin' -H 'X-Forwarded-User: admin' \
  http://web:8000/internal/authz/app)"
LAUNCH_ID="cccccccccccccccccccccccccccccccc"
expect "/internal/authz/app, forged secret + X-Forwarded-Uri + made-up launch cookie" 401 "$(from_peer \
  -H 'X-Agento-Proxy-Auth: forged' -H 'X-Forwarded-Uri: /a/demo/v/v-20260925-120000-ab12/index.html' \
  -H "Cookie: __Host-agento-launch-$LAUNCH_ID=made-up" http://web:8000/internal/authz/app)"
expect "/internal/launch/redeem, made-up code" 403 "$(from_peer -X POST \
  -H "Origin: https://panel.localhost:$PORT" -H 'Content-Type: application/x-www-form-urlencoded' \
  --data "launch_id=$LAUNCH_ID&code=made-up" http://web:8000/internal/launch/redeem)"
expect "/health" 200 "$(from_peer http://web:8000/health)"

echo "3. panel origin"
expect "/internal/authz/app through panel" 404 "$(via_proxy panel.localhost /internal/authz/app)"
# E8: the built panel and the miniapp kit are static files on proxy.
cache_of() { curl -sk -o /dev/null -w '%header{cache-control}' --max-time 5 --resolve "$1:$PORT:127.0.0.1" "https://$1:$PORT$2"; }
expect "panel shell on a client route" 200 "$(via_proxy panel.localhost /conversations)"
[ "$(cache_of panel.localhost /conversations)" = "no-store" ] && ok "panel shell is no-store" || bad "panel shell is cached"
expect "panel missing asset" 404 "$(via_proxy panel.localhost /assets/nope.js)"
expect "kit stylesheet on apps" 200 "$(via_proxy apps.localhost /_ui/1.0.0/agento-ui.css)"
[ "$(cache_of apps.localhost /_ui/1.0.0/agento-ui.css)" = "public, max-age=31536000, immutable" ] \
  && ok "kit is immutable" || bad "kit is not immutable"
expect "kit unknown version" 404 "$(via_proxy apps.localhost /_ui/9.9.9/agento-ui.css)"
[ -z "$(cache_of apps.localhost /_ui/9.9.9/agento-ui.css)" ] && ok "a kit 404 is not cached" || bad "a kit 404 is cached"

echo "4. apps and share origins"
VERSION_PATH="/a/demo/v/v-20260925-120000-ab12/index.html"
since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
expect "apps version path without a launch cookie, denied by web" 403 "$(via_proxy apps.localhost "$VERSION_PATH?cap=SECRETCAP&code=SECRETCODE")"
expect "apps non-version path" 404 "$(via_proxy apps.localhost /a/demo/)"
for path in /a/demo/current/index.html /a/demo/v/v-20260925-120000-ab12/../../other/v/v-20260925-120000-ab12/index.html \
    /a/demo/v/v-20260925-120000-ab12/%2e%2e/%2e%2e/other/index.html /a/demo/v/v-20260925-120000-ab12/a%2Fb \
    '/a/demo/v/v-20260925-120000-ab12/a\b' /a/demo/v/v-20260925-120000-ab12/.auth; do
  expect "apps $path" 404 "$(via_proxy apps.localhost "$path")"
done
expect "share host that is not a token" 404 "$(via_proxy abc.share.localhost "/?cap=SECRETCAP&code=SECRETCODE")"
expect "share host with an unknown token" 404 "$(via_proxy "$(printf 'd%.0s' $(seq 32)).share.localhost" /)"
if out="$(docker exec -e AGENTO_SHARE_HOST=bad_host -e AGENTO_PROXY_RUN_CONFIG=/tmp/smoke-Caddyfile "$PROXY" \
    sh /etc/agento-proxy/entrypoint.sh 2>&1)"; then
  bad "proxy entrypoint started with AGENTO_SHARE_HOST=bad_host"
else
  printf '%s' "$out" | grep -q 'AGENTO_SHARE_HOST is not a valid host name' \
    && ok "proxy refuses to start with AGENTO_SHARE_HOST=bad_host" || bad "proxy entrypoint failed for another reason"
fi

echo "5. log redaction"
docker stop "$WEB" >/dev/null
expect "apps with web stopped" 502 "$(via_proxy apps.localhost "$VERSION_PATH?cap=SECRETCAP&code=SECRETCODE")"
docker start "$WEB" >/dev/null
logs="$(docker logs --since "$since" "$PROXY" 2>&1; docker logs --since "$since" "$WEB" 2>&1)"
if printf '%s' "$logs" | grep -q 'SECRETCAP\|SECRETCODE'; then
  bad "a secret value reached a log"
else
  ok "no cap or code value in the proxy or web logs"
fi
# The absence above is only evidence if the requests were logged at all.
printf '%s' "$logs" | grep -q '"logger":"http.log.access' && ok "access log recorded the requests" || bad "no access log line"
printf '%s' "$logs" | grep -q '"logger":"http.log.error' && ok "error log recorded the 502" || bad "no error log line"
printf '%s' "$logs" | grep -q 'REDACTED' && ok "query values logged as REDACTED" || bad "no REDACTED marker"

echo "6. artifacts"
[ -z "$(docker port "$ARTIFACTS")" ] && ok "no published host port" || bad "artifacts publishes a host port"
docker exec "$RUNNER" getent hosts artifacts >/dev/null 2>&1 && bad "artifacts resolves from runner-1" || ok "artifacts does not resolve from runner-1"

echo "7. panel and launch flow"
VIEW="${SMOKE_AGENT_VIEW:-dev_01}"
RUN=/opt/cron-agent/run.sh
sql() { docker exec -i "$MYSQL" sh -c 'mysql -N -uroot -p"$MYSQL_ROOT_PASSWORD" cron_agent' <<<"$1" 2>/dev/null; }
VIEW_ID="$(sql "SELECT id FROM agent_view WHERE code = '$VIEW'")"
SEED="$(umask 077; mktemp -d)"
trap 'rm -rf "$SEED"' EXIT
python3 -c 'import secrets; print(secrets.token_urlsafe(18))' > "$SEED/pw"
if [ -z "$VIEW_ID" ]; then
  bad "agent_view '$VIEW' not found (set SMOKE_AGENT_VIEW)"
else
  docker exec -i "$CRON" $RUN user:create e2-smoke-user@example.com --role user < "$SEED/pw" >/dev/null 2>&1 \
    || docker exec -i "$CRON" $RUN user:password e2-smoke-user@example.com < "$SEED/pw" >/dev/null
  docker exec "$CRON" $RUN user:set-role e2-smoke-user@example.com user >/dev/null
  docker exec "$CRON" $RUN grant:add --role user --tool versioned_artifact_get_current --agent-view "$VIEW" >/dev/null
  docker exec "$CRON" $RUN grant:add --role user --operation artifact.launch --agent-view "$VIEW" >/dev/null
  for tool in versioned_artifact versioned_artifact_get_current; do
    docker exec "$CRON" $RUN tool:enable "$tool" --agent-view "$VIEW" >/dev/null
  done
  # Agents create artifacts (O-3) and the store is toolbox-only, so the smoke makes its
  # artifacts in the toolbox, through the service, as the view, under an operator-named code
  # (a second run gets ARTIFACT_ALREADY_EXISTS, never a renamed copy).
  seed_artifact() {
    python3 -c 'import base64, json, os, sys; d = sys.argv[1]; print(json.dumps([{"path": f, "encoding": "base64",
"content": base64.b64encode(open(os.path.join(d, f), "rb").read()).decode()} for f in sorted(os.listdir(d))]))' "$2" \
    | docker exec -i -e CODE="$1" -e VIEW_ID="$VIEW_ID" "$TOOLBOX" node --input-type=module -e '
import { loadModuleConfigs } from "/opt/agento-toolbox-src/config-loader.js";
import * as db from "/opt/agento-toolbox-src/db.js";
import { createService } from "/app/modules/core/versioned_artifacts/toolbox/service.js";
const chunks = []; for await (const c of process.stdin) chunks.push(c);
const config = { ...(await loadModuleConfigs()).versioned_artifacts, allowed_artifacts: process.env.CODE };
await createService({ config, db, agentViewId: Number(process.env.VIEW_ID), actor: "proxy-smoke" })
  .init(process.env.CODE, { files: JSON.parse(Buffer.concat(chunks).toString()) });
process.exit(0);'
  }
  mkdir "$SEED/src" && echo '<h1>e2 smoke</h1>' > "$SEED/src/index.html"
  seed_artifact e2-smoke "$SEED/src" >/dev/null 2>&1 || true
  allowed="$(sql "SELECT value FROM core_config_data WHERE scope = 'agent_view' AND scope_id = $VIEW_ID AND path = 'versioned_artifacts/allowed_artifacts'")"
  case ",${allowed// /}," in
    *,e2-smoke,*) ;;
    *) docker exec "$CRON" $RUN config:set versioned_artifacts/allowed_artifacts "${allowed:+$allowed,}e2-smoke" --agent-view "$VIEW" >/dev/null ;;
  esac
  # E6: a miniapp artifact whose first version carries a manifest; the smoke approves it.
  mkdir "$SEED/app" && echo '<h1>e6 smoke</h1>' > "$SEED/app/index.html"
  echo '{"schema": 1, "title": "E6 smoke", "actions": ["versioned_artifact_get_current"]}' > "$SEED/app/miniapp.json"
  seed_artifact e6-smoke "$SEED/app" >/dev/null 2>&1 || true
  allowed="$(sql "SELECT value FROM core_config_data WHERE scope = 'agent_view' AND scope_id = $VIEW_ID AND path = 'versioned_artifacts/allowed_artifacts'")"
  case ",${allowed// /}," in
    *,e6-smoke,*) ;;
    *) docker exec "$CRON" $RUN config:set versioned_artifacts/allowed_artifacts "${allowed:+$allowed,}e6-smoke" --agent-view "$VIEW" >/dev/null ;;
  esac
  # Preview and Approve need `edit` on the app (D-MINIAPP-3): the smoke user is a member with edit.
  for code in e2-smoke e6-smoke; do
    sql "INSERT IGNORE INTO miniapp_member (artifact_code, user_id, can_edit) SELECT '$code', id, 1 FROM \`user\` WHERE username = 'e2-smoke-user@example.com'" >/dev/null
  done
  if python3 "$SCRIPT_DIR/panel-launch-smoke.py" "$PORT" "$SEED/pw" "$VIEW_ID" e2-smoke "$CRON" "$PROXY" "$WEB" \
      e6-smoke "$MYSQL"; then
    ok "panel and launch flow"
  else
    bad "panel and launch flow"
  fi

  echo "8. shares"
  python3 -c 'import secrets; print(secrets.token_urlsafe(18), end="")' > "$SEED/share-pw"
  (cd "$PROJECT_DIR" && uv run bin/agento artifact:auth e2-smoke --pass-stdin --actor proxy-smoke < "$SEED/share-pw") >/dev/null 2>&1
  SHARE="$(sql "SELECT share_token FROM versioned_artifact WHERE artifact_code = 'e2-smoke'")"
  if [ -z "$SHARE" ] || [ "$SHARE" = NULL ]; then
    bad "e2-smoke has no share token after artifact:auth"
  else
    # The credential goes to curl in a config file, never in argv.
    { printf 'user = "e2-smoke:'; cat "$SEED/share-pw"; printf '"\n'; } > "$SEED/curlrc"
    { printf 'user = "e2-smoke:'; cat "$SEED/share-pw"; printf 'x"\n'; } > "$SEED/curlrc-bad"
    host="$SHARE.share.localhost"
    expect "share with Basic" 200 "$(via_proxy "$host" /index.html -K "$SEED/curlrc")"
    expect "share without Basic" 401 "$(via_proxy "$host" /index.html)"
    expect "share traversal" 404 "$(via_proxy "$host" /../e6-smoke/index.html -K "$SEED/curlrc")"
    headers="$(curl -sk -D - -o "$SEED/share-root" --max-time 5 -K "$SEED/curlrc" -H "Origin: https://panel.localhost:$PORT" \
      --resolve "$host:$PORT:127.0.0.1" "https://$host:$PORT/")"
    printf '%s' "$headers" | grep -qi '^referrer-policy: no-referrer' && ok "share sets Referrer-Policy: no-referrer" \
      || bad "share has no Referrer-Policy: no-referrer"
    printf '%s' "$headers" | grep -qi '^access-control-' && bad "share answers with Access-Control-*" \
      || ok "share sends no Access-Control-* header"
    grep -q 'e2 smoke' "$SEED/share-root" && ok "share / serves index.html, not a listing" || bad "share / is not index.html"
    code=""
    for _ in $(seq 70); do code="$(via_proxy "$host" /index.html -K "$SEED/curlrc-bad")"; done
    expect "share after a flood of bad credentials" 429 "$code"
  fi
fi

echo
echo "passed: $pass, failed: $fail"
[ "$fail" = 0 ]
