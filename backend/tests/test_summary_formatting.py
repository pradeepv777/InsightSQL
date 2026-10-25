from app.services.orchestrator import _is_percentage_column


def test_money_rate_columns_are_not_percentages():
    assert not _is_percentage_column("dailyrate")
    assert not _is_percentage_column("hourlyrate")
    assert not _is_percentage_column("monthlyrate")


def test_percentage_columns_are_detected():
    assert _is_percentage_column("attrition_rate")
    assert _is_percentage_column("conversion_rate")
    assert _is_percentage_column("percent_salary_hike")
    assert _is_percentage_column("churn_pct")
