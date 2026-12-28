import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.core.config import settings

client = TestClient(app)

def test_api_health():
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] in ["healthy", "degraded"]

    head_response = client.head("/api/v1/health")
    assert head_response.status_code == 200

    root_head = client.head("/")
    assert root_head.status_code == 200

def test_create_conversation_and_chat():
    # 1. Create conversation
    conv_res = client.post("/api/v1/conversations")
    assert conv_res.status_code == 200
    conv_id = conv_res.json()["id"]
    
    # 2. List conversations
    conv_list = client.get("/api/v1/conversations")
    assert conv_list.status_code == 200
    assert any(c["id"] == conv_id for c in conv_list.json())

    # 3. Upload CSV
    csv_content = b"item,amount\nA,10\nB,20\n"
    up_res = client.post(
        "/api/v1/datasets",
        files={"file": ("test_sales.csv", csv_content, "text/csv")}
    )
    assert up_res.status_code == 200
    ds_id = up_res.json()["id"]
    
    # 4. List datasets
    ds_list = client.get("/api/v1/datasets")
    assert ds_list.status_code == 200
    assert any(d["id"] == ds_id for d in ds_list.json())

    # 5. Get dataset metadata
    ds_meta = client.get(f"/api/v1/datasets/{ds_id}")
    assert ds_meta.status_code == 200
    assert ds_meta.json()["id"] == ds_id

    # 6. Preview dataset
    prev_res = client.get(f"/api/v1/datasets/{ds_id}/preview")
    assert prev_res.status_code == 200
    assert "columns" in prev_res.json()
    assert len(prev_res.json()["rows"]) == 2

    # 7. Profile dataset
    prof_res = client.get(f"/api/v1/datasets/{ds_id}/profile")
    assert prof_res.status_code == 200
    assert len(prof_res.json()["columns"]) == 2

    # 8. Post analytical message
    msg_res = client.post(
        f"/api/v1/conversations/{conv_id}/messages",
        json={"message": "How many rows and columns does this dataset have?", "dataset_ids": [ds_id]}
    )
    assert msg_res.status_code == 200
    msg_data = msg_res.json()
    assert msg_data["status"] == "success"
    assert "2 rows" in msg_data["answer"]
    
    # 9. Check conversation history
    hist_res = client.get(f"/api/v1/conversations/{conv_id}/messages")
    assert hist_res.status_code == 200
    assert len(hist_res.json()) >= 2

    # 10. Delete conversation
    del_res = client.delete(f"/api/v1/conversations/{conv_id}")
    assert del_res.status_code == 200

    # 11. The dataset linked to the deleted conversation is removed automatically
    assert client.get(f"/api/v1/datasets/{ds_id}").status_code == 404

def test_conversation_delete_cascades_dataset():
    # 1. Upload CSV
    csv_content = b"item,amount\nA,10\nB,20\n"
    up_res = client.post(
        "/api/v1/datasets",
        files={"file": ("test_cascade_sales.csv", csv_content, "text/csv")}
    )
    assert up_res.status_code == 200
    ds_id = up_res.json()["id"]

    # 2. Create conversation and chat with the dataset
    conv_id = client.post("/api/v1/conversations").json()["id"]
    msg_res = client.post(
        f"/api/v1/conversations/{conv_id}/messages",
        json={"message": "How many rows and columns does this dataset have?", "dataset_ids": [ds_id]}
    )
    assert msg_res.status_code == 200
    assert msg_res.json()["status"] == "success"

    # 3. Delete the conversation
    del_res = client.delete(f"/api/v1/conversations/{conv_id}")
    assert del_res.status_code == 200

    # 4. The dataset (and its Postgres table) must be gone with it
    assert client.get(f"/api/v1/datasets/{ds_id}").status_code == 404

