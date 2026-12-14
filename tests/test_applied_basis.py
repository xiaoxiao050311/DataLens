from sql_agent.applied_basis import applied_basis


def success(sql):
    return {"status": "success", "sql": sql}


def test_basis_projects_verified_common_filters_including_a_calendar_year():
    a = success("SELECT count(*) FROM sales s WHERE s.status='settled' AND s.region='华东' "
                "AND s.ordered_at >= '2025-01-01' AND s.ordered_at < '2026-01-01'")
    b = success("SELECT sum(total) FROM sales WHERE region='华东' AND status='settled' "
                "AND strftime('%Y', ordered_at) = '2025'")
    assert applied_basis([a, b]) == {"filters": ["已结算", "华东", "2025 年"]}
    assert applied_basis([a, success("SELECT count(*) FROM sales WHERE region='华东'")]) == {
        "filters": ["华东"]}
    assert applied_basis([a, {"status": "error"}]) == applied_basis([a])


def test_basis_does_not_guess_from_sql_comments_boolean_branches_or_mixed_scopes():
    for sql in (
        "SELECT 'settled' AS status FROM sales",
        "SELECT count(*) FROM sales WHERE status <> 'settled'",
        "SELECT count(*) FROM sales WHERE status='settled' OR region='华东'",
        "SELECT count(*) FROM sales WHERE n BETWEEN 1 AND region='华东'",
        "SELECT count(*) FROM sales WHERE region='华东' UNION SELECT 1",
        "SELECT count(*) FROM sales WHERE status='settled' /* region='华东' */",
    ):
        got = applied_basis([success(sql)])
        assert got is None or "华东" not in got.get("filters", []), sql
        if "/*" not in sql:
            assert got is None, sql
    assert applied_basis([success("SELECT count(*) FROM sales WHERE city='广州'"),
                          success("SELECT count(*) FROM sales WHERE region='广州'")]) is None
    assert applied_basis([success("SELECT count(*) FROM sales WHERE strftime('%Y', ordered_at)='2025' "
                                  "AND strftime('%Y', shipped_at)='2026'")]) is None


def test_basis_separates_business_rules_from_sql_and_does_not_show_old_rules_on_temporary_turn():
    scope = {"rules": ["销售额按实收金额"]}
    assert applied_basis([], scope) is None
    sql = success("SELECT count(*) FROM sales WHERE region='华东'")
    assert applied_basis([sql], scope) == {"filters": ["华东"], "rules": ["销售额按实收金额"]}
    assert applied_basis([sql], scope, temporary=True) == {"filters": ["华东"], "temporary": True}
    assert applied_basis([success("SELECT 1")], temporary=True) == {"temporary": True}


def test_basis_is_frozen_in_saved_turns_and_not_added_to_plain_chat(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi.testclient import TestClient

    from sql_agent import web
    from sql_agent.sources import SourceStore

    source = SourceStore(tmp_path / "sources").import_file("sales.csv", b"amount\n3\n", "Fixture")
    sqls = iter((
        "SELECT count(*) FROM sales WHERE status='settled' AND region='华东' "
        "AND strftime('%Y', ordered_at)='2025'",
        "SELECT count(*) FROM sales WHERE region='华东' AND strftime('%Y', ordered_at)='2025' "
        "AND status IN ('settled','cancelled')",
        "SELECT count(*) FROM sales WHERE status='settled' AND region='华东' "
        "AND strftime('%Y', ordered_at)='2025'",
    ))

    async def runner(question, **kwargs):
        queries = [] if question == "hi" else [success(next(sqls))]
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="回答")]}],
                "query_results": queries, "executed_sql": [query["sql"] for query in queries]}

    monkeypatch.setattr(web, "run_agent", runner)
    with TestClient(web.create_app(tmp_path / "history.db"), base_url="http://localhost") as api:
        def ask(question, **extra):
            response = api.post("/api/query", json={"question": question, **extra})
            assert response.is_success, response.text
            return response.json()

        initial = ask("2025年华东销售额", source_id=source["id"])
        sid = initial["session_id"]
        temporary = ask("这次把取消单也算进去，还是下降吗？", session_id=sid)
        restored = ask("按原口径，2025年华东有几单？", session_id=sid)
        small_talk = ask("hi", session_id=sid)
        persisted = api.get(f"/api/conversations/{sid}/turns/{initial['id']}").json()
        assert persisted["run_stats"]["applied_basis"] == {"filters": ["已结算", "华东", "2025 年"]}
        assert temporary["run_stats"]["applied_basis"] == {
            "filters": ["已结算、已取消", "华东", "2025 年"], "temporary": True}
        assert restored["run_stats"]["applied_basis"] == persisted["run_stats"]["applied_basis"]
        assert "applied_basis" not in small_talk["run_stats"]



def test_basis_does_not_pair_date_bounds_from_different_joined_tables():
    import sqlite3
    from contextlib import closing

    sql = ("SELECT o.created_at FROM orders o JOIN refunds r ON o.id=r.order_id "
           "WHERE o.created_at >= '2025-01-01' AND r.created_at < '2026-01-01'")
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript("CREATE TABLE orders(id, created_at); CREATE TABLE refunds(order_id, created_at); "
                           "INSERT INTO orders VALUES(1, '2027-04-01'); "
                           "INSERT INTO refunds VALUES(1, '2024-10-01');")
        assert conn.execute(sql).fetchall() == [("2027-04-01",)]
    assert applied_basis([success(sql)]) is None
    assert applied_basis([success("SELECT id FROM orders WHERE created_at >= '2025-01-01' "
                                  "AND created_at < '2026-01-01' AND created_at >= '2025-04-01'")]) is None


def test_basis_compares_resolved_table_and_column_not_an_alias_or_column_name():
    orders = success("SELECT count(*) FROM orders o JOIN refunds r ON o.id=r.order_id WHERE o.status='settled'")
    renamed = success('SELECT count(*) FROM "orders" AS t WHERE t."status"=' + "'settled'")
    refunds = success("SELECT count(*) FROM refunds o WHERE o.status='settled'")
    assert applied_basis([orders, renamed]) == {"filters": ["已结算"]}
    assert applied_basis([orders, refunds]) is None
    assert applied_basis([success("SELECT count(*) FROM orders o JOIN orders p ON o.id=p.id "
                                  "WHERE o.status='settled'")]) is None
    assert applied_basis([success("SELECT count(*) FROM orders o, refunds r WHERE o.status='settled'")]) is None


def test_known_status_in_is_confirmed_and_never_shrinks_an_unknown_or_negated_set():
    base = "SELECT count(*) FROM orders o WHERE o."
    inclusion = success(base + "status IN ('settled', 'cancelled') AND o.region='华东'")
    reversed_order = success(base + "status IN ('cancelled','settled') AND o.region='华东'")
    assert applied_basis([inclusion, reversed_order], temporary=True) == {
        "filters": ["已结算、已取消", "华东"], "temporary": True}
    assert applied_basis([inclusion, success(base + "status='settled' AND o.region='华东'")]) == {
        "filters": ["华东"]}
    for suffix in ("status NOT IN ('settled','cancelled')", "status IN ('settled','mystery')",
                   "status IN ('settled', lower('CANCELLED'))",
                   "status IN ('settled','cancelled') OR o.region='华东'"):
        assert applied_basis([success(base + suffix)], temporary=True) == {"temporary": True}
