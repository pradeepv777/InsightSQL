import pytest
from app.services.sql_policy import SQLPolicyValidator, SQLPolicyError

def test_valid_select_query():
    sql = 'SELECT city, SUM(sales) FROM "ds_tbl_orders" GROUP BY city'
    allowed = {"ds_tbl_orders"}
    formatted = SQLPolicyValidator.validate_and_format(sql, allowed, max_rows=100)
    assert "LIMIT 100" in formatted
    assert "ds_tbl_orders" in formatted

def test_reject_destructive_drop():
    sql = 'DROP TABLE ds_tbl_orders'
    allowed = {"ds_tbl_orders"}
    with pytest.raises(SQLPolicyError) as exc:
        SQLPolicyValidator.validate_and_format(sql, allowed)
    assert exc.value.code in ["DISALLOWED_KEYWORD", "NOT_SELECT_STATEMENT"]

def test_reject_destructive_delete():
    sql = 'DELETE FROM ds_tbl_orders WHERE id = 1'
    allowed = {"ds_tbl_orders"}
    with pytest.raises(SQLPolicyError) as exc:
        SQLPolicyValidator.validate_and_format(sql, allowed)
    assert exc.value.code in ["DISALLOWED_KEYWORD", "NOT_SELECT_STATEMENT"]

def test_reject_multiple_statements():
    sql = 'SELECT * FROM ds_tbl_orders; DROP TABLE ds_tbl_orders;'
    allowed = {"ds_tbl_orders"}
    with pytest.raises(SQLPolicyError) as exc:
        SQLPolicyValidator.validate_and_format(sql, allowed)
    assert exc.value.code in ["MULTIPLE_STATEMENTS", "DISALLOWED_KEYWORD"]

def test_reject_write_inside_cte():
    sql = 'WITH d AS (DELETE FROM ds_tbl_orders RETURNING *) SELECT * FROM d'
    with pytest.raises(SQLPolicyError) as exc:
        SQLPolicyValidator.validate_and_format(sql, {"ds_tbl_orders"})
    assert exc.value.code == "NOT_SELECT_STATEMENT"

def test_reject_unauthorized_table():
    sql = 'SELECT * FROM "secret_users_table"'
    allowed = {"ds_tbl_orders"}
    with pytest.raises(SQLPolicyError) as exc:
        SQLPolicyValidator.validate_and_format(sql, allowed)
    assert exc.value.code == "UNAUTHORIZED_TABLE"

def test_reject_system_catalog_access():
    sql = 'SELECT * FROM pg_catalog.pg_tables'
    allowed = {"ds_tbl_orders"}
    with pytest.raises(SQLPolicyError) as exc:
        SQLPolicyValidator.validate_and_format(sql, allowed)
    assert exc.value.code in ["UNAUTHORIZED_SCHEMA", "UNAUTHORIZED_TABLE"]

def test_reject_forbidden_function():
    sql = 'SELECT pg_sleep(10) FROM ds_tbl_orders'
    allowed = {"ds_tbl_orders"}
    with pytest.raises(SQLPolicyError) as exc:
        SQLPolicyValidator.validate_and_format(sql, allowed)
    assert exc.value.code == "DISALLOWED_FUNCTION"

def test_allow_keyword_inside_string_literal():
    sql = "SELECT * FROM ds_tbl_orders WHERE status = 'update'"
    formatted = SQLPolicyValidator.validate_and_format(sql, {"ds_tbl_orders"}, max_rows=50)
    assert "LIMIT 50" in formatted
    assert "'update'" in formatted

def test_clamp_non_integer_limit():
    sql = "SELECT * FROM ds_tbl_orders LIMIT 100000 + 1"
    formatted = SQLPolicyValidator.validate_and_format(sql, {"ds_tbl_orders"}, max_rows=50)
    assert "LIMIT 50" in formatted

def test_reject_comment_only_sql():
    with pytest.raises(SQLPolicyError) as exc:
        SQLPolicyValidator.validate_and_format("-- just a comment", {"ds_tbl_orders"})
    assert exc.value.code == "EMPTY_QUERY"

def test_fallback_location_filter_escapes_quotes():
    from app.services.sql_generator import SQLGenerator
    plan = SQLGenerator._dynamic_analytical_generate(
        "filter to St. John's",
        "ds_tbl_orders",
        [{"name": "city", "type": "TEXT"}],
        conversation_context=[{"role": "assistant", "content": "ok"}],
    )
    assert "st. john''s" in plan["sql"].lower()

def test_reject_sqlite_load_extension():
    with pytest.raises(SQLPolicyError) as exc:
        SQLPolicyValidator.validate_and_format(
            "SELECT load_extension('evil') FROM ds_tbl_orders",
            {"ds_tbl_orders"},
        )
    assert exc.value.code == "DISALLOWED_FUNCTION"

def test_sqlite_query_timeout_aborts_slow_query(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError
    from app.core.config import settings
    from app.core.database import query_engine, readonly_is_sqlite

    if not readonly_is_sqlite:
        pytest.skip("SQLite-only progress handler test")

    monkeypatch.setattr(settings, "QUERY_TIMEOUT_MS", 50)
    with pytest.raises(OperationalError):
        with query_engine.connect() as conn:
            conn.execute(
                text(
                    "WITH RECURSIVE r(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM r WHERE x < 50000000) "
                    "SELECT COUNT(*) FROM r"
                )
            ).fetchall()