def test_fallback_answer_surfaces_degradation_warning(monkeypatch):
    monkeypatch.setattr(settings, "LLM_API_KEY", None)

    csv_content = b"item,amount\nA,10\nB,20\n"
    ds_id = client.post(
        "/api/v1/datasets",
        files={"file": ("test_degraded.csv", csv_content, "text/csv")}
    ).json()["id"]

    conv_id = client.post("/api/v1/conversations").json()["id"]
    msg_res = client.post(
        f"/api/v1/conversations/{conv_id}/messages",
        json={"message": "What is the average amount of all records?", "dataset_ids": [ds_id]}
    )
    assert msg_res.status_code == 200
    data = msg_res.json()
    assert data["status"] == "success"
    assert any("fallback" in w.lower() for w in data["warnings"])

    client.delete(f"/api/v1/conversations/{conv_id}")
    client.delete(f"/api/v1/datasets/{ds_id}")

def test_api_error_cases():
    # Invalid dataset
    bad_ds = client.get("/api/v1/datasets/non-existent-id")
    assert bad_ds.status_code == 404

    # Invalid conversation
    bad_conv = client.delete("/api/v1/conversations/non-existent-id")
    assert bad_conv.status_code == 404

    # Empty message
    conv_res = client.post("/api/v1/conversations")
    c_id = conv_res.json()["id"]
    empty_msg = client.post(f"/api/v1/conversations/{c_id}/messages", json={"message": "   "})
    assert empty_msg.status_code == 400
    client.delete(f"/api/v1/conversations/{c_id}")

def test_preview_rejects_negative_limit():
    csv_content = b"item,amount\nA,10\nB,20\n"
    ds_id = client.post(
        "/api/v1/datasets",
        files={"file": ("test_preview_bounds.csv", csv_content, "text/csv")}
    ).json()["id"]
    try:
        assert client.get(f"/api/v1/datasets/{ds_id}/preview?limit=-1").status_code == 422
        assert client.get(f"/api/v1/datasets/{ds_id}/preview?limit=0").status_code == 422
    finally:
        client.delete(f"/api/v1/datasets/{ds_id}")

def test_upload_rejects_oversized_file(monkeypatch):
    monkeypatch.setattr(settings, "MAX_UPLOAD_MB", 0)
    res = client.post(
        "/api/v1/datasets/upload",
        files={"file": ("big.csv", b"a,b\n1,2\n", "text/csv")}
    )
    assert res.status_code == 413

def test_query_results_persist_in_message_history(monkeypatch):
    monkeypatch.setattr(settings, "LLM_API_KEY", None)
    csv_content = b"item,amount\nA,10\nB,20\n"
    ds_id = client.post(
        "/api/v1/datasets",
        files={"file": ("test_persist.csv", csv_content, "text/csv")}
    ).json()["id"]
    conv_id = client.post("/api/v1/conversations").json()["id"]
    try:
        msg_res = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"message": "What is the average amount of all records?", "dataset_ids": [ds_id]}
        )
        assert msg_res.status_code == 200
        sent = msg_res.json()
        hist = client.get(f"/api/v1/conversations/{conv_id}/messages").json()
        asst = next(m for m in hist if m["id"] == sent["message_id"])
        assert asst["metadata"]["columns"] == sent["columns"]
        assert asst["metadata"]["rows"] == sent["rows"]
    finally:
        client.delete(f"/api/v1/conversations/{conv_id}")
        client.delete(f"/api/v1/datasets/{ds_id}")

