from app.services.orchestrator import _is_percentage_column, _format_cell_value, _HEADING_COLUMN_NAMES
from app.services.rag import simple_tokenize


def test_money_rate_columns_are_not_percentages():
    assert not _is_percentage_column("dailyrate")
    assert not _is_percentage_column("hourlyrate")
    assert not _is_percentage_column("monthlyrate")
    assert not _is_percentage_column("daily_rate")
    assert not _is_percentage_column("avg_daily_rate")
    assert _format_cell_value(1362, "dailyrate") == "$1,362.00"
    assert _format_cell_value(806.85, "avg_daily_rate") == "$806.85"


def test_percentage_columns_are_detected():
    assert _is_percentage_column("attrition_rate")
    assert _is_percentage_column("conversion_rate")
    assert _is_percentage_column("percent_salary_hike")
    assert _is_percentage_column("churn_pct")


def test_format_cell_value_edge_cases():
    assert _format_cell_value(2024, "release_year") == "2024"
    assert _format_cell_value(10042, "order_id") == "10042"
    assert _format_cell_value(12, "salary_count") == "12"
    assert _format_cell_value(-50, "amount") == "-$50.00"
    assert _format_cell_value(32050.23, "avg_charges") == "$32,050.23"
    assert _format_cell_value(84.15, "avg_fare") == "$84.15"
    assert _format_cell_value("0.0042", "p_value") == "0.0042"
    assert _format_cell_value("1e-05", "ratio") == "1e-05"
    assert _format_cell_value(None, "amount") == "N/A"


def test_sqlite_prompt_warns_union_all_branch_subqueries():
    from app.services.sql_generator import _SQLITE_GUIDANCE
    assert "union all" in _SQLITE_GUIDANCE.lower()
    assert "order by" in _SQLITE_GUIDANCE.lower() and "limit" in _SQLITE_GUIDANCE.lower()


def test_generic_data_columns_are_not_headings():
    for col in ("category", "type", "title", "group", "tag", "label"):
        assert col not in _HEADING_COLUMN_NAMES


def test_simple_tokenize_splits_camelcase():
    assert "monthly" in simple_tokenize("MonthlyIncome")
    assert "income" in simple_tokenize("MonthlyIncome")
    assert "link" in simple_tokenize("LeetCodeLink")
