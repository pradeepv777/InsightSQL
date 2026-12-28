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
    "heading", "section", "table", "category", "type", "label",
    "title", "subset", "tag", "group", "result_table", "table_name",
    "category_name", "heading_name",
}

_PERCENTAGE_RATE_EXCLUSIONS = {"dailyrate", "hourlyrate", "monthlyrate"}


def _is_percentage_column(name: str) -> bool:
    """Daily/hourly/monthly rates are money, not percentages."""
    col = str(name).lower()
    if "pct" in col or "percent" in col:
        return True
    if col in _PERCENTAGE_RATE_EXCLUSIONS:
        return False
    return col.endswith("rate")


def _format_cell_value(val: Any, col_name: str = "") -> str:
    """Consolidated number and currency formatter for analytical summaries."""
    if val is None:
        return "N/A"
    try:
        num = float(val)
        col = col_name.lower()
        if any(k in col for k in ["income", "salary", "amount", "price", "revenue", "cost"]) or col in _PERCENTAGE_RATE_EXCLUSIONS:
            return f"${num:,.2f}"
        if num.is_integer() and any(k in col for k in ["count", "total", "rows", "occurrences"]):
            return f"{int(num):,}"
        if "." in str(val):
            return f"{num:,.2f}"
        return f"{int(num):,}"
    except (ValueError, TypeError):
        return str(val)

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
        diag["final_status"] = "rejected"
        diag["execution_status"] = "not_queried"
        log_diagnostic_event(diag)
        ans = f"Security Policy Rejected Query: {spe.message}"
        asst_msg = Message(
            conversation_id=conversation_id,
            role="assistant",
            content=ans,
            metadata_json={
                "sql": proposed_sql,
                "dataset_id": str(active_dataset.id),
                "table_name": table_name,
                "error_category": spe.code
            }
        )
        q_run = QueryRun(
            conversation_id=conversation_id,
            question=question,
            generated_sql=proposed_sql,
            status="rejected",
            error_category=spe.code
        )
        db.add(asst_msg)
        db.add(q_run)
        db.commit()
        return {
            "message_id": asst_msg.id,
            "answer": ans,
            "sql": proposed_sql,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "sections": None,
            "visualization": None,
            "status": "rejected",
            "clarification_question": None,
            "warnings": [spe.message]
        }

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
        start_time = time.time()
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
            ans = "No dataset is currently uploaded. Please upload a CSV, Excel, Parquet, or JSON file first."
            asst_msg = Message(conversation_id=conversation_id, role="assistant", content=ans)
            db.add(asst_msg)
            db.commit()
            diag["final_status"] = "no_dataset"
            log_diagnostic_event(diag)
            return {
                "message_id": asst_msg.id,
                "answer": ans,
                "sql": None,
                "columns": [],
                "rows": [],
                "row_count": 0,
                "visualization": None,
                "status": "no_dataset",
                "clarification_question": None,
                "warnings": ["Please upload a dataset using the '+' button to begin analysis."]
            }

        diag["dataset_id"] = str(active_dataset.id)
        diag["dataset_name"] = active_dataset.display_name

        # Find tables for active dataset
        all_ds_tables = db.query(DatasetTable).filter(DatasetTable.dataset_id == active_dataset.id).all()
        if not all_ds_tables:
            ans = f"Dataset '{active_dataset.display_name}' has no available tables."
            asst_msg = Message(conversation_id=conversation_id, role="assistant", content=ans)
            db.add(asst_msg)
            db.commit()
            diag["final_status"] = "error"
            log_diagnostic_event(diag)
            return {
                "message_id": asst_msg.id,
                "answer": ans,
                "sql": None,
                "columns": [],
                "rows": [],
                "row_count": 0,
                "visualization": None,
                "status": "error",
                "clarification_question": None,
                "warnings": []
            }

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
        asks_rows = any(w in q_lower for w in ["row", "record"])
        asks_columns = "column" in q_lower
        asks_count = any(w in q_lower for w in ["how many", "count", "total", "number"])
        if asks_rows and asks_columns and asks_count:
            ans = f"'{active_dataset.display_name}' has {ds_table.row_count:,} rows and {len(col_list)} columns."
            asst_msg = Message(
                conversation_id=conversation_id,
                role="assistant",
                content=ans,
                metadata_json={"dataset_id": str(active_dataset.id), "table_name": table_name}
            )
            db.add(asst_msg)
            db.commit()
            diag["final_status"] = "success"
            diag["execution_status"] = "metadata_lookup"
            log_diagnostic_event(diag)
            return {
                "message_id": asst_msg.id,
                "answer": ans,
                "sql": None,
                "columns": ["metric", "value"],
                "rows": [["Rows", ds_table.row_count], ["Columns", len(col_list)]],
                "row_count": 2,
                "visualization": None,
                "status": "success",
                "clarification_question": None,
                "warnings": []
            }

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
            asst_msg = Message(
                conversation_id=conversation_id,
                role="assistant",
                content=ans,
                metadata_json={
                    "dataset_id": str(active_dataset.id),
                    "table_name": table_name,
                    "columns": out_cols,
                    "rows": rows,
                    "row_count": len(rows),
                    "status": "success",
                }
            )
            db.add(asst_msg)
            db.commit()
            diag["final_status"] = "success"
            diag["execution_status"] = "metadata_lookup"
            log_diagnostic_event(diag)
            return {
                "message_id": asst_msg.id,
                "answer": ans,
                "sql": None,
                "columns": out_cols,
                "rows": rows,
                "row_count": len(rows),
                "visualization": None,
                "status": "success",
                "clarification_question": None,
                "warnings": []
            }

        # Fast-Path: Missing-value profiles cached during ingestion in ColumnMetadata.profile_json
        if "missing-value counts" in q_lower or "missing value" in q_lower or "null count" in q_lower or "show missing" in q_lower:
            rows = []
            for col in columns_meta:
                prof = col.profile_json or {}
                null_cnt = prof.get("null_count", 0)
                rows.append([col.column_name, null_cnt, f"{(null_cnt / max(ds_table.row_count, 1) * 100):.1f}%"])
            ans = f"Here are the missing-value counts for all columns in '{active_dataset.display_name}':"
            asst_msg = Message(
                conversation_id=conversation_id,
                role="assistant",
                content=ans,
                metadata_json={"dataset_id": str(active_dataset.id), "table_name": table_name}
            )
            db.add(asst_msg)
            db.commit()
            diag["final_status"] = "success"
            diag["execution_status"] = "metadata_lookup"
            log_diagnostic_event(diag)
            return {
                "message_id": asst_msg.id,
                "answer": ans,
                "sql": None,
                "columns": ["column_name", "missing_count", "missing_percentage"],
                "rows": rows,
                "row_count": len(rows),
                "visualization": {"type": "bar", "x": "column_name", "y": "missing_count"},
                "status": "success",
                "clarification_question": None,
                "warnings": []
            }

        # 5. Fast-Path: Data dictionary lookup via RAG business definitions (e.g., "what does attrition mean?")
        if "what does" in q_lower and "mean" in q_lower:
            target = q_lower.replace("what does", "").replace("mean", "").strip().strip("`'\"? ")
            col_def = RAGService.get_column_definition(db, target, [active_dataset.id])
            if col_def:
                ans = f"Data definition for `{target}`: {col_def}"
            else:
                ans = f"No documentation or definition was found for `{target}` in the uploaded dataset dictionary."
            asst_msg = Message(
                conversation_id=conversation_id,
                role="assistant",
                content=ans,
                metadata_json={"dataset_id": str(active_dataset.id), "table_name": table_name}
            )
            db.add(asst_msg)
            db.commit()
            diag["final_status"] = "success"
            diag["execution_status"] = "rag_definition_lookup"
            log_diagnostic_event(diag)
            return {
                "message_id": asst_msg.id,
                "answer": ans,
                "sql": None,
                "columns": [],
                "rows": [],
                "row_count": 0,
                "visualization": None,
                "status": "success",
                "clarification_question": None,
                "warnings": []
            }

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

        fallback_modes = {"dynamic_analytical", "dynamic_analytical_fallback", "llm_fallback_dynamic"}
        degradation_warning = (
            "The LLM was unavailable, so a rule-based fallback engine generated this answer; "
            "results may be less precise."
            if diag.get("generation_mode") in fallback_modes else None
        )

        # 8a. Service Unavailable Guardrail: Never leak raw model/404 errors — end conversation cleanly
        if sql_plan.get("status") == "service_unavailable":
            ans = "The AI service is currently unavailable, so this conversation has been ended. Please try again later."
            asst_msg = Message(
                conversation_id=conversation_id,
                role="assistant",
                content=ans,
                metadata_json={
                    "dataset_id": str(active_dataset.id),
                    "table_name": table_name,
                    "status": "service_unavailable",
                }
            )
            db.add(asst_msg)
            db.commit()
            diag["final_status"] = "service_unavailable"
            diag["execution_status"] = "not_queried"
            log_diagnostic_event(diag)
            return {
                "message_id": asst_msg.id,
                "answer": ans,
                "sql": None,
                "columns": [],
                "rows": [],
                "row_count": 0,
                "sections": None,
                "visualization": None,
                "status": "service_unavailable",
                "clarification_question": None,
                "warnings": []
            }

        # 8b. Clarification Guardrail: If query is genuinely ambiguous (e.g. unspecified fiscal quarter),
        #     ask user politely rather than guessing and returning misleading analytical numbers.
        if sql_plan.get("status") == "clarification_needed":
            explanation = sql_plan.get("explanation") or "I need a bit more detail before running that query."
            clarification = sql_plan.get("clarification_question") or explanation
            # The UI already renders clarification_question in a dedicated banner.
            avail_names = [c["name"] for c in col_list[:15]]
            if avail_names and "column" in clarification.lower() and avail_names[0].lower() not in explanation.lower():
                suffix = ", ..." if len(col_list) > 15 else ""
                full_content = f"{explanation}\nAvailable columns: {', '.join(avail_names)}{suffix}."
            else:
                full_content = explanation
            ans = full_content
            asst_msg = Message(
                conversation_id=conversation_id,
                role="assistant",
                content=full_content,
                metadata_json={
                    "dataset_id": str(active_dataset.id),
                    "table_name": table_name,
                    "clarification_question": clarification,
                    "status": "clarification_needed"
                }
            )
            db.add(asst_msg)
            db.commit()
            diag["final_status"] = "clarification_needed"
            diag["execution_status"] = "not_queried"
            log_diagnostic_event(diag)
            return {
                "message_id": asst_msg.id,
                "answer": ans,
                "sql": None,
                "columns": [],
                "rows": [],
                "row_count": 0,
                "sections": None,
                "visualization": None,
                "status": "clarification_needed",
                "clarification_question": clarification,
                "warnings": []
            }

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
            If a query ran for 5000ms and timed out, repeating it would only waste more latency.
            """
            lowered = err_str.lower()
            return not ("canceling statement" in lowered or "statement_timeout" in lowered)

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
            diag["final_status"] = "failed"
            log_diagnostic_event(diag)
            public_msg = "Query timed out before completing." if is_timeout else "Query failed due to a SQL execution error."
            asst_msg = Message(
                conversation_id=conversation_id,
                role="assistant",
                content=public_msg,
                metadata_json={"dataset_id": str(active_dataset.id), "table_name": table_name}
            )
            q_run = QueryRun(
                conversation_id=conversation_id,
                question=question,
                generated_sql=current_sql,
                status="timeout" if is_timeout else "failed",
                execution_ms=exec_ms,
                error_category=diag.get("error_category", "EXECUTION_ERROR")
            )
            db.add(asst_msg)
            db.add(q_run)
            db.commit()
            return {
                "message_id": asst_msg.id,
                "answer": public_msg,
                "sql": validated_sql,
                "columns": [],
                "rows": [],
                "row_count": 0,
                "visualization": None,
                "status": "failed",
                "clarification_question": None,
                "warnings": [public_msg]
            }

        # 11. Format natural language answer grounded in database execution results
        row_cnt = len(formatted_rows)
        visualization = None

        is_full_table_request = bool(
            re.match(r"^\s*select\s+\*\s+from\b", q_lower)
            or re.match(r"^\s*show\s+(all\s+)?(the\s+)?(complete\s+)?(rows|table|data|dataset)\b", q_lower)
        )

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
                noun = "record" if fmt.strip() == "1" else "records"
                if "attrit" in col_name:
                    summary = f"{fmt} {noun} matched attrition = 'Yes'."
                elif "employee" in col_name:
                    summary = f"There are {fmt} {noun} in this dataset."
                elif any(k in col_name for k in ["count", "total", "rows", "matching"]):
                    summary = f"{cols[0].replace('_', ' ').capitalize()} is {fmt}."
                else:
                    lead = (explanation or "Here's the result").strip()
                    if not lead.endswith((".", "!", "?")):
                        lead += "."
                    summary = f"{lead} The value is {fmt}."
            else:
                lead = (explanation or "Here's what I found").strip()
                if not lead.endswith((".", "!", "?")):
                    lead += "."
                fields = [
                    f"{cols[i].replace('_', ' ')}: {_format_cell_value(formatted_rows[0][i], cols[i])}"
                    for i in range(min(len(cols), 6))
                ]
                summary = f"{lead}\n" + "\n".join(f"- {f}" for f in fields)
                if len(cols) > 6:
                    summary += f"\n(Plus {len(cols) - 6} more fields in the table below.)"

        elif row_cnt > 1 and any(_is_percentage_column(c) for c in cols):
            rate_col = next(c for c in cols if _is_percentage_column(c))
            rate_idx = cols.index(rate_col)
            tot_idx = next((i for i, c in enumerate(cols) if any(k in c.lower() for k in ["total", "count", "rows"]) and i != rate_idx), None)
            cnt_idx = next((i for i, c in enumerate(cols) if any(k in c.lower() for k in ["count", "events", "positives", "matching"]) and i not in (0, rate_idx, tot_idx)), None)
            metric_idx = next((i for i, c in enumerate(cols) if i not in (0, rate_idx, tot_idx, cnt_idx) and any(k in c.lower() for k in ["avg", "income", "salary", "amount", "cost"])), None)

            lines = [f"{explanation}"]
            for r in formatted_rows[:5]:
                base = f"- {r[0]}: {_format_cell_value(r[rate_idx], rate_col)}%"
                if tot_idx is not None and cnt_idx is not None:
                    base += f" ({r[cnt_idx]} of {r[tot_idx]} records)"
                if metric_idx is not None:
                    base += f" with {cols[metric_idx].replace('_', ' ')}: {_format_cell_value(r[metric_idx], cols[metric_idx])}"
                lines.append(base)
            if row_cnt > 5:
                lines.append(f"(Showing 5 of {row_cnt:,} groups.)")
            summary = "\n".join(lines)
            if row_cnt <= 20:
                visualization = {"type": "bar", "x": cols[0], "y": rate_col}

        elif row_cnt <= 5 and len(cols) == 2:
            lead = (explanation or "Here's what I found").strip()
            if not lead.endswith((".", "!", "?")):
                lead += "."
            items = [f"- {r[0]}: {_format_cell_value(r[1], cols[1])}" for r in formatted_rows]
            summary = f"{lead}\n" + "\n".join(items)
            try:
                float(formatted_rows[0][1])
                visualization = {
                    "type": "bar",
                    "x": cols[0],
                    "y": cols[1]
                }
            except (ValueError, TypeError):
                pass

        else:
            heading_idx = next(
                (
                    i for i, c in enumerate(cols)
                    if c.lower() in _HEADING_COLUMN_NAMES
                    or any(c.lower().endswith(s) for s in ("_heading", "_label", "_section", "_title"))
                ),
                None,
            )
            lines = [f"{explanation}"]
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
                    lines.append(f"- {r[heading_idx]}: {details}")
                else:
                    lines.append(f"- {details}")
            if row_cnt > 5:
                lines.append(f"(Showing 5 of {row_cnt:,} rows.)")
            summary = "\n".join(lines)
            if len(cols) == 2 and len(formatted_rows[0]) > 1:
                try:
                    float(formatted_rows[0][1])
                    visualization = {"type": "bar", "x": cols[0], "y": cols[1]}
                except (ValueError, TypeError):
                    pass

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
                    if 2 <= len(distinct_vals) <= 10 and all(isinstance(v, str) and not v.replace(".", "", 1).isdigit() for v in distinct_vals):
                        heading_col_idx = idx
                        break
                        
            if heading_col_idx is not None:
                headings = [r[heading_col_idx] for r in formatted_rows if r[heading_col_idx] is not None]
                unique_headings = []
                for h in headings:
                    if h not in unique_headings:
                        unique_headings.append(h)
                if len(unique_headings) > 1:
                    sections = []
                    sub_cols = [c for i, c in enumerate(cols) if i != heading_col_idx]
                    for uh in unique_headings:
                        sub_rows = [
                            [val for i, val in enumerate(r) if i != heading_col_idx]
                            for r in formatted_rows if r[heading_col_idx] == uh
                        ]
                        sections.append({
                            "title": str(uh),
                            "columns": sub_cols,
                            "rows": sub_rows,
                            "row_count": len(sub_rows)
                        })

        # 12. Audit Trail Persistence:
        #     - Message: Appends assistant response and metadata (SQL, row count, execution_ms).
        #     - QueryRun: Independent audit record of every generated query with execution time and status.
        #     - Telemetry: Emits sanitized JSON diagnostic events (credentials redacted).
        safe_content = (summary or "Here are your query results.").replace(table_name, active_dataset.display_name)
        warnings = [degradation_warning] if degradation_warning else []
        asst_msg = Message(
            conversation_id=conversation_id,
            role="assistant",
            content=safe_content,
            metadata_json={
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
                "execution_ms": exec_ms
            }
        )
        q_run = QueryRun(
            conversation_id=conversation_id,
            question=question,
            generated_sql=validated_sql,
            status="success",
            execution_ms=exec_ms
        )
        db.add(asst_msg)
        db.add(q_run)
        db.commit()

        diag["final_status"] = "success"
        log_diagnostic_event(diag)

        return {
            "message_id": asst_msg.id,
            "answer": safe_content,
            "sql": validated_sql,
            "columns": cols,
            "rows": formatted_rows,
            "row_count": row_cnt,
            "sections": sections,
            "visualization": visualization,
            "status": "success",
            "clarification_question": None,
            "warnings": warnings
        }
