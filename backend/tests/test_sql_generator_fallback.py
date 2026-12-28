from app.services.sql_generator import SQLGenerator


def test_rate_comparison_groups_by_dimension_after_across():
    cols = [
        {"name": "survived", "type": "INTEGER"},
        {"name": "sex", "type": "TEXT"},
    ]
    plan = SQLGenerator._dynamic_analytical_generate(
        "Compare survived rates across sex",
        "ds_tbl_titanic",
        cols,
    )
    sql = plan["sql"].lower()
    assert 'group by "sex"' in sql
    assert 'as survived_rate_pct' in sql


def test_rate_comparison_groups_by_dimension_after_by():
    cols = [
        {"name": "department", "type": "TEXT"},
        {"name": "attrition", "type": "TEXT"},
    ]
    plan = SQLGenerator._dynamic_analytical_generate(
        "Compare attrition rate by department",
        "ds_tbl_hr",
        cols,
    )
    sql = plan["sql"].lower()
    assert 'group by "department"' in sql
    assert 'as attrition_rate_pct' in sql


def test_unfiltered_average_prefers_explicit_column():
    cols = [
        {"name": "total_rooms", "type": "INTEGER"},
        {"name": "bmi", "type": "REAL"},
        {"name": "charges", "type": "REAL"},
    ]
    plan = SQLGenerator._dynamic_analytical_generate(
        "What is the average bmi?",
        "ds_tbl_med",
        cols,
    )
    assert '"bmi"' in plan["sql"].lower()


def test_unfiltered_average_picks_value_not_total_rooms_for_price():
    cols = [
        {"name": "total_rooms", "type": "INTEGER"},
        {"name": "total_bedrooms", "type": "INTEGER"},
        {"name": "median_house_value", "type": "REAL"},
    ]
    plan = SQLGenerator._dynamic_analytical_generate(
        "What is the average price?",
        "ds_tbl_housing",
        cols,
    )
    assert '"median_house_value"' in plan["sql"].lower()


def test_duplicate_lookup_uses_explicit_column():
    cols = [
        {"name": "passengerid", "type": "INTEGER"},
        {"name": "ticket", "type": "TEXT"},
    ]
    plan = SQLGenerator._dynamic_analytical_generate(
        "How many duplicate ticket values are there?",
        "ds_tbl_titanic",
        cols,
    )
    assert '"ticket"' in plan["sql"].lower()
    assert "having count(*) > 1" in plan["sql"].lower()


def test_highest_lowest_uses_first_numeric_column_without_domain_hardcoding():
    cols = [
        {"name": "name", "type": "TEXT"},
        {"name": "latency_ms", "type": "REAL"},
        {"name": "status", "type": "TEXT"},
    ]
    plan = SQLGenerator._dynamic_analytical_generate(
        "Show highest and lowest values in separate tables",
        "ds_tbl_logs",
        cols,
    )
    sql = plan["sql"].lower()
    assert '"latency_ms"' in sql
    assert "max(" in sql and "min(" in sql