def test_app_api_key_enforced(monkeypatch):
    monkeypatch.setattr(settings, "APP_API_KEY", "test-secret-key")
    assert client.get("/api/v1/datasets").status_code == 401
    assert client.get("/api/v1/datasets", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/api/v1/datasets", headers={"X-API-Key": "test-secret-key"}).status_code == 200
    assert client.get("/api/v1/datasets", headers={"Authorization": "Bearer test-secret-key"}).status_code == 200
    assert client.get("/api/v1/health").status_code in [200, 503]

def test_message_length_and_rate_limit(monkeypatch):
    from app.core.security import reset_rate_limits
    reset_rate_limits()
    conv_id = client.post("/api/v1/conversations").json()["id"]
    try:
        too_long = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"message": "a" * 2001}
        )
        assert too_long.status_code == 422

        monkeypatch.setattr(settings, "RATE_LIMIT_CHAT_PER_MIN", 1)
        reset_rate_limits()
        first = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"message": "   "}
        )
        assert first.status_code == 400
        second = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"message": "   "}
        )
        assert second.status_code == 429
    finally:
        reset_rate_limits()
        client.delete(f"/api/v1/conversations/{conv_id}")

def test_owner_isolation_blocks_other_owner_dataset():
    from app.core.database import SessionLocal
    from app.services.ingestion import IngestionService
    from app.services.orchestrator import QueryOrchestrator

    db = SessionLocal()
    ds = None
    try:
        ds = IngestionService.ingest_dataset(
            db=db,
            filename="other_owner.csv",
            content=b"item,amount\nsecret,99\n",
            owner_id="alice",
        )
        res = QueryOrchestrator.process_message(
            db=db,
            conversation_id="bob-conv-isolation-test",
            question="show all rows",
            dataset_ids=[ds.id],
            owner_id="bob",
        )
        assert res["status"] == "no_dataset"
    finally:
        if ds is not None:
            from app.models.models import Conversation
            conv = db.query(Conversation).filter(Conversation.id == "bob-conv-isolation-test").first()
            if conv:
                db.delete(conv)
            db.delete(ds)
            db.commit()
        db.close()

def test_column_names_fast_path():
    csv_content = b"question,leetcode_link,difficulty\nTwo Sum,https://example.com,Easy\n"
    ds_id = client.post(
        "/api/v1/datasets",
        files={"file": ("test_cols.csv", csv_content, "text/csv")}
    ).json()["id"]
    conv_id = client.post("/api/v1/conversations").json()["id"]
    try:
        res = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"message": "column names", "dataset_ids": [ds_id]}
        )
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "success"
        assert data["columns"] == ["column_name", "type", "missing_count"]
        assert [r[0] for r in data["rows"]] == ["question", "leetcode_link", "difficulty"]
        assert "question, leetcode_link, difficulty" in data["answer"]

        count_res = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"message": "column count", "dataset_ids": [ds_id]}
        )
        assert count_res.status_code == 200
        count_data = count_res.json()
        assert count_data["status"] == "success"
        assert "3 columns" in count_data["answer"]
        assert "leetcode_link" not in count_data["answer"]
        assert count_data["columns"] == ["metric", "value"]
        assert count_data["rows"] == [["Columns", 3]]
    finally:
        client.delete(f"/api/v1/conversations/{conv_id}")
        client.delete(f"/api/v1/datasets/{ds_id}")

def test_llm_unavailable_ends_conversation_without_leaking_errors(monkeypatch):
    from app.services import sql_generator

    class _FailingCompletions:
        def create(self, **kwargs):
            raise RuntimeError("Error 404: model openai/gpt-oss-120b not available")

    class _FailingChat:
        completions = _FailingCompletions()

    class _FailingClient:
        chat = _FailingChat()

    monkeypatch.setattr(settings, "LLM_API_KEY", "gsk_fake_key")
    monkeypatch.setattr(sql_generator, "_build_llm_client", lambda _key: ("groq", _FailingClient()))

    csv_content = b"item,amount\nA,10\nB,20\n"
    ds_id = client.post(
        "/api/v1/datasets",
        files={"file": ("test_unavail.csv", csv_content, "text/csv")}
    ).json()["id"]
    conv_id = client.post("/api/v1/conversations").json()["id"]
    try:
        res = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"message": "What is the average amount?", "dataset_ids": [ds_id]}
        )
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "service_unavailable"
        assert "404" not in data["answer"]
        assert "gpt-oss" not in data["answer"].lower()
        assert "ended" in data["answer"].lower()
    finally:
        client.delete(f"/api/v1/conversations/{conv_id}")
        client.delete(f"/api/v1/datasets/{ds_id}")

