from app.services.orchestrator import _is_percentage_column, _format_cell_value
from app.services.rag import simple_tokenize


def test_money_rate_columns_are_not_percentages():
    assert not _is_percentage_column("dailyrate")
    assert not _is_percentage_column("hourlyrate")
    assert not _is_percentage_column("monthlyrate")
    assert _format_cell_value(1362, "dailyrate") == "$1,362.00"


def test_percentage_columns_are_detected():
    assert _is_percentage_column("attrition_rate")
    assert _is_percentage_column("conversion_rate")
    assert _is_percentage_column("percent_salary_hike")
    assert _is_percentage_column("churn_pct")


def test_simple_tokenize_splits_camelcase():
    assert "monthly" in simple_tokenize("MonthlyIncome")
    assert "income" in simple_tokenize("MonthlyIncome")
    assert "link" in simple_tokenize("LeetCodeLink")
