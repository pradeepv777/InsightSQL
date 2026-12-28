import time
import uuid
import re
from typing import Dict, Any, List, Optional
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.core.database import query_engine
from app.models.models import Dataset, DatasetTable, ColumnMetadata, Conversation, Message, QueryRun
from app.services.sql_policy import SQLPolicyValidator, SQLPolicyError
from app.services.sql_generator import SQLGenerator
from app.services.rag import RAGService
from app.core.logging import log_diagnostic_event, logger

_HEADING_COLUMN_NAMES = {
    "heading", "section", "subset", "result_table", "table_name", "heading_name",
}

_PERCENTAGE_RATE_EXCLUSIONS = {"dailyrate", "hourlyrate", "monthlyrate"}
_CURRENCY_KEYWORDS = ("income", "salary", "amount", "price", "revenue", "cost", "charge", "fare")
_COUNT_OR_PCT_KEYWORDS = ("count", "total", "rows", "occurrences", "pct", "percent")
_NON_COMMA_KEYWORDS = ("year", "zip", "postal", "phone")


def _is_percentage_column(name: str) -> bool:
    """Daily/hourly/monthly rates are money, not percentages."""
    col = str(name).lower()
    if "pct" in col or "percent" in col:
        return True
    if any(k in col.replace("_", "") for k in _PERCENTAGE_RATE_EXCLUSIONS):
        return False
    return col.endswith("rate")


def _format_cell_value(val: Any, col_name: str = "") -> str:
    """Consolidated number and currency formatter for analytical summaries."""
    if val is None:
        return "N/A"
    s = str(val).strip()
    if not s:
        return "N/A"
    try:
        num = float(s)
        col = col_name.lower()
        col_compact = col.replace("_", "")
        if col == "id" or col.endswith("_id") or any(k in col for k in _NON_COMMA_KEYWORDS):
            return str(int(num)) if num.is_integer() and "." not in s else s
        is_count_or_pct = any(k in col for k in _COUNT_OR_PCT_KEYWORDS)
        if not is_count_or_pct and (any(k in col for k in _CURRENCY_KEYWORDS) or any(k in col_compact for k in _PERCENTAGE_RATE_EXCLUSIONS)):
            sign = "-" if num < 0 else ""
            return f"{sign}${abs(num):,.2f}"
        if num.is_integer() and "." not in s and "e" not in s.lower():
            return f"{int(num):,}"
        if num.is_integer() and is_count_or_pct:
            return f"{int(num):,}"
        if 0 < abs(num) < 0.01:
            return f"{num:.6g}"
        return f"{num:,.2f}"
    except (ValueError, TypeError):
        return s


def _sanitize_table_names(text_val: str, tables: List[DatasetTable], display_name: str) -> str:
    """Replaces internal physical table names with the dataset's display name."""
    out = text_val
    for tbl in tables:
        if tbl.table_name:
            out = out.replace(tbl.table_name, display_name)
    return out


def _first_non_null_is_numeric(rows: List[List[Any]], col_idx: int) -> bool:
    for r in rows:
        if col_idx < len(r) and r[col_idx] is not None and str(r[col_idx]).strip() != "":
            try:
                float(r[col_idx])
                return True
            except (ValueError, TypeError):
                return False
    return False

