from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.services.ingestion import cleanup_expired_data

router = APIRouter()

@router.get("")
@router.head("")
def health_check(db: Session = Depends(get_db)):
    """Health check validating API and database connectivity."""
    db_ok = False
    try:
        db.execute(text("SELECT 1"))
        db_ok = True
        cleanup_expired_data(db)
    except Exception:
        pass

    payload = {
        "status": "healthy" if db_ok else "degraded",
        "database": "connected" if db_ok else "disconnected"
    }
    return JSONResponse(status_code=200 if db_ok else 503, content=payload)
