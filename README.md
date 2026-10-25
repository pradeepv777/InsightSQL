# InsightSQL

InsightSQL is a conversational data analytics engine that translates natural language business questions into executable SQL queries.

---

## Key Features

- **Sub-Second Query Synthesis**: Integrates Groq LPU inference for ultra-fast, low-latency SQL code generation with deterministic JSON output schemas.
- **AST-Level Security Sandbox**: Evaluates all generated queries using `sqlglot` to enforce single-`SELECT` statements, reject destructive DDL/DML, block system schemas (`pg_catalog`, `information_schema`), and restrict queries to authorized table allowlists.
- **Schema-Aware Retrieval (RAG)**: Indexes table schemas, data types, null profiles, and business definitions using a BM25 lexical ranking engine to ground LLM prompts with exact catalog context.
- **Conversational Memory & Multi-Turn Context**: Maintains conversational state across dialogue turns, resolving contextual follow-ups (*e.g., "Now filter for Bangalore"*) and tracking query lineage.
- **Automated Dataset Ingestion**: Ingests CSV, Excel, Parquet, and JSON datasets with automatic data type inference, column statistics profiling, and schema generation.
- **Bounded Execution Engine**: Implements strict query timeouts (5000ms), result pagination/row caps, and isolated database sessions to safeguard database stability.
- **12-Scenario Verification Suite**: Includes comprehensive automated test suites benchmarking aggregations, rankings, filters, multi-turn contexts, and destructive injection attacks.

---

## Architecture

<img width="1774" height="887" alt="Text-to-SQL Architecture Diagram" src="https://github.com/user-attachments/assets/24b960fa-8d4c-4ecf-9381-bac1a0cef69f" />


---

## Security & Guardrails

InsightSQL prevents untrusted code execution using defense-in-depth security policies:

| Layer | Policy | Enforcement Mechanism |
| :--- | :--- | :--- |
| **AST Validation** | Read-Only Enforcement | `sqlglot` parses queries into an Abstract Syntax Tree, rejecting any statement that is not a solitary `SELECT`. |
| **Isolation** | Table Allowlists | Restricts queries solely to the tables associated with the active dataset. |
| **System Protection**| System Schema Block | Explicitly denies access to `pg_catalog`, `pg_temp`, and `information_schema`. |
| **Injection Defense**| Statement Boundary | Blocks semicolon-chained multi-statements (`SELECT ...; DROP TABLE ...`). |
| **Resource Limits** | Statement Timeout | Configures PostgreSQL session-level timeouts (`SET statement_timeout = 5000`) and limits return rows. 

---

## Tech Stack

- **Backend Framework**: Python 3.12+, FastAPI, Uvicorn, Pydantic v2
- **Database & ORM**: PostgreSQL 16, SQLAlchemy 2.0, Psycopg 3
- **LLM Inference**: Groq API (Ultra-low latency inference via open-weights models) / OpenAI fallback
- **SQL Parser & Security**: `sqlglot`, `sqlparse`
- **Data Ingestion**: Pandas, PyArrow, OpenPyXL
- **Frontend** *(Optional UI)*: React 19, TypeScript, Tailwind CSS v4, Vite, Lucide Icons
- **Infrastructure & Testing**: Docker, Docker Compose, Pytest, HTTPX

---

## Quickstart

