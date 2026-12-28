import os
import uuid
import re
import json
import zipfile
from io import BytesIO
from typing import Dict, Optional
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.core.config import settings
from app.core.database import engine
from app.core.logging import logger
from app.models.models import Dataset, DatasetTable, ColumnMetadata, RetrievalDocument, Conversation, Message
from datetime import datetime, timedelta, timezone

# File extensions permitted for automated tabular ingestion
SUPPORTED_EXTENSIONS = {".csv", ".xlsx", ".xls", ".parquet", ".json"}

def sanitize_identifier(name: str) -> str:
    """
    Sanitizes arbitrary user column headers into safe PostgreSQL column identifiers.
    - Strips non-alphanumeric characters, converts to lowercase.
    - Prepends 'col_' if header starts with a digit or becomes empty.
    - Truncates to 63 chars (PostgreSQL's default NAMEDATALEN limit).
    - Prevents DDL injection via malicious column names in uploaded files.
    """
    clean = re.sub(r'[^a-zA-Z0-9_]', '_', name.strip().lower())
    clean = re.sub(r'_+', '_', clean).strip('_')
    if not clean or clean[0].isdigit():
        clean = f"col_{clean}"
    return clean[:63]

def cleanup_expired_data(db: Session) -> int:
    """Deletes conversations and drops datasets older than DATA_TTL_HOURS."""
    if settings.DATA_TTL_HOURS <= 0:
        return 0
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=settings.DATA_TTL_HOURS)
    removed = 0

    expired_convs = db.query(Conversation).filter(Conversation.updated_at < cutoff).all()
    for conv in expired_convs:
        db.delete(conv)
        removed += 1
    if expired_convs:
        db.flush()

    expired_datasets = db.query(Dataset).filter(Dataset.created_at < cutoff).all()
    if expired_datasets:
        expired_ids = [ds.id for ds in expired_datasets]
        ds_id_expr = Message.metadata_json["dataset_id"].as_string()
        active_ds_ids = {
            row[0]
            for row in db.query(ds_id_expr)
            .filter(Message.metadata_json.isnot(None), ds_id_expr.in_(expired_ids))
            .distinct()
            .all()
            if row[0]
        }
    else:
        active_ds_ids = set()

    for ds in expired_datasets:
        # Only auto-expire uploaded datasets (ds_tbl_*), never seeded relational tables or active chats
        if ds.id in active_ds_ids or not all(tbl.table_name.startswith("ds_tbl_") for tbl in ds.tables):
            continue
        for tbl in ds.tables:
            db.execute(text(f'DROP TABLE IF EXISTS "{tbl.table_name}"'))
        db.delete(ds)
        removed += 1

    if removed:
        db.commit()
    return removed


def generate_safe_table_name() -> str:
    """
    Generates a collision-resistant internal table name (e.g. ds_tbl_4f9a1c8b2e3d).
    Decouples user-supplied display names from physical database tables to prevent SQL injection.
    """
    uid = uuid.uuid4().hex[:12]
    return f"ds_tbl_{uid}"

def map_dtype_to_db(series: pd.Series, dialect: Optional[str] = None) -> str:
    """
    Conservatively maps pandas Series data types to native storage types:
    - PostgreSQL: BIGINT / INTEGER / DOUBLE PRECISION / TIMESTAMP / TEXT
    - SQLite: INTEGER / REAL / TIMESTAMP / TEXT
    Datetime or string-encoded timestamps become TIMESTAMP; mixed values fall back to TEXT.
    """
    dialect = dialect or settings.SQL_DIALECT
    dtype_str = str(series.dtype).lower()

    if dialect == "sqlite":
        if "int" in dtype_str:
            return "INTEGER"
        if "float" in dtype_str or "double" in dtype_str:
            return "REAL"
        if "bool" in dtype_str:
            return "BOOLEAN"
        if "datetime" in dtype_str:
            return "TIMESTAMP"
        non_nulls = series.dropna().head(50)
        if len(non_nulls) > 0 and pd.to_datetime(non_nulls, errors='coerce', format='mixed').notnull().all():
            return "TIMESTAMP"
        return "TEXT"

    if "int64" in dtype_str:
        return "BIGINT"
    elif "int32" in dtype_str or "int16" in dtype_str or "int8" in dtype_str:
        return "INTEGER"
    elif "float" in dtype_str:
        return "DOUBLE PRECISION"
    elif "bool" in dtype_str:
        return "BOOLEAN"
    elif "datetime" in dtype_str:
        return "TIMESTAMP"
    else:
        # Check if sample strings look like dates or numbers
        non_nulls = series.dropna().head(50)
        if len(non_nulls) > 0 and pd.to_datetime(non_nulls, errors='coerce', format='mixed').notnull().all():
            return "TIMESTAMP"
        return "TEXT"

