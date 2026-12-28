from typing import List
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from sqlalchemy import text
from app.core.config import settings
from app.core.database import get_db, engine
from app.core.logging import logger
from app.core.security import require_api_key, check_rate_limit
from app.models.models import Conversation, Message, Dataset
from app.schemas.chat import MessageCreateRequest, MessageResponse, ConversationResponse
from app.services.orchestrator import QueryOrchestrator

router = APIRouter()

@router.post("", response_model=ConversationResponse)
def create_conversation(
    request: Request,
    db: Session = Depends(get_db),
    owner_id: str = Depends(require_api_key),
):
    """Creates a new conversation session."""
    check_rate_limit(request, "conversation", settings.RATE_LIMIT_CHAT_PER_MIN)
    conv = Conversation(owner_id=owner_id)
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return ConversationResponse(
        id=conv.id,
        title=conv.title,
        created_at=str(conv.created_at)
    )

@router.get("", response_model=List[ConversationResponse])
def list_conversations(db: Session = Depends(get_db), owner_id: str = Depends(require_api_key)):
    """Lists conversations owned by the caller."""
    convs = db.query(Conversation).filter(Conversation.owner_id == owner_id).order_by(Conversation.updated_at.desc()).all()
    return [
        ConversationResponse(
            id=c.id,
            title=c.title,
            created_at=str(c.created_at)
        )
        for c in convs
    ]

@router.get("/{conversation_id}/messages")
def get_messages(conversation_id: str, db: Session = Depends(get_db), owner_id: str = Depends(require_api_key)):
    """Retrieves message history for a conversation."""
    conv = db.query(Conversation).filter(Conversation.id == conversation_id, Conversation.owner_id == owner_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    msgs = db.query(Message).filter(Message.conversation_id == conversation_id).order_by(Message.created_at).all()
    return [
        {
            "id": m.id,
            "role": m.role,
            "content": m.content,
            "metadata": m.metadata_json,
            "created_at": str(m.created_at)
        }
        for m in msgs
    ]

@router.post("/{conversation_id}/messages", response_model=MessageResponse)
def post_message(
    request: Request,
    conversation_id: str,
    payload: MessageCreateRequest,
    db: Session = Depends(get_db),
    owner_id: str = Depends(require_api_key),
):
    """Processes an analytical query or question within a conversation."""
    check_rate_limit(request, "chat", settings.RATE_LIMIT_CHAT_PER_MIN)
    if not payload.message or not payload.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty")
        
    try:
        result = QueryOrchestrator.process_message(
            db=db,
            conversation_id=conversation_id,
            question=payload.message,
            dataset_ids=payload.dataset_ids,
            owner_id=owner_id,
        )
        return MessageResponse(**result)
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Unhandled error while processing message for conversation %s", conversation_id)
        raise HTTPException(
            status_code=500,
            detail={
                "error": "QueryProcessingError",
                "message": "An internal server error occurred.",
            }
        )

@router.delete("/{conversation_id}")
def delete_conversation(conversation_id: str, db: Session = Depends(get_db), owner_id: str = Depends(require_api_key)):
    """Deletes a conversation session, its messages/query runs, and any uploaded
    datasets that are used only by this conversation."""
    conv = db.query(Conversation).filter(Conversation.id == conversation_id, Conversation.owner_id == owner_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    traced_ds_ids = {
        m.metadata_json.get("dataset_id")
        for m in db.query(Message).filter(
            Message.conversation_id == conversation_id,
            Message.metadata_json.isnot(None)
        ).all()
        if isinstance(m.metadata_json, dict) and m.metadata_json.get("dataset_id")
    }

    db.delete(conv)
    db.commit()

    if traced_ds_ids:
        ds_id_expr = Message.metadata_json["dataset_id"].as_string()
        still_used_ds_ids = {
            row[0]
            for row in db.query(ds_id_expr)
            .filter(Message.metadata_json.isnot(None), ds_id_expr.in_(traced_ds_ids))
            .distinct()
            .all()
            if row[0]
        }
        for ds_id in traced_ds_ids - still_used_ds_ids:
            ds = db.query(Dataset).filter(Dataset.id == ds_id, Dataset.owner_id == owner_id).first()
            if not ds:
                continue
            for tbl in ds.tables:
                with engine.begin() as conn:
                    conn.execute(text(f'DROP TABLE IF EXISTS "{tbl.table_name}"'))
            db.delete(ds)
            db.commit()

    return {"message": "Conversation deleted successfully"}
