# StartupGen AI monitoring

The [Grafana Cloud dashboard](https://wisebicycle2063.grafana.net/d/startupgen-ai-backend) lives in the **StartupGen AI** folder. Its source is [grafana-dashboard.json](grafana-dashboard.json). FastAPI exports OTLP over HTTPS to Grafana Cloud. No sidecar is required.

## Reading the dashboard

Select the environment first. Every query filters on `job="startupgen-ai-backend"` and `deployment_environment`. The default is production. **Telemetry** shows whether Cloud received a CPU sample in the last three minutes. A sleeping Render instance, a stopped process, an incorrect selection or missing credentials can all cause a silent period. Rate panels need at least two observations.

The API component selector filters incoming HTTP traffic, including page attribution, routes and exceptions. In-flight counts are service-wide because the destination is not yet known when middleware accepts a request. User, provider, database and process panels also cover the entire selected environment.

| View | Interpretation |
|---|---|
| Frontend page to API component | Requests received by FastAPI with an allowlisted `X-StartupGen-Page` header. This records the active page at dispatch, including background fetches and downloads. The header is self-reported and has no authorization role. |
| Request rate, errors and latency | FastAPI route tags identify the destination. Health checks and CORS preflight traffic are separate. Route labels use templates. Latency ends at response headers. |
| User monitoring | Registered accounts, successful registrations and accounts created or logged in during the past 24 hours. Counts refresh from MongoDB roughly every minute. The last successful values can persist through database outages. |
| Outbound HTTP | HTTP attempts by AI or Research, destination, operation and status. Includes individual retries, timeouts and transport failures. Exporter traffic is excluded. |
| AI monitoring | Logical AI requests including retry delays, outcomes, rate limits and retries. One logical request can make multiple outbound calls. |
| Database and system | MongoDB reachability, commands, latency, CPU and resident memory. The memory gauge uses the 512 MiB plan reference. |

Range totals use Prometheus `increase()`. They are estimates and may miss the first event on a new series. No caller IDs, raw paths, query strings, emails, prompts, payloads or credentials belong in metrics. Unrecognized page names become `other`. A missing page header contributes only to API totals. Browser failures that never reach FastAPI cannot be counted here.

## Credentials and deployment

Use a stack-scoped Grafana Cloud access policy with only `metrics:write`. The application needs no Grafana management or read permissions. In the Cloud OpenTelemetry configuration, use the numeric **stack ID** and the token issued for that policy. Store Base64 of the UTF-8 bytes of `<stack-id>:<token>` in `GRAFANA_CLOUD_OTLP_AUTH`. Encoding the token alone omits the required username. Base64 is reversible, so protect this value as a secret.

| Backend setting | Required value |
|---|---|
| `METRICS_ENABLED` | `true` |
| `OTLP_METRICS_ENABLED` | `true` for push |
| `OTLP_METRICS_ENDPOINT` | `https://otlp-gateway-prod-ap-south-1.grafana.net/otlp/v1/metrics` for this stack |
| `OTLP_EXPORT_INTERVAL_SECONDS` | `60` |
| `GRAFANA_CLOUD_OTLP_AUTH` | Encoded credential stored only on the backend |
| `METRICS_AUTH_TOKEN` | Independent random bearer secret of at least 32 characters for direct scrapes |

The [Render Blueprint](../render.yaml) enables push, configures the gateway and requests a generated scrape secret. For an existing Render service, set the OTLP credential in **Environment** before deploying. Render ignores `sync: false` entries on subsequent Blueprint updates. Verify all settings above for a service managed outside the Blueprint. Check that production `ALLOWED_ORIGINS` contains only the exact deployed frontend origins. Deploy the backend and the frontend together for page attribution. Only the public API URL belongs in `VITE_API_BASE_URL`.

Keep `MONGODB_URI`, `JWT_SECRET_KEY`, `GROQ_API_KEY` and `TAVILY_API_KEY` separate from monitoring secrets. Never put credentials in dashboard JSON, a Vite variable, Git or terminal output. For rotation, install a replacement, verify fresh samples, then revoke the old token after checking other consumers.

For a service created directly with the Render CLI, the production start command can load these six backend secrets from **Environment > Secret Files > startupgen.env** using `--env-file /etc/secrets/startupgen.env`. Keep the non-secret settings in the service environment. Directly created services do not sync changes from the Blueprint automatically. When rotating a credential, check for a service environment variable with the same name, which takes priority over the file.

## Local verification

Run from the repository root in PowerShell with a configured, ignored `backend/.env`. Use an appropriate development database. Normal application startup checks indexes and may create missing ones.

```powershell
cd backend
$env:ENVIRONMENT = 'development'
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

The process override keeps localhost origins and traffic in development. Select **development** in Grafana. From a second terminal, exercise `/health`, `/ready` and the frontend across several export intervals. Direct scrapes use a bearer token. The production endpoint returns 401 if the token is absent or wrong. Push works independently of scraping. Avoid ingesting the same process by both methods.

Run the isolated test suites from the repository root. The backend test configuration disables dotenv loading during collection. Leave live credentials out of the test process environment.

```powershell
node --test frontend/tests/requestPage.test.js
cd backend
.\.venv\Scripts\python.exe -m pytest -q
```

## Managing Grafana with gcx

From the repository root, confirm the active stack, permissions, folder, dashboard version and datasource before updating.

```powershell
gcx config check
gcx datasources list -o table
gcx dashboards list-versions startupgen-ai-backend -o table
gcx dashboards install -f monitoring/grafana-dashboard.json --folder startupgen-ai --datasource grafanacloud-prom
gcx dashboards snapshot startupgen-ai-backend --var environment=development --since 30m --output-dir "$env:TEMP/startupgen-inspect"
```

The import input selects the Prometheus datasource. A self-hosted scraper must supply matching `job` and `deployment_environment` labels. Example checks in Grafana Explore follow.

```promql
sum by (component, status) (rate(http_requests_total{job="startupgen-ai-backend",deployment_environment="production"}[5m]))
```

```promql
sum by (page, component) (increase(startupgen_page_requests_total{job="startupgen-ai-backend",deployment_environment="production"}[1h]))
```

```promql
sum by (destination, operation, status) (rate(startupgen_outbound_requests_total{job="startupgen-ai-backend",deployment_environment="production"}[5m]))
```
