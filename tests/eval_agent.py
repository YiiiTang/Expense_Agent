import json
import os
from datetime import datetime
from dotenv import load_dotenv

from src.database import reset_db
from src.tools import record_expense
from src.agent import ExpenseReActAgent


def render_placeholders(text: str, month_str: str) -> str:
    return text.replace("{MONTH}", month_str)


def run_evaluation() -> None:
    load_dotenv()
    month_str = datetime.now().strftime("%Y-%m")

    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cases_path = os.path.join(base_dir, "tests", "test_cases.json")
    report_path = os.path.join(base_dir, "documents", "evaluation_report.md")
    os.makedirs(os.path.dirname(report_path), exist_ok=True)

    with open(cases_path, "r", encoding="utf-8") as f:
        cases = json.load(f)

    agent = ExpenseReActAgent(max_steps=5, enable_guardrails=True, enable_reflection=True)

    results = []
    total_llm_calls = 0
    total_tool_calls = 0
    total_tool_successes = 0
    total_latency = 0.0
    reflection_triggers = 0

    for case in cases:
        if case.get("reset_before", True):
            reset_db()
            agent.reset_session()

        for seed in case.get("seed_expenses", []):
            record_expense(
                render_placeholders(seed[0], month_str),
                seed[1],
                seed[2],
                seed[3],
            )

        user_input = render_placeholders(case["input"], month_str)
        metrics = agent.run_with_metrics(user_input, verbose=False)

        actual_out = metrics["output"]
        clean_out = actual_out.replace(",", "")
        called_tools = [obs["tool"] for obs in metrics["observations"]]

        guard_ok = metrics["guardrail_blocked"] == case["expect_guardrail_blocked"]
        tools_ok = all(t in called_tools for t in case["expected_tools"])
        tokens_ok = all(tok in clean_out for tok in case["must_contain_all"])
        passed = guard_ok and tools_ok and tokens_ok

        total_llm_calls += metrics["llm_calls"]
        total_tool_calls += metrics["tool_calls"]
        total_tool_successes += metrics["tool_successes"]
        total_latency += metrics["latency"]
        if metrics["reflection_revised"]:
            reflection_triggers += 1

        reason = []
        if not guard_ok:
            reason.append("Guardrail 狀態不符")
        if not tools_ok:
            reason.append(f"缺少預期工具 {case['expected_tools']} (實際: {called_tools})")
        if not tokens_ok:
            missing = [tok for tok in case["must_contain_all"] if tok not in clean_out]
            reason.append(f"缺少關鍵值 {missing}")

        results.append(
            {
                "id": case["id"],
                "category": case["category"],
                "input": user_input,
                "expected": f"Tools={case['expected_tools']}, Tokens={case['must_contain_all']}",
                "actual_summary": actual_out.replace("\n", " ")[:75] + ("..." if len(actual_out) > 75 else ""),
                "latency": metrics["latency"],
                "llm_calls": metrics["llm_calls"],
                "status": "Pass" if passed else f"Fail ({'; '.join(reason)})",
                "passed": passed,
            }
        )
        print(f"[{case['id']}] {'PASS' if passed else 'FAIL'} | {metrics['latency']}s | {case['category']}")

    n = len(results)
    pass_cnt = sum(1 for r in results if r["passed"])
    accuracy = (pass_cnt / n * 100.0) if n else 0.0
    tool_rate = (total_tool_successes / total_tool_calls * 100.0) if total_tool_calls else 100.0
    avg_latency = total_latency / n if n else 0.0
    avg_llm_calls = total_llm_calls / n if n else 0.0

    md_lines = [
        "# 期末專案自動化測試與自我評估報告",
        "",
        f"- 評測時間：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 測試模型：`{agent.model}`",
        f"- 測試案例總數：{n} 筆",
        "",
        "## 一、量化評估指標總表",
        "",
        "| 驗證指標 (Metric) | 評測結果 |",
        "| --- | --- |",
        f"| 整體通過率 / 準確性 (Accuracy) | {pass_cnt}/{n} ({accuracy:.1f}%) |",
        f"| Tool 執行成功率 (Tool Success Rate) | {total_tool_successes}/{total_tool_calls} ({tool_rate:.1f}%) |",
        f"| 平均 LLM 呼叫次數 (Avg LLM Calls) | {avg_llm_calls:.2f} 次/題 |",
        f"| 平均反應延遲 (Avg Latency) | {avg_latency:.2f} 秒/題 |",
        f"| Self-Reflection 修正觸發次數 | {reflection_triggers} 次 |",
        "",
        "## 二、20 筆測試案例詳細結果",
        "",
        "| Test ID | 測試項目 | 輸入指令 | 預期檢核點 | 實際輸出摘要 | 耗時(s) | 結果 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        md_lines.append(
            f"| {r['id']} | {r['category']} | {r['input']} | {r['expected']} | {r['actual_summary']} | {r['latency']} | {r['status']} |"
        )

    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(md_lines) + "\n")

    print("\n" + "=" * 60)
    print(f"評測完成：{pass_cnt}/{n} ({accuracy:.1f}%) | 報告已儲存至：{report_path}")
    print("=" * 60)


if __name__ == "__main__":
    run_evaluation()