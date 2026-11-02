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

