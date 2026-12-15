#!/bin/sh
# Replaces the dashboard of a Railway environment (default: production) with railway/dashboard.json.
# Run from the repo with the Railway CLI logged in and the project linked. Every query is checked first,
# and nothing is saved if one fails.
set -eu
environment=${1:-production}
dashboard=$(dirname "$0")/dashboard.json

jq -r '.[].dashboardItem.config.query' "$dashboard" | while read -r query; do
  railway observability check "$query" >/dev/null 2>&1 || { echo "invalid query: $query" >&2; exit 1; }
done

environment_id=$(railway status --json | jq -er --arg name "$environment" \
  '.environments.edges[].node | select(.name == $name) | .id')
current=$(railway api 'query($e: String!) { observabilityDashboards(environmentId: $e) { edges { node { id revision } } } }' \
  --var "e=$environment_id" 2>/dev/null | jq -c '.data.observabilityDashboards.edges[0].node')

if [ "$current" = "null" ]; then
  jq -n --arg e "$environment_id" --slurpfile items "$dashboard" '{e: $e, items: $items[0]}' |
    railway api 'mutation($e: String!, $items: [ObservabilityDashboardUpdateInput!]) {
      observabilityDashboardCreate(input: {environmentId: $e, items: $items}) }' --variables @-
else
  jq -n --argjson current "$current" --slurpfile items "$dashboard" \
    '{id: $current.id, revision: $current.revision, items: $items[0]}' |
    railway api 'mutation($id: String!, $revision: String, $items: [ObservabilityDashboardUpdateInput!]!) {
      observabilityDashboardUpdate(id: $id, revision: $revision, input: $items) }' --variables @-
fi
