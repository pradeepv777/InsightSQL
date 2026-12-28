# InsightSQL

Upload any CSV, Excel, Parquet, or JSON file and ask questions in plain English. InsightSQL turns your question into safe, read-only SQL, runs it against your data, and gives you a grounded answer with tables, charts, and the exact query it ran.

**Live:** [insight-sql-rose.vercel.app](https://insight-sql-rose.vercel.app/)

---

## Features

- **Natural language to SQL** - Powered by Groq LPU inference (with OpenAI support and an offline rule-based fallback) returning structured JSON responses.
- **Read-only AST security sandbox** - Every generated query is parsed into an Abstract Syntax Tree (AST) with `sqlglot` to enforce single-statement `SELECT` queries, block writes/DDL anywhere in the query (including inside CTEs), deny system schemas/catalogs, block unsafe functions, and restrict access to the active dataset's tables.
- **Schema-aware RAG grounding** - Indexes table schemas, data types, null profiles, and business definitions with BM25 lexical ranking so prompts stay grounded in exact column names.
- **Multi-turn follow-ups** - Carries recent conversation turns and their executed SQL forward so refinements like *"only show age and charges"* or *"filter to India after 2018"* keep earlier context.
- **Execution self-correction** - When a generated query hits a runtime SQL error, InsightSQL feeds the exact error back to the model for one bounded repair attempt and re-validates the repaired SQL through the AST policy before running it.
- **Automatic ingestion & profiling** - Parses CSV, Excel (`.xlsx`, `.xls`), Parquet, and JSON files with type inference, identifier sanitization, duplicate-header disambiguation, zip-bomb checks, and column profiling.
- **Fast-paths & smart formatting** - Answers row/column counts, column listings, missing-value profiles, and dictionary lookups directly from cached metadata, formats currencies/counts/years/small decimals cleanly, and splits multi-table comparisons (`UNION ALL` with headings) into named sections.
- **Bounded execution** - Runs user queries on a dedicated read-only engine with statement timeouts (`QUERY_TIMEOUT_MS`) and hard row caps (`MAX_RESULT_ROWS`).

---

## Example Questions

You do not need to know SQL or exact column names. Ask things like:

- *"How big is this file?"*
- *"What's the average house price here?"*
- *"Which ocean proximity area is the most expensive?"*
- *"Did women survive more than men?"*
- *"Who has the highest charge and who has the lowest? Show both."*
- *"Only show their age and charges."*
- *"Are there any missing values in this data?"*
- *"What does the attrition column mean?"*

---

## Architecture

<img width="1774" height="887" alt="Text-to-SQL Architecture Diagram" src="https://github.com/user-attachments/assets/24b960fa-8d4c-4ecf-9381-bac1a0cef69f" />

---

## Security & Guardrails

| Layer | Policy | Enforcement |
| :--- | :--- | :--- |
| **AST Validation** | Read-only enforcement | `sqlglot` parses SQL and rejects non-`SELECT` roots plus any write/DDL node (`INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `CREATE`, `TRUNCATE`, `COMMAND`, `INTO`) nested in CTEs or subqueries. |
| **Isolation** | Table allowlists & ownership | Restricts queries to tables belonging to the active dataset and enforces `owner_id` scoping on datasets and conversations. |
| **System Protection** | Catalog blocking | Blocks `pg_catalog`, `information_schema`, `pg_toast`, and SQLite catalog tables (`sqlite_master`, `sqlite_schema`, etc.). |
| **Injection Defense** | Single-statement boundary | Rejects semicolon-chained statements and blocks unsafe functions (`pg_sleep`, `pg_read_file`, `dblink`, `load_extension`, etc.). |
| **Resource Limits** | Bounded queries & uploads | Enforces `QUERY_TIMEOUT_MS` (5,000 ms default), `MAX_RESULT_ROWS` (500 default), upload size caps, and per-IP rate limits. |
| **Database Engine** | Read-only execution | Dedicated `query_engine` runs with `PRAGMA query_only=ON` + progress-handler timeout on SQLite and `default_transaction_read_only=on` + `statement_timeout` on PostgreSQL. |

---

## Tech Stack

- **Backend:** Python 3.12+, FastAPI, Uvicorn, Pydantic v2, SQLAlchemy 2.0, Psycopg 3
- **Database:** PostgreSQL 16 (or SQLite for lightweight local/demo runs)
- **LLM Inference:** Groq API / OpenAI-compatible client
- **SQL Security:** `sqlglot`
- **Data Processing:** Pandas, PyArrow, OpenPyXL
- **Frontend:** React 19, TypeScript, Tailwind CSS v4, Vite, Lucide Icons
- **Testing & Infra:** Pytest, HTTPX, Docker, Docker Compose

---

## Run Locally

### Option 1: Docker Compose

```bash
git clone https://github.com/pradeepv777/InsightSQL.git
cd InsightSQL
cp .env.example .env
# Add your GROQ_API_KEY (or LLM_API_KEY) and POSTGRES_PASSWORD to .env
docker compose up --build
```

- **Backend API:** `http://localhost:8000`
- **API Docs:** `http://localhost:8000/docs`

### Option 2: Manual Setup

1. **Backend:**
   ```bash
   cd backend
   python -m venv venv
   source venv/bin/activate  # Windows: venv\Scripts\activate
   pip install -r requirements.txt
   uvicorn app.main:app --reload --port 8000
   ```
   Configure `DATABASE_URL` (PostgreSQL or `sqlite:///./ai_analyst.db`) and `GROQ_API_KEY` in `.env`.

2. **Frontend:**
   ```bash
   cd frontend
   npm install
   npm run dev
   ```
   Open `http://localhost:5173` (Vite proxies `/api` requests to `http://localhost:8000`).

---

## Testing

```bash
cd backend
python -m pytest tests/ -v
```

| Test File | Covers |
| :--- | :--- |
| `test_sql_policy.py` | AST enforcement, write-in-CTE blocking, system catalog/function blocking, row-cap clamping, SQLite timeout |
| `test_api.py` | CRUD routes, API key auth, rate limits, owner isolation, cross-owner conversation ID collisions, shared-dataset deletion |
| `test_ingestion.py` | Identifier sanitization, CSV/JSON/Parquet roundtrips, TTL expiration cleanup |
| `test_sql_generator_fallback.py` | Offline fallback column selection, rate comparison grouping, SQLite numeric type detection |
| `test_summary_formatting.py` | Currency vs percentage detection, ID/year/negative/decimal formatting, heading detection |
| `test_self_correction.py` | Execution failure repair loop (positive, negative, unfixable, offline paths) |
| `test_evaluation.py` | Analytical benchmark scenarios (aggregations, filters, rankings, duplicates, nulls, follow-ups, ambiguity, security) |
| `test_multi_datasets.py` | Cross-domain queries across medical and housing schemas |
| `test_repro_regression.py` | Separate-section highest/lowest queries and multi-turn column/filter refinements |

Frontend build verification:

```bash
cd frontend
npm run build
```

---

## Project Structure

```text
InsightSQL/
├── backend/
│   ├── app/
│   │   ├── api/v1/endpoints/   # datasets, conversations, health routes
│   │   ├── core/               # config, database engines, logging, security
│   │   ├── models/             # SQLAlchemy models
│   │   ├── schemas/            # Pydantic request/response schemas
│   │   └── services/           # ingestion, orchestrator, rag, sql_generator, sql_policy
│   ├── tests/                  # pytest evaluation & regression suite
│   ├── Dockerfile
│   └── requirements.txt
├── frontend/
│   ├── src/
│   │   ├── components/         # ChatInput, ChatMessage, DataTable, ThemeToggle, WelcomeUpload
│   │   ├── utils/              # TSV export & clipboard helpers
│   │   ├── App.tsx
│   │   ├── api.ts
│   │   └── types.ts
│   └── package.json
├── Test-Data/                  # Sample CSV datasets (HR, housing, medical, Netflix, Titanic)
├── docker-compose.yml
└── README.md
```
