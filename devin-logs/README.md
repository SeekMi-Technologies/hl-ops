# Devin access to liveprod diagnostics

The Manager Box collector reads Docker logs from `liveprod_core` and writes a
snapshot atomically. It keeps a fixed set of diagnostic fields including time,
severity and event type. For recognized approval events it can include the
approval ID and the fixed tool name `send_message`. The MCP container mounts
the snapshot read-only. Only the collector has access to Docker.

The collector reads up to 1,200 recent lines for the last two hours. The MCP
returns up to 100 matching events per call and reports truncation. It reports
missing and stale snapshots explicitly. Tool results cover instrumented events
and cannot establish delivery to Feishu.

## Deploy on the Swarm manager

Run from the repository root. Generate a dedicated 32-byte random bearer token
and stream its lowercase hex SHA-256 digest to
`docker secret create liveprod_logs_token_sha256 -`. Keep the bearer token
out of shell history, Git and chat transcripts. The server stores its digest.

```sh
install -d -m 0755 /opt/devin-liveprod-logs
install -m 0644 devin-logs/collector.py /opt/devin-liveprod-logs/collector.py
install -m 0644 devin-logs/devin-liveprod-logs.service devin-logs/devin-liveprod-logs.timer /etc/systemd/system/
systemctl daemon-reload
systemctl start devin-liveprod-logs.service
systemctl enable --now devin-liveprod-logs.timer
docker build -t hl-liveprod-logs:mcp-1 devin-logs
docker stack deploy --resolve-image never -c devin-logs/stack.yml devin-liveprod-logs
```

Verify the service is ready and a request without the token returns HTTP 401.
In Devin, add an HTTP MCP under **Customize → MCPs → Myself** with endpoint
`https://liveprod-logs.stevin.app/mcp` and Authorization header
`Bearer <dedicated token>`. Run **Test tools** and verify the only listed
tool is `query_liveprod_events`. In a Devin session, call it with a recent
lookback. Verify the result identifies `liveprod_core` and reports a fresh
collection time.

To revoke access at the server, remove the stack. Disable the timer if the
snapshot is no longer needed. Remove the personal MCP in Devin and retire the
Docker secret after its service is gone.

```sh
docker stack rm devin-liveprod-logs
systemctl disable --now devin-liveprod-logs.timer
```
