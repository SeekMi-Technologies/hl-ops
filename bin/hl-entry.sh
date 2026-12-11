#!/bin/sh
# Secret → env shim. Runs as the container entrypoint (distributed to every node as a
# swarm `config`, so no per-node file placement). Reads each docker-secret file mounted at
# /run/secrets/<name> and exports it as the matching HL_* env var the app's pydantic
# Settings expects — THEN `exec "$@"` (the service's argv, e.g. `hl run`).
#
# Why a shim: docker secrets arrive as files, but the app reads env vars. Keeping secrets as
# files-until-exec means they never sit in the stack YAML or `docker inspect`.
set -eu

# file under /run/secrets  →  HL_* env var
map='
feishu_app_secret:HL_FEISHU_APP_SECRET
feishu_encrypt_key:HL_FEISHU_ENCRYPT_KEY
feishu_verification_token:HL_FEISHU_VERIFICATION_TOKEN
realtime_api_key:HL_REALTIME_API_KEY
participation_api_key:HL_PARTICIPATION_API_KEY
twilio_auth_token:HL_TWILIO_AUTH_TOKEN
phone_sip_webhook_secret:HL_PHONE_SIP_WEBHOOK_SECRET
jwt_secret:HL_JWT_SECRET
pg_password:HL_PG_PASSWORD
admin_password:HL_ADMIN_PASSWORD
wa_bridge_token:HL_WA_BRIDGE_TOKEN
slack_client_id:HL_SLACK_CLIENT_ID
slack_client_secret:HL_SLACK_CLIENT_SECRET
slack_edge_register_token:HL_SLACK_EDGE_REGISTER_TOKEN
deepseek_api_key:HL_DEEPSEEK_API_KEY
composio_api_key:HL_COMPOSIO_API_KEY
composio_webhook_secret:HL_COMPOSIO_WEBHOOK_SECRET
langfuse_public_key:HL_LANGFUSE_PUBLIC_KEY
langfuse_secret_key:HL_LANGFUSE_SECRET_KEY
stripe_secret_key:HL_STRIPE_SECRET_KEY
elevenlabs_api_key:HL_ELEVENLABS_API_KEY
blob_access_key:HL_BLOB_ACCESS_KEY
blob_secret_key:HL_BLOB_SECRET_KEY
resource_secret_key:HL_RESOURCE_SECRET_KEY
smtp_username:HL_SMTP_USERNAME
smtp_password:HL_SMTP_PASSWORD
google_api_key:HL_GOOGLE_API_KEY
google_client_id:HL_GOOGLE_CLIENT_ID
google_client_secret:HL_GOOGLE_CLIENT_SECRET
github_client_secret:HL_GITHUB_CLIENT_SECRET
github_app_webhook_secret:HL_GITHUB_APP_WEBHOOK_SECRET
github_app_private_key:HL_GITHUB_APP_PRIVATE_KEY
github_edge_register_token:HL_GITHUB_EDGE_REGISTER_TOKEN
exa_api_key:HL_EXA_API_KEY
'

for pair in $map; do
  file="/run/secrets/${pair%%:*}"
  var="${pair##*:}"
  if [ -f "$file" ]; then
    export "$var=$(cat "$file")"
  fi
done

exec "$@"
