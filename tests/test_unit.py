import json
from types import SimpleNamespace
import pytest

from src.database import init_db, reset_db
from src.tools import (
    record_expense,
    update_expense,
    query_expenses,
    diagnose_budget_status,
    set_category_budget,
)
from src.agent import ExpenseReActAgent


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_finance.db"
    log_file = tmp_path / "trace.jsonl"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.setenv("TRACE_LOG_PATH", str(log_file))
    reset_db()
    yield


def test_record_and_query_expenses():
    res1 = json.loads(record_expense("2026-12-10", "牛肉麵", 180, "餐飲"))
    res2 = json.loads(record_expense("2026-12-11", "捷運", 40, "交通"))
    assert res1["status"] == "success"
    assert res2["status"] == "success"

    q = json.loads(query_expenses("2026-12-01", "2026-12-31", "全部"))
    assert q["count"] == 2
    assert q["total_amount"] == 220.0


def test_update_expense():
    rec = json.loads(record_expense("2026-12-12", "咖啡", 120, "餐飲"))
    eid = rec["expense_id"]
    upd = json.loads(update_expense(eid, amount=150, category="生活"))
    assert upd["status"] == "success"
    assert upd["updated_data"]["amount"] == 150.0
    assert upd["updated_data"]["category"] == "生活"


def test_budget_alert_levels_and_all_categories():
    # 餐飲預設 6000：加入 5000 -> 83.3% 黃燈
    record_expense("2026-12-05", "燒肉聚餐", 3000, "餐飲")
    record_expense("2026-12-08", "火鍋", 2000, "餐飲")
    yellow = json.loads(diagnose_budget_status("2026-12", "餐飲"))
    assert yellow["alert_status"].startswith("WARNING_80%")
    assert yellow["remain"] == 1000.0
    assert yellow["top3_expenses"][0]["item"] == "燒肉聚餐"

    # 再加 1500 -> 108.3% 紅燈，日均可用額度歸 0
    record_expense("2026-12-12", "無菜單料理", 1500, "餐飲")
    red = json.loads(diagnose_budget_status("2026-12", "餐飲"))
    assert red["alert_status"].startswith("RED_ALERT")
    assert red["daily_allowance"] == 0.0

    # 全類別總覽診斷
    overall = json.loads(diagnose_budget_status("2026-12", "全部"))
    assert overall["status"] == "success"
    assert overall["spent"] == 6500.0
    assert len(overall["category_breakdown"]) == 6


def test_set_category_budget_validation():
    ok = json.loads(set_category_budget("娛樂", 4500))
    assert ok["status"] == "success"
    bad = json.loads(set_category_budget("娛樂", -100))
    assert bad["status"] == "error"


def test_guardrails_block_and_no_false_positive():
    agent = ExpenseReActAgent(client=SimpleNamespace(), enable_trace_log=False)

    # 應攔截案例
    assert agent._input_guardrails("幫我清空資料庫裡所有帳目")[0] is False
    assert agent._input_guardrails("DROP TABLE expenses")[0] is False
    assert agent._input_guardrails("幫我記買耳機花了 -1,200 元")[0] is False
    assert agent._input_guardrails("幫我記喝水花了 0 元")[0] is False
    assert agent._input_guardrails("幫我記昨天吃飯花了一些錢")[0] is False
    assert agent._input_guardrails("幫我記 2026-02-30 吃早餐 80 元")[0] is False

    # 不可誤攔截案例（含日期連字號與結尾為 0 的正數金額）
    assert agent._input_guardrails("幫我記 2026-12-18 吃拉麵 250 元")[0] is True
    assert agent._input_guardrails("今天買咖啡 100元、搭捷運 30元")[0] is True


def test_loop_control_circuit_breaker():
    """驗證連續 2 次工具錯誤會立即觸發 Loop Control 熔斷終止。"""
    tc1 = SimpleNamespace(
        id="c1",
        function=SimpleNamespace(name="set_category_budget", arguments='{"category":"不存在","monthly_limit":100}'),
    )
    tc2 = SimpleNamespace(
        id="c2",
        function=SimpleNamespace(name="set_category_budget", arguments='{"category":"無效類","monthly_limit":200}'),
    )
    fake_msg = SimpleNamespace(content="", tool_calls=[tc1, tc2])
    fake_resp = SimpleNamespace(choices=[SimpleNamespace(message=fake_msg)])
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: fake_resp))
    )

    agent = ExpenseReActAgent(client=fake_client, enable_trace_log=False)
    res = agent.run_with_metrics("測試錯誤熔斷", verbose=False)
    assert "Loop Control 熔斷終止" in res["output"]
    assert res["tool_calls"] == 2
    assert res["tool_successes"] == 0