class QueryOrchestrator:
    """
    Core Pipeline Coordinator for InsightSQL.
    
    Architectural Lifecycle (12 Steps):
      1. Session & History Persistence: Guarantees user message is saved before external calls.
      2. Dataset Resolution: 5-tier fallback (explicit ID -> prior turn -> last SQL run -> schema match -> single ready dataset).
      3. Fast-Path Optimization: Bypasses LLM/DB for precomputed metadata & data dictionary terms.
      4. RAG Schema Retrieval: BM25 lexical ranking finds relevant table/column documentation.
      5. Multi-Turn Context Assembly: Injects previous assistant turns AND their executed SQL.
      6. LLM SQL Synthesis: Generates candidate query with deterministic JSON schema.
      7. Clarification Routing: Detects genuine business ambiguities without guessing.
      8. AST Security Sandboxing: sqlglot verifies single-SELECT, table allowlists, and no mutations.
      9. Bounded PostgreSQL Execution: Dedicated query engine enforces 5000ms statement_timeout.
     10. Runtime Self-Correction: Feeds Postgres runtime compiler errors back to LLM to auto-repair.
     11. Result Synthesis & Section Splitting: Formats numbers, auto-configures charts, splits UNION headings.
     12. Audit Trail & Diagnostics: Records QueryRun performance metrics and structured telemetry.
    """

    @classmethod
    def _finish(
        cls,
        db: Session,
        conversation_id: str,
        answer: str,
        diag: Dict[str, Any],
        *,
        status: str = "success",
        sql: Optional[str] = None,
        columns: Optional[List[str]] = None,
        rows: Optional[List[List[Any]]] = None,
        row_count: int = 0,
        sections: Optional[List[Dict[str, Any]]] = None,
        visualization: Optional[Dict[str, Any]] = None,
        clarification_question: Optional[str] = None,
        warnings: Optional[List[str]] = None,
        execution_status: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        query_run: Optional[QueryRun] = None,
    ) -> Dict[str, Any]:
        cols = columns or []
        out_rows = rows or []
        out_warnings = warnings or []
        if execution_status is not None:
            diag["execution_status"] = execution_status
        diag["final_status"] = status
        log_diagnostic_event(diag)

        asst_msg = Message(
            conversation_id=conversation_id,
            role="assistant",
            content=answer,
            metadata_json=metadata,
        )
        db.add(asst_msg)
        if query_run is not None:
            db.add(query_run)
        db.commit()
        return {
            "message_id": asst_msg.id,
            "answer": answer,
            "sql": sql,
            "columns": cols,
            "rows": out_rows,
            "row_count": row_count,
            "sections": sections,
            "visualization": visualization,
            "status": status,
            "clarification_question": clarification_question,
            "warnings": out_warnings,
        }

    @classmethod
    def _reject_query(
        cls,
        db: Session,
        conversation_id: str,
        question: str,
        proposed_sql: Optional[str],
        active_dataset: Dataset,
        table_name: str,
        spe: SQLPolicyError,
        diag: Dict[str, Any],
    ) -> Dict[str, Any]:
        diag["sql_validation"] = f"rejected: {spe.message}"
        return cls._finish(
            db, conversation_id, f"Security Policy Rejected Query: {spe.message}", diag,
            status="rejected", sql=proposed_sql, warnings=[spe.message],
            execution_status="not_queried",
            metadata={"sql": proposed_sql, "dataset_id": str(active_dataset.id), "table_name": table_name, "error_category": spe.code},
            query_run=QueryRun(conversation_id=conversation_id, question=question, generated_sql=proposed_sql, status="rejected", error_category=spe.code),
        )

    @classmethod
    def process_message(
        cls,
        db: Session,
        conversation_id: str,
        question: str,
        dataset_ids: Optional[List[str]] = None,
        owner_id: str = "default_user"
    ) -> Dict[str, Any]:
        request_id = str(uuid.uuid4())
        q_lower = question.strip().lower()

        # Telemetry tracker: captures pipeline state at each step for debugging and observability
        diag: Dict[str, Any] = {
            "request_id": request_id,
            "question": question,
            "dataset_id": None,
            "dataset_name": None,
            "table_name": None,
            "retrieved_docs": [],
            "prompt_summary": None,
            "llm_provider": None,
            "llm_model": None,
            "llm_fresh_response": False,
            "generation_mode": None,
            "proposed_sql": None,
            "sql_validation": None,
            "queried_postgres": False,
            "execution_status": "not_queried",
            "execution_ms": 0,
            "row_count": 0,
            "final_status": "in_progress"
        }
        
        # 1. Ensure conversation exists (reject collisions with another owner's conversation_id)
        conv = db.query(Conversation).filter(Conversation.id == conversation_id).first()
        if conv and conv.owner_id != owner_id:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if not conv:
            conv = Conversation(id=conversation_id, owner_id=owner_id, title="Data Analysis")
            db.add(conv)
            db.commit()

        # 2. Record User Message immediately (ensures user question is persisted even if subsequent LLM/DB calls crash)
        user_msg = Message(
            conversation_id=conversation_id,
            role="user",
            content=question
        )
        db.add(user_msg)
        db.commit()

        # 3. Resolve active dataset strictly within caller's owner_id:
        #    Tier A: Explicit dataset_ids passed by caller/frontend
        active_dataset = None
        if dataset_ids and len(dataset_ids) > 0:
            active_dataset = db.query(Dataset).filter(
                Dataset.id.in_(dataset_ids),
                Dataset.owner_id == owner_id,
                Dataset.status == "ready"
            ).first()

        #    Tier B: Conversational memory — inherit dataset from the preceding turn in this conversation
        if not active_dataset:
            last_msg_with_ds = db.query(Message).filter(
                Message.conversation_id == conversation_id,
                Message.metadata_json.isnot(None)
            ).order_by(Message.created_at.desc()).first()
            if last_msg_with_ds and isinstance(last_msg_with_ds.metadata_json, dict):
                prev_ds_id = last_msg_with_ds.metadata_json.get("dataset_id")
                if prev_ds_id:
                    active_dataset = db.query(Dataset).filter(
                        Dataset.id == prev_ds_id,
                        Dataset.owner_id == owner_id,
                        Dataset.status == "ready"
                    ).first()

        #    Tier C: Recent QueryRun history — inspect the table name executed in the last successful query
        if not active_dataset:
            last_qr = db.query(QueryRun).filter(
                QueryRun.conversation_id == conversation_id,
                QueryRun.status == "success"
            ).order_by(QueryRun.created_at.desc()).first()
            if last_qr and last_qr.generated_sql:
                for ds in db.query(Dataset).filter(Dataset.owner_id == owner_id, Dataset.status == "ready").order_by(Dataset.created_at.desc()).all():
                    for t in ds.tables:
                        if t.table_name.lower() in last_qr.generated_sql.lower():
                            active_dataset = ds
                            break
                    if active_dataset:
                        break

        #    Tier D: Schema lexical matching — score caller's ready datasets by column name occurrences in the user prompt
        if not active_dataset:
            all_ready = db.query(Dataset).filter(Dataset.owner_id == owner_id, Dataset.status == "ready").order_by(Dataset.created_at.desc()).all()
            if all_ready:
                best_dataset = None
                best_match_count = 0
                for ds in all_ready:
                    dt = db.query(DatasetTable).filter(DatasetTable.dataset_id == ds.id).first()
                    if dt:
                        match_count = 0
                        for col in dt.columns:
                            c_name = col.column_name.lower()
                            if len(c_name) > 2 and re.search(r'\b' + re.escape(c_name) + r'\b', q_lower):
                                match_count += 2
                        if match_count > best_match_count:
                            best_match_count = match_count
                            best_dataset = ds
                if best_dataset and best_match_count >= 2:
                    active_dataset = best_dataset

        #    Tier E: Default to the caller's most recently uploaded ready dataset
        if not active_dataset:
            active_dataset = db.query(Dataset).filter(Dataset.owner_id == owner_id, Dataset.status == "ready").order_by(Dataset.created_at.desc()).first()

        if not active_dataset:
            return cls._finish(
                db, conversation_id,
                "No dataset is currently uploaded. Please upload a CSV, Excel, Parquet, or JSON file first.",
                diag, status="no_dataset",
                warnings=["Please upload a dataset using the '+' button to begin analysis."],
            )

        diag["dataset_id"] = str(active_dataset.id)
        diag["dataset_name"] = active_dataset.display_name

        # Find tables for active dataset
        all_ds_tables = db.query(DatasetTable).filter(DatasetTable.dataset_id == active_dataset.id).all()
        if not all_ds_tables:
            return cls._finish(
                db, conversation_id, f"Dataset '{active_dataset.display_name}' has no available tables.",
                diag, status="error",
            )

        ds_table = all_ds_tables[0]
        table_name = ds_table.table_name
        diag["table_name"] = table_name

        # If multi-table relational dataset, build full multi-table schema and allow all tables
        if len(all_ds_tables) > 1:
            allowed_tables = {t.table_name for t in all_ds_tables}
            schema_blocks = []
            col_list = []
            for dt in all_ds_tables:
                dt_cols = db.query(ColumnMetadata).filter(ColumnMetadata.dataset_table_id == dt.id).all()
                c_lines = [f"- {c.column_name} ({c.database_type})" for c in dt_cols]
                schema_blocks.append(f"Table: {dt.table_name}\nColumns:\n" + "\n".join(c_lines))
                for c in dt_cols:
                    prof = c.profile_json or {}
                    col_list.append({
                        "name": c.column_name,
                        "type": c.database_type,
                        "table": dt.table_name,
                        "unique_count": prof.get("unique_count"),
                        "samples": prof.get("sample_values", [])[:3],
                    })
            multi_table_schema = "\n\n".join(schema_blocks)
            columns_meta = db.query(ColumnMetadata).filter(ColumnMetadata.dataset_table_id == ds_table.id).all()
        else:
            allowed_tables = {table_name}
            columns_meta = db.query(ColumnMetadata).filter(ColumnMetadata.dataset_table_id == ds_table.id).all()
            col_list = [
                {
                    "name": c.column_name,
                    "type": c.database_type,
                    "unique_count": (c.profile_json or {}).get("unique_count"),
                    "samples": (c.profile_json or {}).get("sample_values", [])[:3],
                }
                for c in columns_meta
            ]
            multi_table_schema = None

        # 4. Fast-Path Optimization: Check for direct metadata profile questions.
        #    Bypasses LLM token spend and DB latency by reading cached ingestion profiles.
        is_single_table = len(all_ds_tables) == 1
        asks_rows_and_cols = is_single_table and bool(
            re.search(
                r"^\s*(?:how\s+big\s+is\s+(?:this|the|my)\s+(?:file|dataset|table|data)|"
                r"(?:what\s+is\s+the\s+)?size\s+of\s+(?:this|the|my)\s+(?:file|dataset|table|data))\s*\??\s*$",
                q_lower,
            )
            or re.search(
                r"^\s*(?:how\s+many|what\s+(?:is|are)\s+the|total|count\s+of|number\s+of|show|give\s+me)?\s*"
                r"(?:rows?|records?)\s+(?:and|&)\s+columns?"
                r"(?:\s+(?:are|does|in|of|this|the|my|dataset|table|data|have|contain|there))*\s*\??\s*$",
                q_lower,
            )
            or re.search(
                r"^\s*(?:how\s+many|what\s+(?:is|are)\s+the|total|count\s+of|number\s+of|show|give\s+me)?\s*"
                r"columns?\s+(?:and|&)\s+(?:rows?|records?)"
                r"(?:\s+(?:are|does|in|of|this|the|my|dataset|table|data|have|contain|there))*\s*\??\s*$",
                q_lower,
            )
        )
        if asks_rows_and_cols:
            return cls._finish(
                db, conversation_id,
                f"'{active_dataset.display_name}' has {ds_table.row_count:,} rows and {len(col_list)} columns.",
                diag, columns=["metric", "value"],
                rows=[["Rows", ds_table.row_count], ["Columns", len(col_list)]],
                row_count=2, execution_status="metadata_lookup",
                metadata={"dataset_id": str(active_dataset.id), "table_name": table_name},
            )

        # Fast-Path: Column count / column names / schema listing
        asks_col_count = bool(
            re.search(r"^\s*(?:how\s+many|what\s+is\s+the|total|number\s+of|count|get|show)?\s*(?:the|all)?\s*(?:column\s+count|columns?\s+count|count\s+of\s+columns?|number\s+of\s+columns?|columns?|fields?)\s*\??\s*$", q_lower)
        ) and any(w in q_lower for w in ["count", "how many", "number of", "total"])
        asks_col_list = bool(
            re.search(r"^\s*(?:show|list|get|what\s+are|display|give\s+me)?\s*(?:the|all)?\s*(?:column\s+names?|columns?|fields?|schema|headers?)\s*\??\s*$", q_lower)
        )
        if asks_col_count:
            col_cnt = len(columns_meta)
            ans = f"'{active_dataset.display_name}' has {col_cnt} columns."
            rows = [["Columns", col_cnt]]
            out_cols = ["metric", "value"]
        elif asks_col_list:
            rows = [
                [col.column_name, col.database_type, (col.profile_json or {}).get("null_count", 0)]
                for col in columns_meta
            ]
            col_names = [col.column_name for col in columns_meta]
            ans = f"'{active_dataset.display_name}' has {len(col_names)} columns: {', '.join(col_names)}."
            out_cols = ["column_name", "type", "missing_count"]
        if asks_col_list or asks_col_count:
            return cls._finish(
                db, conversation_id, ans, diag,
                columns=out_cols, rows=rows, row_count=len(rows),
                execution_status="metadata_lookup",
                metadata={"dataset_id": str(active_dataset.id), "table_name": table_name, "columns": out_cols, "rows": rows, "row_count": len(rows), "status": "success"},
            )

        # Fast-Path: Missing-value profiles cached during ingestion in ColumnMetadata.profile_json
        if is_single_table and any(p in q_lower for p in (
            "missing-value counts", "missing value", "null count", "show missing",
            "what is missing", "whats missing", "what's missing", "any missing",
        )):
            rows = []
            has_missing = False
            for col in columns_meta:
                prof = col.profile_json or {}
                null_cnt = prof.get("null_count", 0)
                if null_cnt > 0:
                    has_missing = True
                rows.append([col.column_name, null_cnt, f"{(null_cnt / max(ds_table.row_count, 1) * 100):.1f}%"])
            return cls._finish(
                db, conversation_id,
                f"Here are the missing-value counts for all columns in '{active_dataset.display_name}':",
                diag, columns=["column_name", "missing_count", "missing_percentage"],
                rows=rows, row_count=len(rows),
                visualization={"type": "bar", "x": "column_name", "y": "missing_count"} if has_missing else None,
                execution_status="metadata_lookup",
                metadata={"dataset_id": str(active_dataset.id), "table_name": table_name},
            )

        # 5. Fast-Path: Data dictionary lookup via RAG business definitions (e.g., "what does attrition mean?")
        dict_match = re.search(
            r"\bwhat\s+does\s+(?:the\s+)?(.+?)(?:\s+(?:column|field|metric))?(?:\s+in\s+(?:this|the)\s+(?:dataset|table|data))?\s+mean\b",
            q_lower,
        )
        if dict_match:
            target = dict_match.group(1).strip().strip("`'\"? ")
            col_def = RAGService.get_column_definition(db, target, [active_dataset.id])
            ans = (
                _sanitize_table_names(f"Data definition for `{target}`: {col_def}", all_ds_tables, active_dataset.display_name)
                if col_def else
                f"No documentation or definition was found for `{target}` in the uploaded dataset dictionary."
            )
            return cls._finish(
                db, conversation_id, ans, diag,
                execution_status="rag_definition_lookup",
                metadata={"dataset_id": str(active_dataset.id), "table_name": table_name},
            )

        # 6. RAG Context Retrieval: Lexically indexes schemas and business definitions via BM25,
        #    strictly filtered to the authorized active dataset to ground the LLM prompt.
        retrieved_docs = RAGService.retrieve_context(db, question, [active_dataset.id], top_k=4)
        diag["retrieved_docs"] = [
            {"id": str(d.get("id")), "score": d.get("score"), "type": d.get("type")}
            for d in retrieved_docs
        ]
        rag_context = [d["content"] for d in retrieved_docs]

        # 7. Multi-Turn Context Assembly: Load the last 6 messages.
        #    Crucial: Attaches previously executed SQL to assistant messages so follow-up queries
        #    (e.g., "now only show calories", "filter to Hyderabad") preserve previous CTEs and WHERE clauses.
        recent_messages = db.query(Message).filter(
            Message.conversation_id == conversation_id,
            Message.id != user_msg.id
        ).order_by(Message.created_at.desc()).limit(6).all()
        
        conv_context = []
        for m in reversed(recent_messages):
            entry = {"role": m.role, "content": m.content or ""}
            if m.role == "assistant" and m.metadata_json and isinstance(m.metadata_json, dict) and m.metadata_json.get("sql"):
                entry["sql"] = m.metadata_json["sql"]
            conv_context.append(entry)

        # 8. SQL Generation: Calls Groq/OpenAI with schema, context, and conversation turns.
        #    Falls back to deterministic rule-based engine if offline or rate-limited.
        sql_plan = SQLGenerator.generate_sql(
            question=question,
            table_name=table_name,
            columns=col_list,
            retrieved_context=rag_context,
            conversation_context=conv_context,
            request_id=request_id,
            schema_override=multi_table_schema
        )

        plan_diag = sql_plan.get("diagnostics", {})
        diag["prompt_summary"] = plan_diag.get("prompt_summary")
        diag["llm_provider"] = plan_diag.get("llm_provider")
        diag["llm_model"] = plan_diag.get("llm_model")
        diag["llm_fresh_response"] = plan_diag.get("fresh_response", False)
        diag["generation_mode"] = plan_diag.get("mode", "unknown")
        diag["proposed_sql"] = sql_plan.get("sql")

        # 8a. Service Unavailable Guardrail: Never leak raw model/404 errors — end conversation cleanly
        if sql_plan.get("status") == "service_unavailable":
            return cls._finish(
                db, conversation_id,
                "The AI service is currently unavailable, so this conversation has been ended. Please try again later.",
                diag, status="service_unavailable", execution_status="not_queried",
                metadata={"dataset_id": str(active_dataset.id), "table_name": table_name, "status": "service_unavailable"},
            )

        # 8b. Clarification Guardrail: If query is genuinely ambiguous (e.g. unspecified fiscal quarter),
        #     ask user politely rather than guessing and returning misleading analytical numbers.
        if sql_plan.get("status") == "clarification_needed":
            explanation = sql_plan.get("explanation") or "I need a bit more detail before running that query."
            clarification = sql_plan.get("clarification_question") or explanation
            avail_names = [c["name"] for c in col_list[:15]]
            if avail_names and "column" in clarification.lower() and avail_names[0].lower() not in explanation.lower():
                suffix = ", ..." if len(col_list) > 15 else ""
                full_content = f"{explanation}\nAvailable columns: {', '.join(avail_names)}{suffix}."
            else:
                full_content = explanation
            full_content = _sanitize_table_names(full_content, all_ds_tables, active_dataset.display_name)
            clarification = _sanitize_table_names(clarification, all_ds_tables, active_dataset.display_name)
            return cls._finish(
                db, conversation_id, full_content, diag,
                status="clarification_needed", clarification_question=clarification,
                execution_status="not_queried",
                metadata={"dataset_id": str(active_dataset.id), "table_name": table_name, "clarification_question": clarification, "status": "clarification_needed"},
            )

        proposed_sql = sql_plan.get("sql")
        explanation = sql_plan.get("explanation", "Executed analytical query.")

        # 9. AST Security Sandboxing: Validates query against strict policies using sqlglot:
        #    - Restricts to a solitary SELECT statement (blocks DDL/DML, semicolon-chained attacks).
        #    - Blocks system schemas (pg_catalog, information_schema).
        #    - Restricts table access solely to tables in `allowed_tables`.
        validated_sql = None
        try:
            validated_sql = SQLPolicyValidator.validate_and_format(proposed_sql, allowed_tables)
            diag["sql_validation"] = "passed"
        except SQLPolicyError as spe:
            # Fallback resilience: If the LLM hallucinated an invalid syntax or unauthorized table,
            # attempt generation via the deterministic dynamic analytical query engine.
            if diag.get("generation_mode") == "llm":
                logger.warning(
                    f"LLM generated query was rejected ({spe.message}). Attempting dynamic analytical fallback."
                )
                try:
                    fallback_plan = SQLGenerator._dynamic_analytical_generate(question, table_name, col_list, conv_context)
                    fallback_sql = fallback_plan.get("sql")
                    if fallback_sql:
                        validated_sql = SQLPolicyValidator.validate_and_format(fallback_sql, allowed_tables)
                        proposed_sql = validated_sql
                        explanation = fallback_plan.get("explanation", explanation)
                        diag["sql_validation"] = "passed_dynamic_fallback"
                        diag["generation_mode"] = "llm_fallback_dynamic"
                except Exception:
                    validated_sql = None

            # If still rejected after fallback, record policy failure audit trail and return polite alert
            if not validated_sql:
                return cls._reject_query(
                    db=db,
                    conversation_id=conversation_id,
                    question=question,
                    proposed_sql=proposed_sql,
                    active_dataset=active_dataset,
                    table_name=table_name,
                    spe=spe,
                    diag=diag,
                )

        # 10. Bounded Execution & LLM Self-Correction Loop
        #     Uses dedicated `query_engine` configured with PostgreSQL session-level statement_timeout (5000ms).
        exec_start = time.time()
        diag["queried_postgres"] = True
        current_sql = validated_sql
        exec_last_error = None
        max_exec_retries = 1 if str(diag.get("generation_mode", "")).startswith("llm") else 0

        def _is_retryable_exec_error(err_str: str) -> bool:
            """
            Latency optimization: Skip self-correction retries for timeouts or client cancellations.
            If a query timed out, repeating it would only waste more latency.
            """
            lowered = err_str.lower()
            return not any(
                term in lowered
                for term in ("canceling statement", "statement_timeout", "interrupted", "timeout")
            )

        try:
            for attempt in range(max_exec_retries + 1):
                try:
                    with query_engine.connect() as conn:
                        res = conn.execute(text(current_sql))
                        cols = list(res.keys())
                        raw_rows = res.fetchall()
                        formatted_rows = [
                            [str(v) if v is not None else None for v in row]
                            for row in raw_rows
                        ]
                    exec_ms = int((time.time() - exec_start) * 1000)
                    diag["execution_status"] = "success"
                    diag["execution_ms"] = exec_ms
                    diag["row_count"] = len(formatted_rows)
                    diag["execution_attempts"] = attempt + 1
                    break
                except Exception as exec_err:
                    exec_last_error = str(exec_err)
                    diag["execution_error_class"] = type(exec_err).__name__
                    if (
                        attempt >= max_exec_retries
                        or not _is_retryable_exec_error(exec_last_error)
                    ):
                        raise

                    # Runtime Self-Correction: Query passed policy checks but PostgreSQL threw a runtime error
                    # (e.g., column missing from CTE projection, type mismatch, ambiguous alias).
                    # Re-prompts the LLM with the exact Postgres error for root-cause grounded repair.
                    if attempt == 0:
                        logger.warning(
                            "[%s] SQL execution failed (%s). Attempting LLM execution self-correction.",
                            request_id, type(exec_err).__name__
                        )
                    repair_plan = SQLGenerator.regenerate_with_execution_error(
                        question=question,
                        table_name=table_name,
                        columns=col_list,
                        failed_sql=current_sql,
                        db_error=exec_last_error,
                        conversation_context=conv_context,
                        request_id=request_id,
                        schema_override=multi_table_schema
                    )
                    rep_sql = repair_plan.get("sql")
                    rep_status = repair_plan.get("status")
                    diag["execution_repair_status"] = rep_status
                    if not rep_status or not rep_sql:
                        # Unfixable / repair failed: surface original exception
                        raise exec_err

                    # Security Enforcement: Repaired SQL must pass AST validation again before running!
                    try:
                        current_sql = SQLPolicyValidator.validate_and_format(rep_sql, allowed_tables)
                    except SQLPolicyError as repair_spe:
                        diag["execution_repair_attempted"] = True
                        return cls._reject_query(
                            db=db,
                            conversation_id=conversation_id,
                            question=question,
                            proposed_sql=rep_sql,
                            active_dataset=active_dataset,
                            table_name=table_name,
                            spe=repair_spe,
                            diag=diag,
                        )
                    diag["execution_repair_attempted"] = True
                    diag["repaired_sql"] = current_sql
                    rep_diag = repair_plan.get("diagnostics") or {}
                    diag["repair_llm_model"] = rep_diag.get("llm_model")
            exec_ms = int((time.time() - exec_start) * 1000)
            validated_sql = current_sql
        except Exception as e:
            exec_ms = int((time.time() - exec_start) * 1000)
            err_msg = str(e)
            is_timeout = "timeout" in err_msg.lower() or "interrupted" in err_msg.lower() or "canceling statement" in err_msg.lower()
            diag["execution_status"] = "timeout" if is_timeout else "failed"
            diag["execution_ms"] = exec_ms
            diag["execution_error_detail"] = err_msg[:500]
            if diag.get("execution_repair_attempted"):
                diag["execution_attempts"] = 2
                diag["error_category"] = "EXECUTION_ERROR_AFTER_REPAIR"
            public_msg = "Query timed out before completing." if is_timeout else "Query failed due to a SQL execution error."
            return cls._finish(
                db, conversation_id, public_msg, diag,
                status="failed", sql=validated_sql, warnings=[public_msg],
                execution_status="timeout" if is_timeout else "failed",
                metadata={"dataset_id": str(active_dataset.id), "table_name": table_name},
                query_run=QueryRun(
                    conversation_id=conversation_id, question=question, generated_sql=current_sql,
                    status="timeout" if is_timeout else "failed", execution_ms=exec_ms,
                    error_category=diag.get("error_category", "EXECUTION_ERROR"),
                ),
            )

        # 11. Format natural language answer grounded in database execution results
        row_cnt = len(formatted_rows)
        visualization = None

        is_full_table_request = bool(
            re.match(r"^\s*select\s+\*\s+from\b", q_lower)
            or re.match(r"^\s*show\s+(all\s+)?(the\s+)?(complete\s+)?(rows|table|data|dataset)\b", q_lower)
        )

        safe_explanation = (explanation or "Here's what I found").strip()
        if not safe_explanation.endswith((".", "!", "?")):
            safe_explanation_sentence = safe_explanation + "."
        else:
            safe_explanation_sentence = safe_explanation

        if is_full_table_request and row_cnt:
            summary = (
                f"Showing {row_cnt:,} row{'s' if row_cnt != 1 else ''} and "
                f"{len(cols)} column{'s' if len(cols) != 1 else ''} from "
                f"'{active_dataset.display_name}' in the table below."
            )
            visualization = None

        elif row_cnt == 0:
            lead = (explanation or "I checked your data").strip().rstrip(".")
            summary = f"{lead}, but no matching rows were found."

        elif row_cnt == 1:
            col_name = cols[0].lower()
            fmt = _format_cell_value(formatted_rows[0][0], cols[0])
            if len(cols) == 1:
                if any(k in col_name for k in ["count", "total", "rows", "matching"]):
                    summary = f"{cols[0].replace('_', ' ').capitalize()} is {fmt}."
                else:
                    summary = f"{safe_explanation_sentence} The value is {fmt}."
            else:
                fields = []
                for i in range(min(len(cols), 6)):
                    raw_val = formatted_rows[0][i]
                    fmt_val = _format_cell_value(raw_val, cols[i])
                    if raw_val is not None and _is_percentage_column(cols[i]):
                        fmt_val += "%"
                    fields.append(f"{cols[i].replace('_', ' ')}: {fmt_val}")
                summary = f"{safe_explanation_sentence}\n" + "\n".join(f"- {f}" for f in fields)
                if len(cols) > 6:
                    summary += f"\n(Plus {len(cols) - 6} more fields in the table below.)"

        elif row_cnt > 1 and any(_is_percentage_column(c) for c in cols):
            rate_col = next(c for c in cols if _is_percentage_column(c))
            rate_idx = cols.index(rate_col)
            tot_idx = next(
                (i for i, c in enumerate(cols) if "total" in c.lower() and i != rate_idx),
                None,
            )
            if tot_idx is None:
                tot_idx = next(
                    (i for i, c in enumerate(cols) if any(k in c.lower() for k in ("rows", "count")) and i not in (0, rate_idx)),
                    None,
                )
            cnt_idx = next(
                (i for i, c in enumerate(cols) if any(k in c.lower() for k in ("events", "positives", "matching", "count")) and i not in (0, rate_idx, tot_idx)),
                None,
            )
            metric_idx = next(
                (i for i, c in enumerate(cols) if i not in (0, rate_idx, tot_idx, cnt_idx) and any(k in c.lower() for k in ("avg", "income", "salary", "amount", "cost"))),
                None,
            )

            lines = [safe_explanation]
            for r in formatted_rows[:5]:
                label = "N/A" if r[0] is None else str(r[0])
                rate_val = _format_cell_value(r[rate_idx], rate_col)
                base = f"- {label}: N/A" if r[rate_idx] is None else f"- {label}: {rate_val}%"
                if tot_idx is not None and cnt_idx is not None:
                    base += f" ({_format_cell_value(r[cnt_idx], cols[cnt_idx])} of {_format_cell_value(r[tot_idx], cols[tot_idx])} records)"
                if metric_idx is not None:
                    base += f" with {cols[metric_idx].replace('_', ' ')}: {_format_cell_value(r[metric_idx], cols[metric_idx])}"
                lines.append(base)
            if row_cnt > 5:
                lines.append(f"(Showing 5 of {row_cnt:,} groups.)")
            summary = "\n".join(lines)
            if row_cnt <= 20 and _first_non_null_is_numeric(formatted_rows, rate_idx):
                visualization = {"type": "bar", "x": cols[0], "y": rate_col}

        elif row_cnt <= 5 and len(cols) == 2:
            items = [f"- {'N/A' if r[0] is None else r[0]}: {_format_cell_value(r[1], cols[1])}" for r in formatted_rows]
            summary = f"{safe_explanation_sentence}\n" + "\n".join(items)
            if _first_non_null_is_numeric(formatted_rows, 1):
                visualization = {
                    "type": "bar",
                    "x": cols[0],
                    "y": cols[1]
                }

        else:
            heading_idx = next(
                (
                    i for i, c in enumerate(cols)
                    if c.lower() in _HEADING_COLUMN_NAMES
                    or any(c.lower().endswith(s) for s in ("_heading", "_label", "_section", "_title"))
                ),
                None,
            )
            lines = [safe_explanation]
            for r in formatted_rows[:5]:
                non_null_indices = [
                    i for i in range(len(cols))
                    if i != heading_idx and r[i] is not None and str(r[i]).strip() != ""
                ]
                detail_indices = (non_null_indices or [i for i in range(len(cols)) if i != heading_idx])[:5]
                details = "; ".join(
                    f"{cols[i].replace('_', ' ').strip()}: {_format_cell_value(r[i], cols[i])}"
                    for i in detail_indices
                )
                if heading_idx is not None:
                    h_label = "Unspecified" if r[heading_idx] is None else str(r[heading_idx])
                    lines.append(f"- {h_label}: {details}")
                else:
                    lines.append(f"- {details}")
            if row_cnt > 5:
                lines.append(f"(Showing 5 of {row_cnt:,} rows.)")
            shown_data_cols = len(cols) - (1 if heading_idx is not None else 0)
            if shown_data_cols > 5:
                lines.append(f"(Plus {shown_data_cols - 5} more columns in the table below.)")
            summary = "\n".join(lines)
            if len(cols) == 2 and row_cnt <= 20 and _first_non_null_is_numeric(formatted_rows, 1):
                visualization = {"type": "bar", "x": cols[0], "y": cols[1]}

        # 11b. Multi-Section Splitting:
        #      When a user asks for separate tables or comparisons (e.g. "Highest and Lowest Calories Burnt"),
        #      the SQL query generates a UNION ALL with a 'heading' column.
        #      The orchestrator detects this column, removes it from tabular columns, and splits rows
        #      into distinct named subsections so the frontend renders separate cards/tables.
        sections = None
        if cols and len(cols) > 1:
            heading_col_idx = None
            heading_candidates = _HEADING_COLUMN_NAMES
            
            # Check 1: Find a column whose name indicates a heading / section
            for idx, c in enumerate(cols):
                c_low = c.lower()
                if c_low in heading_candidates or any(c_low.endswith(s) for s in ["_heading", "_label", "_section", "_title"]):
                    heading_col_idx = idx
                    break
                    
            # Check 2: If no explicit column name matched, but question asks for separate tables or subsets,
            # find if there is a column with a small number of distinct non-numeric string labels
            if heading_col_idx is None and any(w in q_lower for w in ["separate table", "separate tables", "two table", "two tables", "highest and lowest", "least and highest", "max and min"]):
                for idx, c in enumerate(cols):
                    vals = [r[idx] for r in formatted_rows if r[idx] is not None]
                    distinct_vals = list(dict.fromkeys(vals))
                    if 2 <= len(distinct_vals) <= 10 and all(
                        isinstance(v, str) and not v.lstrip("-").replace(".", "", 1).isdigit()
                        for v in distinct_vals
                    ):
                        heading_col_idx = idx
                        break
                        
            if heading_col_idx is not None:
                unique_headings = []
                for r in formatted_rows:
                    label = "Unspecified" if r[heading_col_idx] is None else str(r[heading_col_idx])
                    if label not in unique_headings:
                        unique_headings.append(label)
                if len(unique_headings) > 1:
                    sections = []
                    sub_cols = [c for i, c in enumerate(cols) if i != heading_col_idx]
                    for uh in unique_headings:
                        sub_rows = [
                            [val for i, val in enumerate(r) if i != heading_col_idx]
                            for r in formatted_rows
                            if ("Unspecified" if r[heading_col_idx] is None else str(r[heading_col_idx])) == uh
                        ]
                        sections.append({
                            "title": uh,
                            "columns": sub_cols,
                            "rows": sub_rows,
                            "row_count": len(sub_rows)
                        })
                    visualization = None

        # 12. Audit Trail Persistence:
        #     - Message: Appends assistant response and metadata (SQL, row count, execution_ms).
        #     - QueryRun: Independent audit record of every generated query with execution time and status.
        #     - Telemetry: Emits sanitized JSON diagnostic events (credentials redacted).
        fallback_modes = {"dynamic_analytical", "dynamic_analytical_fallback", "llm_fallback_dynamic"}
        degradation_warning = (
            "The LLM was unavailable, so a rule-based fallback engine generated this answer; "
            "results may be less precise."
            if diag.get("generation_mode") in fallback_modes else None
        )
        safe_content = _sanitize_table_names(
            summary or "Here are your query results.",
            all_ds_tables,
            active_dataset.display_name,
        )
        warnings = [degradation_warning] if degradation_warning else []
        return cls._finish(
            db, conversation_id, safe_content, diag,
            status="success", sql=validated_sql, columns=cols, rows=formatted_rows,
            row_count=row_cnt, sections=sections, visualization=visualization, warnings=warnings,
            metadata={
                "sql": validated_sql,
                "dataset_id": str(active_dataset.id),
                "table_name": table_name,
                "columns": cols,
                # shortcut: persist first 100 rows to keep message history small on reload
                "rows": formatted_rows[:100],
                "row_count": row_cnt,
                "sections": sections,
                "visualization": visualization,
                "status": "success",
                "warnings": warnings,
                "execution_ms": exec_ms,
            },
            query_run=QueryRun(
                conversation_id=conversation_id, question=question,
                generated_sql=validated_sql, status="success", execution_ms=exec_ms,
            ),
        )
