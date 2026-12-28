# StartupGen AI — Monitoring Guide (Prometheus & Grafana Cloud)

StartupGen AI exposes:
1. A protected **Prometheus `/metrics` endpoint** (`Authorization: Bearer <METRICS_AUTH_TOKEN>`).
2. An optional, non-blocking **OpenTelemetry OTLP HTTP background exporter** that pushes metrics directly to **Grafana Cloud** (ideal for Render Free Tier, which does not run a separate collector sidecar).

---

## 1. Metrics Exported

| Group | Metric | Type | Labels |
|---|---|---|---|
| **HTTP** | `http_requests_total` | Counter | `method`, `route`, `status` |
| **HTTP** | `http_request_duration_seconds` | Histogram | `method`, `route` |
| **HTTP** | `http_requests_in_flight` | Gauge | `method` |
| **HTTP** | `http_exceptions_total` | Counter | `method`, `route`, `exception_type` |
| **MongoDB** | `mongodb_connected` | Gauge | *(none — `1` connected, `0` unavailable)* |
| **MongoDB** | `mongodb_commands_total` | Counter | `command`, `collection`, `status` |
| **MongoDB** | `mongodb_command_duration_seconds` | Histogram | `command`, `collection`, `status` |
| **AI** | `ai_requests_total` | Counter | `provider`, `model`, `operation`, `outcome` |
| **AI** | `ai_request_duration_seconds` | Histogram | `provider`, `model`, `operation` |
| **AI** | `ai_retries_total` | Counter | `provider`, `model`, `status_code` |
| **AI** | `ai_rate_limit_errors_total` | Counter | `provider`, `model`, `operation` |
| **Process** | `process_cpu_seconds_total`, `process_resident_memory_bytes`, `python_gc_*` | Standard | *(from `prometheus_client`)* |

> **Security & Cardinality:** Route labels use FastAPI route templates (e.g., `/api/v1/projects/{project_id}`), never raw paths or IDs. MongoDB collection names are allowlisted (`users`, `projects`, `reports`, `conversations`, `milestones`, `rate_limits`, else `other`). User IDs, emails, project IDs, IPs, JWTs, prompts, and raw errors are never recorded.

---

## 2. Local Prometheus Verification

1. Set a temporary token in `backend/.env` (optional in local dev; **required** in production):
   ```env
   METRICS_ENABLED=true
   METRICS_AUTH_TOKEN=replace-with-a-random-32-plus-char-token
   ```
2. Start the backend:
   ```powershell
   cd backend
   .\.venv\Scripts\uvicorn.exe app.main:app --reload
   ```
3. Generate some traffic (`GET /health`, `GET /ready`).
4. Scrape `/metrics` with your Bearer token:
   ```powershell
   curl.exe -H "Authorization: Bearer YOUR_TOKEN" http://127.0.0.1:8000/metrics
   ```
   Without the token, `/metrics` returns `401 Unauthorized`.

---

## 3. Grafana Cloud Setup

1. Create a **Grafana Cloud Free** account and stack at https://grafana.com/products/cloud/.
2. In your **Grafana Cloud Portal**, open **OpenTelemetry** → **Configure** (or **Connections → OpenTelemetry**):
   - Note the **OTLP Endpoint**, which looks like:
     `https://otlp-gateway-<region>.grafana.net/otlp/v1/metrics`
   - Note the **Instance ID** (numeric string).
3. Create a least-privilege **Cloud Access Policy / API Token**:
   - Scope: **`metrics:write`** only (no admin or logs/traces write needed).
   - Copy the generated token immediately (it starts with `glc_`).
4. Build the Basic auth credential (base64 of `<instance_id>:<token>`):
   ```powershell
   $pair = "<INSTANCE_ID>:<GLC_TOKEN>"
   [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($pair))
   ```
   Store the result in `GRAFANA_CLOUD_OTLP_AUTH` (never commit it to Git).

---

## 4. Render Environment Variables

Configure these in **Render Dashboard → `startupgen-ai-backend` → Environment**:

| Variable | Value |
|---|---|
| `METRICS_ENABLED` | `true` |
| `METRICS_AUTH_TOKEN` | Strong random secret (≥ 32 characters) |
| `OTLP_METRICS_ENABLED` | `true` (once Grafana Cloud credentials are set) |
| `OTLP_METRICS_ENDPOINT` | `https://otlp-gateway-<region>.grafana.net/otlp/v1/metrics` |
| `OTLP_EXPORT_INTERVAL_SECONDS` | `60` |
| `GRAFANA_CLOUD_OTLP_AUTH` | Base64 `<instance_id>:<glc_token>` |

Do **not** store real credentials in `render.yaml`, `.env.example`, or Git.

---

## 5. Querying & Importing the Dashboard

1. Open your Grafana Cloud stack → **Explore**.
2. Select your Prometheus / Mimir datasource (usually named `grafanacloud-<stack>-prom`).
3. Run a test query:
   ```promql
   sum by (method, status) (rate(http_requests_total[5m]))
   ```
4. To import the dashboard:
   - Go to **Dashboards → New → Import**.
   - Upload `monitoring/grafana-dashboard.json`.
   - Select your Prometheus datasource and click **Import**.

---

## 6. Security Notes

- `GET /metrics` is excluded from OpenAPI docs (`/docs`, `/openapi.json`).
- In production (`ENVIRONMENT=production`), `METRICS_AUTH_TOKEN` is rejected at startup if it is shorter than 32 characters or looks like a placeholder. If it is unset, `/metrics` **fails closed** with `401 Unauthorized` (and logs a startup warning) — never exposing an unprotected endpoint.
- Token comparison uses `secrets.compare_digest` (constant-time).
- The OTLP exporter uses HTTPS only, enforces a 10s request timeout, throttles failure logs (once per 5 minutes), and never logs credentials or interrupts API requests.

---

## 7. Render Free Tier Sleep Behavior

- Render Free Tier sleeps after **15 minutes of inactivity**.
- While sleeping, no metrics are pushed — gaps in Grafana graphs during idle periods are expected.
- Upon waking (cold start ~30–60s), the FastAPI lifespan restarts the background OTLP exporter and resumes pushing metrics on the next interval.
- **Note on Synthetic Monitoring:** If you add a Grafana Cloud Synthetic Monitoring ping to `/health` every 1–5 minutes, it will keep the free instance awake continuously and consume most of the 750 free instance-hours/month.
