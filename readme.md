# Awin MCP Server

An MCP (Model Context Protocol) server that wraps the **Awin Affiliate API**
(publisher side) and exposes reporting/transaction data as MCP tools, so an
agent (e.g. Claude) can answer questions like "Wie war der Otto-Umsatz
letzten Monat?". Designed to run as a container on **Google Cloud Run**.

## Tools

| Tool | Description |
|---|---|
| `awin_get_accounts()` | Lists Awin accounts accessible with the configured token. |
| `awin_advertiser_report(publisher_id, start, end)` | Aggregated per-advertiser performance for a date range (`YYYY-MM-DD`, Europe/Berlin). |
| `awin_transactions(publisher_id, start, end, date_type="transaction")` | Individual transactions; long ranges are automatically chunked into monthly windows. |
| `awin_programmes(publisher_id)` | Programmes/commission groups the publisher is joined to. |

## Design assumptions (documented, not asked back)

- We are an Awin **publisher**, so all report/transaction calls are scoped
  under `/publishers/{publisherId}/...`.
- Dates are `YYYY-MM-DD` strings interpreted in **Europe/Berlin**.
- Awin's transaction endpoint only accepts ~31 day windows, so
  `awin_transactions` auto-splits longer ranges into calendar-month chunks
  and merges the results.
- Rate limiting (max 20 req/min to Awin) is enforced **per server
  instance** via an in-process sliding-window limiter. Caching is also
  per-instance, in-memory, with a 5 minute default TTL. If you scale Cloud
  Run to multiple instances, each instance keeps its own limiter/cache —
  consider Cloud Run `min-instances=1` / `max-instances=1`, or swap in
  Redis/Memorystore, if you need a strictly global limit.
- The MCP endpoint itself is protected by a simple shared-secret bearer
  token (`MCP_AUTH_TOKEN`), checked on every HTTP request via middleware.

## Environment variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `AWIN_TOKEN` | yes | — | Awin OAuth2 bearer token. Never commit this. |
| `MCP_AUTH_TOKEN` | recommended | — | Shared secret clients must send as `Authorization: Bearer <token>`. If unset, the server logs a warning and runs **unprotected**. |
| `PORT` | no | `8080` | Port to listen on. Cloud Run sets this automatically. |
| `AWIN_CACHE_TTL` | no | `300` | Seconds to cache report/transaction responses in memory. |
| `AWIN_RATE_LIMIT` | no | `20` | Max calls per 60s window to the Awin API. |
| `LOG_LEVEL` | no | `INFO` | Python logging level. |

## Local development

Install dependencies:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

### Run in HTTP mode (what Cloud Run uses)

```bash
export AWIN_TOKEN=xxx
export MCP_AUTH_TOKEN=local-dev-secret
export PORT=8080
python awin_mcp.py
```

The server listens on `http://0.0.0.0:8080/mcp` (FastMCP's default
streamable-HTTP path). Test it with curl or any MCP-aware client, sending
`Authorization: Bearer local-dev-secret`.

### Run in stdio mode (for quick local tool testing, e.g. with Claude Desktop)

`awin_mcp.py` is built around `mcp.run(transport="streamable-http")` for
Cloud Run. For local stdio testing without touching the file, run it
through the MCP CLI dev tools instead:

```bash
pip install "mcp[cli]"
AWIN_TOKEN=xxx mcp dev awin_mcp.py
```

This launches the MCP Inspector against the tool definitions for
interactive testing.

## Build & run the container locally

```bash
docker build -t awin-mcp .
docker run --rm -p 8080:8080 \
  -e AWIN_TOKEN=xxx \
  -e MCP_AUTH_TOKEN=local-dev-secret \
  awin-mcp
```

## Deploy to Google Cloud Run

### 1. Store secrets in Secret Manager (never as plaintext env vars)

```bash
echo -n "your-awin-token" | gcloud secrets create AWIN_TOKEN --data-file=-
echo -n "your-mcp-shared-secret" | gcloud secrets create MCP_AUTH_TOKEN --data-file=-

# Grant the Cloud Run runtime service account access to the secrets.
gcloud secrets add-iam-policy-binding AWIN_TOKEN \
  --member="serviceAccount:YOUR_RUNTIME_SA@YOUR_PROJECT.iam.gserviceaccount.com" \
  --role="roles/secretmanager.secretAccessor"

gcloud secrets add-iam-policy-binding MCP_AUTH_TOKEN \
  --member="serviceAccount:YOUR_RUNTIME_SA@YOUR_PROJECT.iam.gserviceaccount.com" \
  --role="roles/secretmanager.secretAccessor"
```

### 2. Build & push the image

```bash
gcloud builds submit --tag gcr.io/YOUR_PROJECT/awin-mcp
```

### 3. Deploy, wiring secrets in as environment variables

```bash
gcloud run deploy awin-mcp \
  --image gcr.io/YOUR_PROJECT/awin-mcp \
  --region europe-west1 \
  --platform managed \
  --no-allow-unauthenticated \
  --set-secrets="AWIN_TOKEN=AWIN_TOKEN:latest,MCP_AUTH_TOKEN=MCP_AUTH_TOKEN:latest" \
  --timeout=3600
```

Notes:

- `--no-allow-unauthenticated` adds a second layer of protection via Cloud
  IAM in addition to the application-level `MCP_AUTH_TOKEN` check. Use
  `--allow-unauthenticated` only if you intentionally want the endpoint
  reachable without Google IAM credentials (the `MCP_AUTH_TOKEN` check
  still applies in that case).
- **Request timeout**: Cloud Run's default request timeout is 5 minutes,
  configurable up to 60 minutes (`--timeout=3600` above). MCP clients may
  hold a streamable-HTTP connection open for the duration of a session, so
  set this as high as your client's longest expected session, up to the
  60-minute ceiling.
- Cloud Run only routes HTTP(S) traffic and injects `$PORT`; the server
  already binds to `0.0.0.0:$PORT`, so no further config is needed there.

## Example client configuration

For an MCP client that supports streamable-HTTP transport (e.g. Claude
Desktop / Claude Code with a remote MCP server), point it at the Cloud Run
URL's `/mcp` path and send the shared secret as a bearer token:

```json
{
  "mcpServers": {
    "awin": {
      "url": "https://awin-mcp-xxxxx-ew.a.run.app/mcp",
      "headers": {
        "Authorization": "Bearer your-mcp-shared-secret"
      }
    }
  }
}
```

If you deployed with `--no-allow-unauthenticated`, the client also needs a
valid Google-signed identity token in addition to the header above (e.g. via
an IAM-aware proxy/sidecar, or `gcloud auth print-identity-token` for manual
testing).
