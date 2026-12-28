from typing import List
from fastapi import APIRouter, Depends, UploadFile, File, HTTPException, Query, Request
from sqlalchemy.orm import Session
from sqlalchemy import text
from app.core.config import settings
from app.core.database import get_db, engine, query_engine
from app.core.logging import logger
from app.core.security import require_api_key, check_rate_limit
from app.models.models import Dataset, DatasetTable, ColumnMetadata
from app.services.ingestion import IngestionService, cleanup_expired_data
from app.schemas.chat import DatasetResponse

router = APIRouter()
_UPLOAD_CHUNK_BYTES = 1024 * 1024

def _to_dataset_response(d: Dataset) -> DatasetResponse:
    return DatasetResponse(
        id=d.id,
        display_name=d.display_name,
        name=d.display_name,
        source_filename=d.source_filename,
        source_format=d.source_format,
        status=d.status,
        row_count=d.row_count,
        created_at=str(d.created_at) if d.created_at else None,
        error_summary=d.error_summary
    )

@router.post("", response_model=DatasetResponse)
@router.post("/upload", response_model=DatasetResponse)
async def upload_dataset(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    owner_id: str = Depends(require_api_key),
):
    """Uploads and ingests a structured data file (CSV, XLSX, Parquet, JSON)."""
    check_rate_limit(request, "upload", settings.RATE_LIMIT_UPLOAD_PER_MIN)
    max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024
    chunks: List[bytes] = []
    total = 0
    while chunk := await file.read(_UPLOAD_CHUNK_BYTES):
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"File size exceeds limit of {settings.MAX_UPLOAD_MB}MB"
            )
        chunks.append(chunk)
    content = b"".join(chunks)

    try:
        cleanup_expired_data(db)
    except Exception:
        db.rollback()
        logger.exception("Failed to clean up expired data during upload")

    try:
        dataset = IngestionService.ingest_dataset(
            db=db,
            filename=file.filename or "upload",
            content=content,
            owner_id=owner_id,
        )
        return _to_dataset_response(dataset)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        raise HTTPException(status_code=500, detail="Failed to ingest dataset.")

@router.get("", response_model=List[DatasetResponse])
def list_datasets(db: Session = Depends(get_db), owner_id: str = Depends(require_api_key)):
    """Lists all uploaded datasets owned by the caller."""
    datasets = db.query(Dataset).filter(Dataset.owner_id == owner_id).order_by(Dataset.created_at.desc()).all()
    return [_to_dataset_response(d) for d in datasets]

@router.get("/{dataset_id}", response_model=DatasetResponse)
def get_dataset(dataset_id: str, db: Session = Depends(get_db), owner_id: str = Depends(require_api_key)):
    """Retrieves dataset metadata."""
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id, Dataset.owner_id == owner_id).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")
    return _to_dataset_response(dataset)

@router.get("/{dataset_id}/preview")
def preview_dataset(
    dataset_id: str,
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_db),
    owner_id: str = Depends(require_api_key),
):
    """Returns sample rows and columns from the dataset's table."""
    ds_table = (
        db.query(DatasetTable)
        .join(Dataset, Dataset.id == DatasetTable.dataset_id)
        .filter(DatasetTable.dataset_id == dataset_id, Dataset.owner_id == owner_id)
        .first()
    )
    if not ds_table:
        raise HTTPException(status_code=404, detail="Dataset table not found")
        
    with query_engine.connect() as conn:
        res = conn.execute(text(f'SELECT * FROM "{ds_table.table_name}" LIMIT :lim'), {"lim": limit})
        cols = list(res.keys())
        rows = [list(r) for r in res.fetchall()]
        
    return {
        "columns": cols,
        "rows": rows,
        "total_rows": ds_table.row_count
    }

@router.get("/{dataset_id}/profile")
def profile_dataset(dataset_id: str, db: Session = Depends(get_db), owner_id: str = Depends(require_api_key)):
    """Returns column-level profile metrics and missing-value counts."""
    ds_table = (
        db.query(DatasetTable)
        .join(Dataset, Dataset.id == DatasetTable.dataset_id)
        .filter(DatasetTable.dataset_id == dataset_id, Dataset.owner_id == owner_id)
        .first()
    )
    if not ds_table:
        raise HTTPException(status_code=404, detail="Dataset table not found")
        
    cols = db.query(ColumnMetadata).filter(ColumnMetadata.dataset_table_id == ds_table.id).all()
    return {
        "table_name": ds_table.table_name,
        "row_count": ds_table.row_count,
        "columns": [
            {
                "name": c.column_name,
                "type": c.database_type,
                "nullable": c.nullable,
                "profile": c.profile_json
            }
            for c in cols
        ]
    }

@router.delete("/{dataset_id}")
def delete_dataset(dataset_id: str, db: Session = Depends(get_db), owner_id: str = Depends(require_api_key)):
    """Deletes dataset and its database table."""
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id, Dataset.owner_id == owner_id).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")
        
    for tbl in dataset.tables:
        with engine.begin() as conn:
            conn.execute(text(f'DROP TABLE IF EXISTS "{tbl.table_name}"'))
            
    db.delete(dataset)
    db.commit()
    return {"message": "Dataset deleted successfully"}