class IngestionService:
    """
    Automated Data Ingestion & Schema Profiling Service.
    Transforms arbitrary uploaded files (CSV, Excel, Parquet, JSON) into queryable PostgreSQL tables
    and automatically indexes their column statistics for RAG schema grounding.
    """

    @classmethod
    def parse_file(cls, filename: str, content: bytes) -> pd.DataFrame:
        """
        Safely parses uploaded file bytes into a normalized pandas DataFrame:
        - Validates extension against allowlist.
        - Enforces maximum file upload size (MAX_UPLOAD_MB).
        - Handles encoding errors (e.g. latin1 fallback for CSVs).
        - Caps rows at MAX_IMPORT_ROWS to prevent out-of-memory denial of service.
        - De-duplicates and sanitizes column headers into valid SQL identifiers.
        """
        ext = os.path.splitext(filename)[1].lower()
        if ext not in SUPPORTED_EXTENSIONS:
            raise ValueError(f"Unsupported file format '{ext}'. Supported: {', '.join(SUPPORTED_EXTENSIONS)}")
            
        if len(content) > settings.MAX_UPLOAD_MB * 1024 * 1024:
            raise ValueError(f"File size exceeds limit of {settings.MAX_UPLOAD_MB}MB")

        bio = BytesIO(content)
        
        try:
            if ext == ".csv":
                # Resilient CSV parsing: fallback from utf-8 to latin1 if standard decoding fails
                try:
                    df = pd.read_csv(bio, nrows=settings.MAX_IMPORT_ROWS)
                except UnicodeDecodeError:
                    bio.seek(0)
                    df = pd.read_csv(bio, encoding="latin1", nrows=settings.MAX_IMPORT_ROWS)
            elif ext in [".xlsx", ".xls"]:
                if ext == ".xlsx":
                    max_uncompressed = min(max(settings.MAX_UPLOAD_MB * 5, 50), 100) * 1024 * 1024
                    with zipfile.ZipFile(bio) as zf:
                        if sum(info.file_size for info in zf.infolist()) > max_uncompressed:
                            raise ValueError("Decompressed Excel file exceeds safety limit")
                    bio.seek(0)
                df = pd.read_excel(bio, nrows=settings.MAX_IMPORT_ROWS)
            elif ext == ".parquet":
                pf = pq.ParquetFile(bio)
                batches = []
                collected = 0
                for batch in pf.iter_batches(batch_size=5000):
                    batches.append(batch)
                    collected += batch.num_rows
                    if collected >= settings.MAX_IMPORT_ROWS:
                        break
                df = pa.Table.from_batches(batches).slice(0, settings.MAX_IMPORT_ROWS).to_pandas() if batches else pd.DataFrame()
            elif ext == ".json":
                bio.seek(0)
                data = json.load(bio)
                if isinstance(data, list):
                    data = data[:settings.MAX_IMPORT_ROWS]
                    df = pd.json_normalize(data)
                else:
                    df = pd.json_normalize([data])
            else:
                raise ValueError(f"Unsupported format: {ext}")
        except Exception as e:
            raise ValueError(f"Failed to parse {filename}: {str(e)}")

        if df.empty:
            raise ValueError("The uploaded dataset contains no rows")

        # Column normalization: sanitize headers and disambiguate duplicates (e.g., 'price', 'price_1')
        raw_cols = [str(c) if c is not None else "col" for c in df.columns]
        normalized_cols = []
        counts: Dict[str, int] = {}
        for c in raw_cols:
            clean = sanitize_identifier(c)
            if clean in counts:
                counts[clean] += 1
                clean = f"{clean}_{counts[clean]}"
            else:
                counts[clean] = 0
            normalized_cols.append(clean)
            
        df.columns = normalized_cols
        return df

    @classmethod
    def ingest_dataset(
        cls,
        db: Session,
        filename: str,
        content: bytes,
        owner_id: str = "default_user",
        display_name: str = None
    ) -> Dataset:
        """
        End-to-End Dataset Ingestion Lifecycle:
          1. Parses & sanitizes DataFrame.
          2. Creates tracking Dataset record (status='processing').
          3. Infers native PostgreSQL types for each column.
          4. Executes DDL (`CREATE TABLE "ds_tbl_{uid}" (...)`) in PostgreSQL.
          5. Loads rows in batches of 5,000 using clean type coercion.
          6. Persists DatasetTable & ColumnMetadata records.
          7. Computes column null rates, unique cardinality, and sample values.
          8. Indexes table schema & column descriptions as RAG RetrievalDocuments.
        """
        ext = os.path.splitext(filename)[1].lower()
        disp_name = display_name or os.path.splitext(filename)[0]
        
        # 1. Parse file safely
        df = cls.parse_file(filename, content)
        row_count = len(df)
        
        # 2. Record initial dataset entry
        dataset = Dataset(
            owner_id=owner_id,
            display_name=disp_name,
            source_filename=filename,
            source_format=ext.lstrip('.'),
            status="processing",
            row_count=row_count
        )
        db.add(dataset)
        db.commit()
        db.refresh(dataset)
        
        table_name = generate_safe_table_name()
        
        try:
            # 3. Infer native database types for each column
            col_types = {}
            for col in df.columns:
                col_types[col] = map_dtype_to_db(df[col])
                
            # 4. Create internal PostgreSQL table with quoted identifiers
            col_defs = [f'"{col}" {col_types[col]}' for col in df.columns]
            create_sql = f'CREATE TABLE "{table_name}" ({", ".join(col_defs)});'
            
            with engine.begin() as conn:
                conn.execute(text(create_sql))
                
            # 5. Load records to database table in 5,000-row chunks (coerce in place to avoid doubling RAM)
            for col, col_type in col_types.items():
                if col_type == "TIMESTAMP":
                    df[col] = pd.to_datetime(df[col], errors='coerce')
                elif col_type in ("INTEGER", "BIGINT", "REAL", "DOUBLE PRECISION"):
                    df[col] = pd.to_numeric(df[col], errors='coerce')

            df.to_sql(
                table_name,
                con=engine,
                if_exists="append",
                index=False,
                chunksize=5000
            )

            # 6. Save DatasetTable metadata linking internal table name to dataset
            ds_table = DatasetTable(
                dataset_id=dataset.id,
                schema_name="public",
                table_name=table_name,
                display_name=disp_name,
                row_count=row_count
            )
            db.add(ds_table)
            db.commit()
            db.refresh(ds_table)

            # 7. Compute column metrics, profile, and RAG column descriptions in one pass
            for col in df.columns:
                null_count = int(df[col].isnull().sum())
                unique_vals = df[col].dropna().unique()
                unique_count = int(len(unique_vals))
                sample_vals = [str(v) for v in unique_vals[:5]]
                
                profile = {
                    "null_count": null_count,
                    "unique_count": unique_count,
                    "sample_values": sample_vals
                }
                
                col_meta = ColumnMetadata(
                    dataset_table_id=ds_table.id,
                    column_name=col,
                    database_type=col_types[col],
                    description=f"Column '{col}' storing {col_types[col].lower()} values.",
                    nullable=null_count > 0,
                    profile_json=profile
                )
                db.add(col_meta)

                doc_col = RetrievalDocument(
                    dataset_id=dataset.id,
                    document_type="column_description",
                    content=(
                        f"Column '{col}' in table '{table_name}' ({disp_name}). "
                        f"Type: {col_types[col]} ({unique_count} unique). "
                        f"Sample values: {sample_vals[:3]}"
                    ),
                    metadata_json={
                        "table_name": table_name,
                        "column_name": col,
                        "type": col_types[col],
                        "unique_count": unique_count,
                    }
                )
                db.add(doc_col)

            # 8. Store overall table schema summary document
            schema_summary = f"Table '{table_name}' (named '{disp_name}') has {row_count} rows and columns: " + \
                ", ".join([f"{c} ({col_types[c]})" for c in df.columns])
                
            doc_table = RetrievalDocument(
                dataset_id=dataset.id,
                document_type="table_schema",
                content=schema_summary,
                metadata_json={
                    "table_name": table_name,
                    "columns": list(df.columns),
                    "row_count": row_count
                }
            )
            db.add(doc_table)

            dataset.status = "ready"
            db.commit()
            db.refresh(dataset)
            return dataset

        except Exception as e:
            db.rollback()
            logger.exception("Dataset ingestion failed for %s (table=%s)", filename, table_name)
            dataset.status = "failed"
            dataset.error_summary = "Failed to ingest dataset into the database."
            db.commit()
            # Clean up created table if it failed
            try:
                with engine.begin() as conn:
                    conn.execute(text(f'DROP TABLE IF EXISTS "{table_name}"'))
            except Exception:
                pass
            raise e