### Prerequisites
- [Docker](https://www.docker.com/) & Docker Compose **OR** Python 3.12+ with PostgreSQL installed locally.
- Groq API Key (or OpenAI API Key).

---

### Option 1: Run with Docker Compose (Recommended)

1. **Clone the repository:**
   ```bash
   git clone https://github.com/pradeepv777/InsightSQL.git
   cd InsightSQL
   ```

2. **Configure environment:**
   ```bash
   cp .env.example .env
   ```
   Open `.env` and set your Groq or OpenAI API key.

3. **Start the containers:**
   ```bash
   docker compose up --build
   ```

   - **Backend API**: `http://localhost:8000`
   - **Interactive API Docs**: `http://localhost:8000/docs`

---

### Option 2: Local Development Setup

#### 1. Database Setup
Ensure PostgreSQL is running locally and create a database named `ai_analyst`:
```sql
CREATE DATABASE ai_analyst;
```

#### 2. Backend Setup
```bash
cd backend

# Create and activate virtual environment
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt

# Start FastAPI server
uvicorn app.main:app --reload --port 8000
```

#### 3. Frontend Setup (Optional)
```bash
cd frontend
npm install
npm run dev
```
Access the web client at `http://localhost:5173`.

---

## Deploy for Free

A split deployment is the only setup that stays free past 30 days. Vercel cannot host the backend: its functions cap request bodies at 4.5 MB (uploads are up to 100 MB) and run statelessly.

| Component | Host | Free limits |
| :--- | :--- | :--- |
| Frontend (static) | **Vercel Hobby** | No card, never sleeps |
| Backend (Docker) | **Render Free web service** | 512 MB RAM, sleeps after 15 min idle |
| Database | **SQLite inside the container** | Ephemeral: resets on restart/deploy |

**Demo mode.** `render.yaml` presets `DATABASE_URL=sqlite:////tmp/ai_analyst.db`, so uploaded datasets and chat history disappear whenever Render restarts the container (idle sleep, deploy, crash, platform maintenance). For a sample demo that is fine. For durable data, switch to the optional Neon Postgres below.

Do not use Render's free Postgres: it is deleted 30 days after creation. Render's free tier also has no persistent disk.

### 1. Backend (Render)

1. Push this repo to GitHub, then in Render choose **New → Blueprint** and select it. `render.yaml` defines the service.
2. Fill the prompted secrets:
   - `GROQ_API_KEY` — your Groq key.
   - `ALLOWED_ORIGINS` — JSON array with the Vercel origin, e.g. `["https://your-app.vercel.app"]` (no trailing slash).
3. Deploy and verify `https://<service>.onrender.com/api/v1/health` reports `"database": "connected"`.

The blueprint lowers `MAX_UPLOAD_MB` to 20 and `MAX_IMPORT_ROWS` to 100000 to fit the 512 MB instance.

### 2. Frontend (Vercel)

1. Import the repo in Vercel and set **Root Directory** to `frontend` (the Vite preset is detected).
2. Add environment variables:
   - `VITE_API_URL` = `https://<service>.onrender.com`
   - `VITE_MAX_UPLOAD_MB` = `20` (must match the backend)
3. Deploy, then add that Vercel URL to `ALLOWED_ORIGINS` on Render and redeploy the backend.

`frontend/src/api.ts` prefixes every request with `VITE_API_URL`; when it is unset, requests stay relative and the Vite dev proxy handles local development.

**Expected trade-offs:** the first request after 15 idle minutes waits ~30–60s for Render to wake the container, and any data uploaded before a restart is gone. Both are acceptable for a demo.

### Optional: durable data with Neon

1. Create a project at [neon.com](https://neon.com) and copy the **direct** (non-`-pooler`) connection string.
2. Rewrite the scheme for SQLAlchemy/psycopg:
   ```text
   postgresql+psycopg://USER:PASSWORD@ep-xxx.aws.neon.tech/neondb?sslmode=require
   ```
   Avoid the `-pooler` host: PgBouncer transaction mode conflicts with psycopg's prepared statements.
3. In Render, set `DATABASE_URL` to that value and redeploy. The app creates its tables on startup.

### Optional: keep the demo warm

A cron job (e.g. cron-job.org) calling `/api/v1/health` every 10 minutes avoids most cold starts, but it does **not** preserve SQLite data and consumes the 750 instance-hour monthly allowance (744 hours in a 31-day month). Leave it out unless the wake-up delay matters.

---

## Testing & Evaluation

InsightSQL includes a comprehensive evaluation and regression suite validating query generation correctness, AST security, and conversational context:

```bash
cd backend
python -m pytest tests/ -v
```

### Test Suite Highlights:
- `test_sql_policy.py`: Verifies AST detection of destructive statements (`DROP`, `DELETE`, `UPDATE`), multi-statement injection, and system schema tampering.
- `test_ingestion.py`: Validates schema type inference, null-rate profiling, and data ingestion limits across file formats.
- `test_evaluation.py`: Evaluates analytical benchmark scenarios across aggregations (`AVG`, `SUM`), filters (`WHERE`), ranking (`TOP K`), duplicates, and null counts.
- `test_hr_questions.py`: Tests domain-specific business queries and multi-turn conversational follow-up resolution.
- `test_self_correction.py`: Deterministically verifies the execution self-correction loop (LLM-mocked positive/negative retry paths).

---

## Project Structure

```text
InsightSQL/
├── backend/
│   ├── app/
│   │   ├── api/v1/endpoints/ # API routes (datasets, conversations, health)
│   │   ├── core/             # Database connection, settings, configuration
│   │   ├── models/           # SQLAlchemy database models & schemas
│   │   ├── schemas/          # Pydantic validation schemas
│   │   └── services/
│   │       ├── ingestion.py  # File parsing & database table creation
│   │       ├── orchestrator.py # Multi-turn conversational controller
│   │       ├── rag.py        # BM25 schema & catalog retrieval
│   │       ├── sql_generator.py # Groq LLM integration & prompt formatting
│   │       └── sql_policy.py # SQLGlot AST validation & security guards
│   ├── tests/                # Automated pytest evaluation suite
│   ├── Dockerfile
│   └── requirements.txt
├── frontend/                 # React 19 + TypeScript + Tailwind CSS UI
├── docker-compose.yml        # Multi-container orchestration
└── README.md
```