def test_conversation_delete_keeps_shared_dataset():
    ds_id = client.post(
        "/api/v1/datasets",
        files={"file": ("test_shared.csv", b"item,amount\nA,10\nB,20\n", "text/csv")}
    ).json()["id"]
    conv_a = client.post("/api/v1/conversations").json()["id"]
    conv_b = client.post("/api/v1/conversations").json()["id"]
    try:
        client.post(
            f"/api/v1/conversations/{conv_a}/messages",
            json={"message": "How many rows and columns does this dataset have?", "dataset_ids": [ds_id]}
        )
        client.post(
            f"/api/v1/conversations/{conv_b}/messages",
            json={"message": "How many rows and columns does this dataset have?", "dataset_ids": [ds_id]}
        )
        assert client.delete(f"/api/v1/conversations/{conv_a}").status_code == 200
        # Dataset must remain because conv_b still references it.
        assert client.get(f"/api/v1/datasets/{ds_id}").status_code == 200
        # Deleting the last conversation removes the dataset.
        assert client.delete(f"/api/v1/conversations/{conv_b}").status_code == 200
        assert client.get(f"/api/v1/datasets/{ds_id}").status_code == 404
    finally:
        client.delete(f"/api/v1/conversations/{conv_a}")
        client.delete(f"/api/v1/conversations/{conv_b}")
        client.delete(f"/api/v1/datasets/{ds_id}")

def test_cross_owner_conversation_id_returns_404():
    from fastapi import HTTPException
    from app.core.database import SessionLocal
    from app.models.models import Conversation
    from app.services.orchestrator import QueryOrchestrator

    db = SessionLocal()
    conv_id = "cross-owner-collision-test"
    try:
        db.add(Conversation(id=conv_id, owner_id="alice", title="Alice"))
        db.commit()
        with pytest.raises(HTTPException) as exc:
            QueryOrchestrator.process_message(
                db=db,
                conversation_id=conv_id,
                question="hello",
                owner_id="bob",
            )
        assert exc.value.status_code == 404
    finally:
        conv = db.query(Conversation).filter(Conversation.id == conv_id).first()
        if conv:
            db.delete(conv)
            db.commit()
        db.close()

def test_dictionary_fast_path_sanitizes_internal_table_name():
    ds_id = client.post(
        "/api/v1/datasets",
        files={"file": ("test_dict_clean.csv", b"attrition,age\nYes,30\nNo,40\n", "text/csv")}
    ).json()["id"]
    conv_id = client.post("/api/v1/conversations").json()["id"]
    try:
        res = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"message": "what does the attrition column mean?", "dataset_ids": [ds_id]}
        )
        assert res.status_code == 200
        ans = res.json()["answer"]
        assert "ds_tbl_" not in ans
        assert "test_dict_clean" in ans
    finally:
        client.delete(f"/api/v1/conversations/{conv_id}")

def test_casual_metadata_and_missing_fast_paths():
    ds_id = client.post(
        "/api/v1/datasets",
        files={"file": ("test_casual.csv", b"name,score\nA,10\nB,\n", "text/csv")}
    ).json()["id"]
    conv_id = client.post("/api/v1/conversations").json()["id"]
    try:
        r_size = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"message": "how big is this file?", "dataset_ids": [ds_id]}
        ).json()
        assert r_size["status"] == "success"
        assert r_size["sql"] is None
        assert "2 rows" in r_size["answer"] and "2 columns" in r_size["answer"]

        r_miss = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"message": "what is missing in this data", "dataset_ids": [ds_id]}
        ).json()
        assert r_miss["status"] == "success"
        assert r_miss["sql"] is None
        assert "missing_count" in r_miss["columns"]
    finally:
        client.delete(f"/api/v1/conversations/{conv_id}")

