#!/usr/bin/env bash
# Doesy on Azure. Made for Azure Cloud Shell (https://shell.azure.com, choose Bash): nothing to install, already signed in.
#
#   bash deploy.sh                 first time: creates everything, asks for the Groq key
#   bash deploy.sh update [tag]    later: rolls out a new version, keeps data and passwords
#   bash deploy.sh check           is it up, and does the MCP server answer?
#   bash deploy.sh remove          deletes everything again, data included
#
# Optional: RESOURCE_GROUP, LOCATION (some regions refuse small databases to new accounts: try another one), KEEP_WARM=1
set -euo pipefail
cd "$(dirname "$0")"
RESOURCE_GROUP="${RESOURCE_GROUP:-doesy}"
LOCATION="${LOCATION:-westeurope}"
IMAGES="ghcr.io/ahmed151-badawy/pharma_ai_agent"

say() { printf '\n%s\n' "$*"; }
fail() { say "$*" >&2; exit 1; }
address() { az containerapp show -g "$RESOURCE_GROUP" -n "doesy-$1" --query properties.configuration.ingress.fqdn -o tsv; }

check() {
  local api; api="https://$(address api)"
  say "Waiting for $api (a sleeping container needs about a minute)"
  for _ in $(seq 30); do
    if curl -fsS --max-time 20 "$api/ready" 2>/dev/null; then
      say "The API is up. The MCP server must refuse callers without a token:"
      local code; code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 -X POST "$api/mcp" \
        -H 'content-type: application/json' -H 'accept: application/json, text/event-stream' \
        -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}')
      [ "$code" = 401 ] || fail "It answered $code instead of 401."
      say "It does. Web page: https://$(address web)   API: $api/docs   MCP: $api/mcp"
      return
    fi
    sleep 10
  done
  fail "It did not come up. Look at: az containerapp logs show -g $RESOURCE_GROUP -n doesy-api --tail 80"
}

create() {
  say "Azure subscription: $(az account show --query name -o tsv)"
  az group exists -n "$RESOURCE_GROUP" | grep -q true && az containerapp show -g "$RESOURCE_GROUP" -n doesy-api >/dev/null 2>&1 \
    && fail "Doesy is there already. Use: bash deploy.sh update"
  for image in api web; do
    local token; token=$(curl -fsS "https://ghcr.io/token?scope=repository:${IMAGES#ghcr.io/}-$image:pull" 2>/dev/null | sed -n 's/.*"token":"\([^"]*\)".*/\1/p')
    curl -fsS -o /dev/null -H "Authorization: Bearer $token" -H 'Accept: application/vnd.oci.image.index.v1+json' \
      "https://ghcr.io/v2/${IMAGES#ghcr.io/}-$image/manifests/latest" 2>/dev/null \
      || fail "The image $IMAGES-$image is not public yet: GitHub, your profile, Packages, the package, Package settings, Change visibility."
  done
  local groq; read -rsp "Groq API key (it stays in your Azure account and is not shown): " groq; echo
  [[ "$groq" == gsk_* ]] || fail "A Groq key begins with gsk_"

  say "Preparing the subscription"
  for provider in Microsoft.App Microsoft.OperationalInsights Microsoft.DBforPostgreSQL; do az provider register -n "$provider" --wait; done
  az group create -n "$RESOURCE_GROUP" -l "$LOCATION" -o none

  # Secrets go through a file that only this user can read, not through the command line.
  local admin parameters; admin=$(openssl rand -hex 10); parameters=$(mktemp); chmod 600 "$parameters"
  trap 'rm -f "$parameters"' EXIT
  cat > "$parameters" <<JSON
{"\$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#", "contentVersion": "1.0.0.0",
 "parameters": {"groqApiKey": {"value": "$groq"}, "jwtSecret": {"value": "$(openssl rand -hex 32)"},
  "adminPassword": {"value": "$admin"}, "databasePassword": {"value": "Db-$(openssl rand -hex 16)"},
  "readonlyDatabasePassword": {"value": "Ro-$(openssl rand -hex 16)"}, "minReplicas": {"value": ${KEEP_WARM:-0}}}}
JSON
  say "Creating everything. This takes about ten minutes."
  az deployment group create -g "$RESOURCE_GROUP" -n doesy -f main.bicep -p "@$parameters" -o none
  say "Sign in as: admin   Password: $admin   (write it down now, it is not shown again)"
  check
}

case "${1:-create}" in
  create) create ;;
  update)
    for image in api web; do
      az containerapp update -g "$RESOURCE_GROUP" -n "doesy-$image" --image "$IMAGES-$image:${2:-latest}" \
        --revision-suffix "r$(date +%m%d%H%M%S)" -o none
    done
    check ;;
  check) check ;;
  remove)
    read -rp "This deletes Doesy and its data from Azure for good. Type the name of the group ($RESOURCE_GROUP): " answer
    [ "$answer" = "$RESOURCE_GROUP" ] || fail "Nothing deleted."
    az group delete -n "$RESOURCE_GROUP" --yes ;;
  *) fail "Unknown: $1" ;;
esac
