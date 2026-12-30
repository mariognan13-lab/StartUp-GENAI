# StartupGen AI

An AI-powered workspace for validating startup ideas and creating business plans, financial projections, and pitch decks.

**Live app:** [startup-genai.mariognan13.workers.dev](https://startup-genai.mariognan13.workers.dev/)

## Features

- Startup idea analysis, validation, and SWOT reports.
- Market research and competitor analysis grounded in Tavily sources.
- Business Model Canvas, financial planning, business plans, and pitch decks.
- AI mentor conversations and comparisons across startup projects.
- Saved reports, milestones, and progress tracking.
- Business plan exports to PDF and Word, and pitch deck exports to PowerPoint.
- Account authentication, user and admin dashboards, and Grafana monitoring.

## Tech stack

| Component | Technologies |
| --- | --- |
| Frontend | React, Vite, Tailwind CSS, React Router |
| Backend | Python, FastAPI, Uvicorn |
| Database | MongoDB Atlas |
| AI and research | Groq, Tavily |
| Monitoring | OpenTelemetry, Prometheus metrics, Grafana Cloud |
| Hosting | Cloudflare Workers frontend, Render backend |

## Run locally

### Backend

From the repository root, run these commands in PowerShell:

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Configure `backend/.env` with your MongoDB connection, JWT secret, and provider credentials. See the [backend documentation](backend/README.md) for configuration, API endpoints, and tests. Start the API:

```powershell
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Interactive API documentation is available at [localhost:8000/docs](http://127.0.0.1:8000/docs).

### Frontend

In a second PowerShell terminal, from the repository root:

```powershell
cd frontend
npm ci
Copy-Item .env.example .env
npm run dev
```

The development site runs at [localhost:5173](http://localhost:5173). The example environment points `VITE_API_BASE_URL` to the local backend.

## Deployment and monitoring

The [Render Blueprint](render.yaml) defines the backend service. For production frontend builds, set `VITE_API_BASE_URL` to the HTTPS backend URL before running `npm run build` in `frontend/`. Set the backend's `ALLOWED_ORIGINS` to include the exact frontend origin: `https://startup-genai.mariognan13.workers.dev`.

See the [monitoring guide](monitoring/README.md) for Grafana dashboards and telemetry configuration.

Local Word documents (`.doc`, `.docx`, and `.docm`) are excluded from version control by the root `.gitignore`.
