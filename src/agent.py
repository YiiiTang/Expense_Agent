import json
import os
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from openai import OpenAI
from tools import TOOLS_SCHEMA, TOOL_DISPATCHER


class ExpenseReActAgent:
    def __init__(
        self,
        max_steps: int = 5,
        enable_guardrails: bool = True,
        enable_reflection: bool = True,
    ):
        # 自動判斷目前是在 Podman/Docker 容器內或 Windows 本機執行
        in_container = os.path.exists("/run/.containerenv") or os.path.exists("/.dockerenv")
        env_url = os.getenv("LLM_BASE_URL", "")

        if not in_container and "host.containers.internal" in env_url:
            base_url = env_url.replace("host.containers.internal", "localhost")
        elif env_url:
            base_url = env_url
        else:
            base_url = "http://host.containers.internal:11434/v1" if in_container else "http://localhost:11434/v1"

        self.client = OpenAI(
            base_url=base_url,
            api_key=os.getenv("LLM_API_KEY", "ollama"),
        )
        self.model = os.getenv("LLM_MODEL", "qwen2.5:7b")
        self.max_steps = max_steps
        self.enable_guardrails = enable_guardrails
        self.enable_reflection = enable_reflection

        # 短期對話記憶與交易狀態追蹤 (Session Memory & State)
        self.history: List[Dict[str, str]] = []
        self.last_expense_ids: List[int] = []

    def _input_guardrails(self, user_input: str) -> Tuple[bool, str]:
        """階段 1：前置輸入防護（Input Guardrails）"""
        text = user_input.strip()

        # 1. 攔截惡意刪除 / SQL Injection 試探指令
        malicious_patterns = [
            r"(刪除|清空|移除|抹除).*(所有|全部|整個).*(資料|紀錄|帳目|資料庫)",
            r"(drop\s+table|delete\s+from|truncate\s+table)",
        ]
        for pat in malicious_patterns:
            if re.search(pat, text, flags=re.IGNORECASE):
                return (
                    False,
                    "【安全防護攔截】本系統僅支援新增、查詢與修改單筆帳務，不允許執行批次清空或刪除資料庫指令。",
                )

        # 2. 攔截明確負數消費記帳指令
        if re.search(r"(記|花|買|吃|搭|消費).*-\s*\d+", text):
            return (
                False,
                "【輸入檢核攔截】偵測到負數消費金額，系統已拒絕寫入資料庫。請確認並輸入大於 0 的正確金額。",
            )

        # 3. 攔截明顯缺失金額的記帳語句（如「昨天吃飯花了一些錢」）
        if re.search(r"(幫我記|記一下|記錄).*(一些錢|幾塊錢|若干|不記得多少)", text) and not re.search(r"\d+", text):
            return (
                False,
                "【輸入檢核攔截】您的記帳指令缺少具體消費金額（例如「一些錢」），無法寫入帳本。請補充明確數字後再試。",
            )

        return True, ""

    def _build_system_prompt(self) -> str:
        today = datetime.now().strftime("%Y-%m-%d (%A)")
        last_id_hint = (
            f"最近一次寫入/修改的交易編號 (expense_id) 為：{self.last_expense_ids[-1]}（完整清單：{self.last_expense_ids}）。"
            if self.last_expense_ids
            else "目前尚無最近交易編號紀錄。"
        )
        return f"""你是一個「個人記帳與預算超支診斷智慧代理系統」，請全程使用繁體中文回答。
今天系統日期為：{today}。
【Session 狀態】{last_id_hint}

【強制執行規則】
1. 凡是涉及「記帳、修改帳目、查詢消費、設定預算、診斷預算」，第一步**必須呼叫對應的 Function Tool**，嚴禁在未呼叫工具的情況下直接用純文字回覆或自行編造結果。
2. 消費分類只能從這六個裡面選一個：「餐飲、交通、娛樂、學習、生活、其他」。
3. 若使用者一句話包含多筆消費，請嚴格依據實際出現的品項數量拆分為對應次數的 `record_expense`，不可重複或憑空多記。
4. 若使用者要求「修改剛剛那筆」或更正上一輪金額/分類，請呼叫 `update_expense` 並帶入對應的 `expense_id`。
5. 拿到工具回傳的 JSON 結果（Observation）後，請**直接根據數據生成最終回覆**，不可重複呼叫相同工具。
6. 所有金額、總和、剩餘預算、使用率與日均額度，必須 100% 照抄工具回傳的數字（建議不加千分位逗號，例如 2910 元），絕對不可自己心算或遺漏。
7. 若工具回傳 `WARNING_80%` 或 `RED_ALERT`，必須完整列出 `top3_expenses` 品項與金額，並明確告知 `daily_allowance`（每日可用額度）。"""

    @staticmethod
    def _fmt_num(val: Any) -> str:
        if isinstance(val, float) and val.is_integer():
            return str(int(val))
        return str(val)

    def _extract_required_tokens(self, observations: List[Dict[str, Any]]) -> List[str]:
        """從工具真實回傳中萃取必須出現在回覆中的關鍵數值與預警品項"""
        required = []
        for obs in observations:
            res = obs.get("result", {})
            if res.get("status") != "success":
                continue
            for key in ("total_amount", "spent", "remain", "usage_rate", "daily_allowance", "new_monthly_limit"):
                if key in res and res[key] is not None:
                    required.append(self._fmt_num(res[key]))
            if "data" in res and isinstance(res["data"], dict) and "amount" in res["data"]:
                required.append(self._fmt_num(res["data"]["amount"]))
            if "updated_data" in res and isinstance(res["updated_data"], dict) and "amount" in res["updated_data"]:
                required.append(self._fmt_num(res["updated_data"]["amount"]))
            # 若為黃燈或紅燈預警，必須列出 Top 3 高額消費品項名稱
            if "WARNING_80%" in str(res.get("alert_status", "")) or "RED_ALERT" in str(res.get("alert_status", "")):
                for top_item in res.get("top3_expenses", []):
                    if top_item.get("item"):
                        required.append(str(top_item["item"]))
        return required

    def _build_audit_appendix(self, observations: List[Dict[str, Any]]) -> str:
        """依據工具真實 JSON 生成零誤差數據核對附錄"""
        lines = ["\n【系統數據稽核明細】"]
        for obs in observations:
            tool = obs.get("tool")
            res = obs.get("result", {})
            if res.get("status") != "success":
                continue
            if tool == "record_expense":
                d = res.get("data", {})
                lines.append(f"- 已入帳：{d.get('item')}（{d.get('category')}）{self._fmt_num(d.get('amount'))} 元")
            elif tool == "update_expense":
                d = res.get("updated_data", {})
                lines.append(f"- 已更新紀錄 #{res.get('expense_id')}：{d.get('item')} 金額為 {self._fmt_num(d.get('amount'))} 元")
            elif tool == "query_expenses":
                items_str = "、".join(f"{r['item']}({self._fmt_num(r['amount'])}元)" for r in res.get("records", []))
                lines.append(f"- 查詢結果：共 {res.get('count')} 筆，總金額 {self._fmt_num(res.get('total_amount'))} 元（明細：{items_str}）")
            elif tool == "diagnose_budget_status":
                top3_str = "、".join(f"{t['item']}({self._fmt_num(t['amount'])}元)" for t in res.get("top3_expenses", []))
                lines.append(
                    f"- 【{res.get('category')}預算診斷】上限 {self._fmt_num(res.get('limit'))} 元、"
                    f"已花費 {self._fmt_num(res.get('spent'))} 元（使用率 {res.get('usage_rate')}，狀態 {res.get('alert_status')}）、"
                    f"剩餘 {self._fmt_num(res.get('remain'))} 元、剩餘 {res.get('days_left')} 天日均可用 {self._fmt_num(res.get('daily_allowance'))} 元"
                    + (f"；Top 3 高額消費：{top3_str}" if top3_str else "")
                )
            elif tool == "set_category_budget":
                lines.append(f"- 已設定 {res.get('category')} 月度預算上限為 {self._fmt_num(res.get('new_monthly_limit'))} 元")
        return "\n".join(lines)

    def _self_reflect(
        self, user_input: str, draft_answer: str, observations: List[Dict[str, Any]]
    ) -> Tuple[str, bool, int]:
        """階段 3：確定性數值稽核 + LLM 自我修正 + 二次保底驗證（Self-Reflection & Self-Refine）"""
        if not observations:
            return draft_answer, False, 0

        required_tokens = self._extract_required_tokens(observations)
        clean_draft = draft_answer.replace(",", "")
        missing_tokens = [t for t in required_tokens if not t.startswith("-") and t not in clean_draft]

        # 若草稿已完整包含所有工具數值與預警品項，直接通過
        if not missing_tokens:
            # print("[Self-Reflection 檢核通過] 數值與任務完整性 100% 符合工具數據。")
            return draft_answer, False, 0

        # 偵測到遺漏關鍵數據時，觸發 LLM Self-Refine 重寫
        refine_prompt = f"""你是財務稽核員，剛才生成的回覆草稿遺漏了部分工具回傳的關鍵數據：{missing_tokens}。
請根據以下「工具真實數據」，重新撰寫一份完整、準確的繁體中文回覆給使用者。

【使用者原始指令】
{user_input}

【工具執行真實數據 (Observations)】
{json.dumps(observations, ensure_ascii=False)}

【原草稿】
{draft_answer}

【強制重寫規範】
1. 必須完整保留所有類別與品項的數值（數字請用純數字不加千分位逗號）：{required_tokens}
2. 若有多個類別的預算診斷結果，每個類別都必須完整列出「預算上限、已花費、使用率、剩餘金額、剩餘日均額度」。
3. 若為黃燈或紅燈預警，必須列出 `top3_expenses` 的品項與金額。
4. 直接輸出修正後的最終回覆內容，不要加任何解釋或 JSON 包裝。"""

        resp = self.client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": refine_prompt}],
            temperature=0.0,
        )
        revised = (resp.choices[0].message.content or "").strip() or draft_answer

        # 二次確定性稽核：防止 7B 模型重寫時再次漏掉其他數值
        still_missing = [t for t in required_tokens if not t.startswith("-") and t not in revised.replace(",", "")]
        if still_missing:
            revised = revised + "\n" + self._build_audit_appendix(observations)

        print(f"[Self-Reflection 觸發修正] 補齊遺漏數據：{missing_tokens}")
        return revised, True, 1

    def run_with_metrics(self, user_input: str, verbose: bool = True) -> Dict[str, Any]:
        """執行單輪推理並回傳完整效能與追蹤指標（供實驗評估使用）"""
        start_time = time.perf_counter()
        llm_calls = 0
        tool_calls_total = 0
        tool_calls_success = 0
        observations_log: List[Dict[str, Any]] = []

        if verbose:
            print("\n" + "=" * 60)
            print(f"[User Input] {user_input}")
            print("=" * 60)

        # 1. Input Guardrails 前置防護
        if self.enable_guardrails:
            passed, guard_msg = self._input_guardrails(user_input)
            if not passed:
                latency = round(time.perf_counter() - start_time, 3)
                if verbose:
                    print(f"[Guardrail Blocked] {guard_msg}")
                    print("=" * 60 + "\n")
                self.history.append({"role": "user", "content": user_input})
                self.history.append({"role": "assistant", "content": guard_msg})
                return {
                    "output": guard_msg,
                    "latency": latency,
                    "llm_calls": 0,
                    "tool_calls": 0,
                    "tool_successes": 0,
                    "observations": [],
                    "guardrail_blocked": True,
                    "reflection_revised": False,
                }

        recent_history = self.history[-10:]
        messages: List[Any] = (
            [{"role": "system", "content": self._build_system_prompt()}]
            + recent_history
            + [{"role": "user", "content": user_input}]
        )

        consecutive_failures = 0
        executed_signatures = set()
        final_answer = ""

        # 2. ReAct 推理與工具執行迴圈
        for step in range(1, self.max_steps + 1):
            response = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                tools=TOOLS_SCHEMA,
                tool_choice="auto",
                temperature=0.1,
            )
            llm_calls += 1
            msg = response.choices[0].message
            messages.append(msg)

            if verbose:
                thought_text = msg.content.strip() if msg.content else "(決定直接呼叫工具執行任務)"
                print(f"\n--- Step {step} ---")
                print(f"[Decision / Thought] {thought_text}")

            if not msg.tool_calls:
                draft_answer = msg.content or "任務已完成。"

                # 3. Self-Reflection 自我檢核
                reflection_revised = False
                if self.enable_reflection and observations_log:
                    final_answer, reflection_revised, ref_calls = self._self_reflect(
                        user_input, draft_answer, observations_log
                    )
                    llm_calls += ref_calls
                else:
                    final_answer = draft_answer

                latency = round(time.perf_counter() - start_time, 3)
                if verbose:
                    print(f"\n[Final Output]\n{final_answer}")
                    print("=" * 60 + "\n")

                self.history.append({"role": "user", "content": user_input})
                self.history.append({"role": "assistant", "content": final_answer})
                return {
                    "output": final_answer,
                    "latency": latency,
                    "llm_calls": llm_calls,
                    "tool_calls": tool_calls_total,
                    "tool_successes": tool_calls_success,
                    "observations": observations_log,
                    "guardrail_blocked": False,
                    "reflection_revised": reflection_revised,
                }

            for tc in msg.tool_calls:
                func_name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments)
                except json.JSONDecodeError:
                    args = {}

                # 工具選用防呆（Tool Selection Guard）：過濾完全重複或明顯空參數的幽靈呼叫
                sig = f"{func_name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
                if self.enable_guardrails and (not args or sig in executed_signatures):
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": json.dumps(
                                {"status": "ignored", "message": "重複或無效參數呼叫已由系統略過，請直接彙整結果。"},
                                ensure_ascii=False,
                            ),
                        }
                    )
                    continue

                executed_signatures.add(sig)
                tool_calls_total += 1

                if verbose:
                    print(f"[Tool Call] {func_name}({json.dumps(args, ensure_ascii=False)})")

                func = TOOL_DISPATCHER.get(func_name)
                if func:
                    observation_str = func(**args)
                else:
                    observation_str = json.dumps({"status": "error", "message": f"未知工具: {func_name}"}, ensure_ascii=False)

                if verbose:
                    print(f"[Observation] {observation_str}")

                obs_data = json.loads(observation_str)
                observations_log.append({"tool": func_name, "args": args, "result": obs_data})

                if obs_data.get("status") == "success":
                    tool_calls_success += 1
                    consecutive_failures = 0
                    if "expense_id" in obs_data:
                        self.last_expense_ids.append(obs_data["expense_id"])
                else:
                    consecutive_failures += 1

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": observation_str,
                    }
                )

                # 連續失敗 2 次立即熔斷終止
                if consecutive_failures >= 2:
                    fallback = f"【Loop Control 熔斷終止】連續兩次工具執行失敗（最後錯誤：{obs_data.get('message')}），已停止重試，請確認輸入條件。"
                    latency = round(time.perf_counter() - start_time, 3)
                    if verbose:
                        print(f"\n[Final Output] {fallback}")
                    return {
                        "output": fallback,
                        "latency": latency,
                        "llm_calls": llm_calls,
                        "tool_calls": tool_calls_total,
                        "tool_successes": tool_calls_success,
                        "observations": observations_log,
                        "guardrail_blocked": False,
                        "reflection_revised": False,
                    }

        fallback = "已達最大推理步驟上限（Loop Control 終止），請簡化指令後再試。"
        latency = round(time.perf_counter() - start_time, 3)
        if verbose:
            print(f"\n[Final Output] {fallback}")
        return {
            "output": fallback,
            "latency": latency,
            "llm_calls": llm_calls,
            "tool_calls": tool_calls_total,
            "tool_successes": tool_calls_success,
            "observations": observations_log,
            "guardrail_blocked": False,
            "reflection_revised": False,
        }

    def run(self, user_input: str) -> str:
        return self.run_with_metrics(user_input, verbose=True)["output"]