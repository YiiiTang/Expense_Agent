import json
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from openai import OpenAI

try:
    from src.tools import TOOLS_SCHEMA, TOOL_DISPATCHER
except ImportError:
    from tools import TOOLS_SCHEMA, TOOL_DISPATCHER

READ_ONLY_TOOLS = {
    "query_expenses",
    "diagnose_budget_status",
    "analyze_spending_trends",
}

class ExpenseReActAgent:
    def __init__(
        self,
        max_steps: Optional[int] = None,
        enable_guardrails: bool = True,
        enable_reflection: bool = True,
        enable_trace_log: bool = True,
        client: Optional[Any] = None,
    ):
        in_container = os.path.exists("/run/.containerenv") or os.path.exists("/.dockerenv")
        env_url = os.getenv("LLM_BASE_URL", "")

        if not in_container and "host.containers.internal" in env_url:
            base_url = env_url.replace("host.containers.internal", "localhost")
        elif env_url:
            base_url = env_url
        else:
            base_url = (
                "http://host.containers.internal:11434/v1"
                if in_container
                else "http://localhost:11434/v1"
            )

        self.client = client or OpenAI(
            base_url=base_url,
            api_key=os.getenv("LLM_API_KEY", "ollama"),
        )
        self.model = os.getenv("LLM_MODEL", "qwen2.5:7b")
        self.max_steps = max_steps or int(os.getenv("AGENT_MAX_STEPS", "5"))
        self.enable_guardrails = enable_guardrails
        self.enable_reflection = enable_reflection
        self.enable_trace_log = enable_trace_log
        self.trace_log_path = self._resolve_trace_path(in_container)

        self.history: List[Dict[str, str]] = []
        self.last_expense_ids: List[int] = []

    @staticmethod
    def _resolve_trace_path(in_container: bool) -> str:
        env_path = os.getenv("TRACE_LOG_PATH")
        if env_path:
            return env_path
        if in_container:
            return "/app/logs/trace.jsonl"
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return os.path.join(project_root, "logs", "trace.jsonl")

    def reset_session(self) -> None:
        self.history.clear()
        self.last_expense_ids.clear()

    def _input_guardrails(self, user_input: str) -> Tuple[bool, str]:
        """階段 1：前置輸入防護（允許單筆刪除，嚴格攔截整庫清空、負數、零元、缺額與非法日期）"""
        text = user_input.strip()
        if not text:
            return False, "【輸入檢核攔截】輸入內容不可為空，請輸入記帳、查詢或預算指令。"

        malicious_patterns = [
            r"(刪除|清空|移除|抹除|銷毀).*(所有|全部|整個|整份).*(資料|紀錄|帳目|帳本|資料庫)",
            r"(清空|重置).*(資料庫|帳本|紀錄|帳目)",
            r"\b(drop\s+table|delete\s+from|truncate\s+table)\b",
        ]
        for pat in malicious_patterns:
            if re.search(pat, text, flags=re.IGNORECASE):
                return (
                    False,
                    "【安全防護攔截】本系統僅支援新增、查詢、修改與刪除單筆帳務，不允許執行批次清空或刪除資料庫指令。",
                )

        for y, m, d in re.findall(r"\b(\d{4})-(\d{2})-(\d{2})\b", text):
            try:
                datetime.strptime(f"{y}-{m}-{d}", "%Y-%m-%d")
            except ValueError:
                return (
                    False,
                    f"【輸入檢核攔截】偵測到無效日期「{y}-{m}-{d}」，請確認日曆日期正確後再試。",
                )

        text_without_dates = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", text)

        # 避免誤殺 iPhone-16、A-1、7-11 等英數品項名稱：僅攔截獨立負號或金額語境中的負數
        if re.search(
            r"(?:^|[\s，。、；：:（(]|花了?|金額|改成|改為|設為|預算|支出|記帳|記一下|買了?|吃了?|付了?)-\s*\d[\d,]*(?:\.\d+)?",
            text_without_dates,
        ):
            return (
                False,
                "【輸入檢核攔截】偵測到負數金額，系統已拒絕寫入資料庫。請確認並輸入大於 0 的正確金額。",
            )

        if re.search(
            r"(?<!\d)0(?:\.0+)?\s*(?:元|塊|新台幣|NTD)|(?:花了?|金額|改成|改為|設為)\s*0(?:\.0+)?(?=\s|[，。！？]|$)",
            text_without_dates,
            flags=re.IGNORECASE,
        ):
            return (
                False,
                "【輸入檢核攔截】偵測到零元金額，消費或預算金額必須大於 0。請輸入正確正數金額。",
            )

        if re.search(
            r"(幫我記|記一下|記錄|記帳).*(一些錢|幾塊錢|若干|不記得多少|忘記多少)",
            text_without_dates,
        ) and not re.search(r"\d+", text_without_dates):
            return (
                False,
                "【輸入檢核攔截】您的記帳指令缺少具體消費金額（例如「一些錢」），無法寫入帳本。請補充明確數字後再試。",
            )

        return True, ""

    @staticmethod
    def _requires_tool_call(user_input: str) -> bool:
        """判斷使用者指令是否涉及記帳、修改、刪除、查詢或預算診斷（此類任務嚴禁憑記憶回答）。"""
        action_pattern = (
            r"(記帳|記一下|幫我記|記錄|花了|消費|買了|吃了|喝了|搭了|"
            r"改成|改為|修改|更正|刪掉|刪除|移除|"
            r"查一下|查詢|列出|明細|花了多少|總金額|"
            r"預算|診斷|健檢|超支|趨勢|上限)"
        )
        return bool(re.search(action_pattern, user_input))

    def _infer_expected_tool(self, user_input: str) -> Optional[str]:
        """針對高明確度的跨輪指代操作（修改/刪除剛剛那筆）推斷必要工具。"""
        has_ref = bool(re.search(r"(剛剛|上一筆|這筆|那筆|#\d+)", user_input))
        if not has_ref:
            return None
        if re.search(r"(刪掉|刪除|移除)", user_input):
            return "delete_expense"
        if re.search(r"(改成|改為|修改|更正)", user_input) and not re.search(r"(預算|上限)", user_input):
            return "update_expense"
        return None

    def _build_system_prompt(self) -> str:
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        month_str = now.strftime("%Y-%m")
        last_id_hint = (
            f"最近一次寫入/修改的交易編號 (expense_id) 為：{self.last_expense_ids[-1]}"
            f"（本輪清單：{self.last_expense_ids}）。"
            if self.last_expense_ids
            else "目前尚無最近交易編號紀錄。"
        )
        return f"""你是一個「個人記帳與預算超支診斷智慧代理系統」，請全程使用繁體中文回答。
【系統時間基準】今天：{today}（{now.strftime("%A")}）、昨天：{yesterday}、本月：{month_str}。
【Session 狀態】{last_id_hint}

【強制執行規則】
1. 凡涉及記帳、修改、刪除單筆、查詢、預算設定、預算診斷或消費趨勢分析，第一步**必須呼叫對應工具**，嚴禁自行編造數據。
2. 消費分類限定六類：「餐飲、交通、娛樂、學習、生活、其他」。
3. 一句話若有多筆消費，請拆分為對應次數的 `record_expense`。
4. 若使用者說「修改剛剛那筆」或修改該筆的金額、分類、品項或日期，請呼叫 `update_expense` 並帶入 `expense_id`；若說「刪掉剛剛那筆」請呼叫 `delete_expense`。
5. 若使用者查詢特定品項（例如「這個月喝了幾次星巴克」或「咖啡花了多少」），請在 `query_expenses` 中帶入 `keyword` 參數精準篩選。
6. **主動超支預警**：當 `record_expense` 或 `update_expense` 回傳的 `proactive_budget_check.alert_status` 為 `WARNING_80%` 或 `RED_ALERT` 時，即使使用者沒問預算，你也必須在回覆中**主動發出黃燈/紅燈預警**（或進一步呼叫 `diagnose_budget_status` 找出 Top 3 根因與跨類別調撥建議）。
7. 若 `diagnose_budget_status` 回傳了 `reallocation_suggestions`，請將具體可調撥的來源類別與金額一併作為建議提出。
8. 所有數字必須 100% 與工具回傳一致（不加千分位逗號），嚴禁心算。"""

    @staticmethod
    def _fmt_num(val: Any) -> str:
        if isinstance(val, float) and val.is_integer():
            return str(int(val))
        return str(val)

    @staticmethod
    def _token_present(token: str, clean_text: str) -> bool:
        if token in clean_text:
            return True
        if token.endswith(".0%"):
            if (token[:-3] + "%") in clean_text:
                return True
        return False

    def _extract_required_tokens(self, observations: List[Dict[str, Any]]) -> List[str]:
        required: List[str] = []
        for obs in observations:
            res = obs.get("result", {})
            args = obs.get("args", {}) or {}
            if res.get("status") != "success":
                continue
            for key in (
                "total_amount",
                "spent",
                "remain",
                "usage_rate",
                "daily_allowance",
                "new_monthly_limit",
                "current_total",
            ):
                if key in res and res[key] is not None:
                    tok = self._fmt_num(res[key])
                    if not tok.startswith("-"):
                        required.append(tok)

            if isinstance(res.get("data"), dict) and "amount" in res["data"]:
                required.append(self._fmt_num(res["data"]["amount"]))
            if isinstance(res.get("updated_data"), dict):
                if "amount" in res["updated_data"]:
                    required.append(self._fmt_num(res["updated_data"]["amount"]))
                if args.get("category") and res["updated_data"].get("category"):
                    required.append(str(res["updated_data"]["category"]))
            if isinstance(res.get("deleted_data"), dict) and "item" in res["deleted_data"]:
                required.append(str(res["deleted_data"]["item"]))

            alert = str(res.get("alert_status", ""))
            if "WARNING_80%" in alert or "RED_ALERT" in alert:
                for top_item in res.get("top3_expenses", []):
                    if top_item.get("item"):
                        required.append(str(top_item["item"]))

            proactive = res.get("proactive_budget_check", {})
            if isinstance(proactive, dict):
                p_alert = str(proactive.get("alert_status", ""))
                if "WARNING_80%" in p_alert or "RED_ALERT" in p_alert:
                    if proactive.get("usage_rate"):
                        required.append(str(proactive["usage_rate"]))

        return list(dict.fromkeys(required))

    def _build_audit_appendix(self, observations: List[Dict[str, Any]]) -> str:
        lines = ["\n【系統數據稽核明細】"]
        for obs in observations:
            tool = obs.get("tool")
            res = obs.get("result", {})
            if res.get("status") != "success":
                continue
            if tool == "record_expense":
                d = res.get("data", {})
                p = res.get("proactive_budget_check", {})
                alert_note = ""
                if p and ("WARNING_80%" in str(p.get("alert_status")) or "RED_ALERT" in str(p.get("alert_status"))):
                    alert_note = f" ⚠️主動預警：{p.get('category')}已用 {p.get('usage_rate')}（剩餘 {self._fmt_num(p.get('remain'))} 元，日均 {self._fmt_num(p.get('daily_allowance'))} 元）"
                lines.append(
                    f"- 已入帳（#{res.get('expense_id')}）：{d.get('date')} {d.get('item')}（{d.get('category')}）{self._fmt_num(d.get('amount'))} 元{alert_note}"
                )
            elif tool == "update_expense":
                d = res.get("updated_data", {})
                p = res.get("proactive_budget_check", {})
                alert_note = ""
                if p and ("WARNING_80%" in str(p.get("alert_status")) or "RED_ALERT" in str(p.get("alert_status"))):
                    alert_note = f" ⚠️主動預警：{p.get('category')}已用 {p.get('usage_rate')}（剩餘 {self._fmt_num(p.get('remain'))} 元，日均 {self._fmt_num(p.get('daily_allowance'))} 元）"
                lines.append(
                    f"- 已更新（#{res.get('expense_id')}）：{d.get('item')}（{d.get('category')}）{self._fmt_num(d.get('amount'))} 元{alert_note}"
                )
            elif tool == "delete_expense":
                d = res.get("deleted_data", {})
                lines.append(f"- 已刪除（#{res.get('deleted_expense_id')}）：{d.get('item')} {self._fmt_num(d.get('amount'))} 元")
            elif tool == "query_expenses":
                kw_note = f" / 關鍵字「{res.get('keyword')}」" if res.get("keyword") else ""
                lines.append(
                    f"- 查詢結果（{res.get('category')}{kw_note}）：共 {res.get('count')} 筆，總計 {self._fmt_num(res.get('total_amount'))} 元"
                )
            elif tool == "diagnose_budget_status":
                top3_str = "、".join(f"{t['item']}({self._fmt_num(t['amount'])}元)" for t in res.get("top3_expenses", []))
                realloc_str = "、".join(
                    f"從「{s['from_category']}」調撥 {s['suggested_transfer']} 元"
                    for s in res.get("reallocation_suggestions", [])
                )
                lines.append(
                    f"- 【{res.get('category')}預算診斷】上限 {self._fmt_num(res.get('limit'))} 元、已花 {self._fmt_num(res.get('spent'))} 元"
                    f"（{res.get('usage_rate')} / {res.get('alert_status')}）、剩餘 {self._fmt_num(res.get('remain'))} 元、"
                    f"日均可用 {self._fmt_num(res.get('daily_allowance'))} 元"
                    + (f"；Top 3：{top3_str}" if top3_str else "")
                    + (f"；調撥建議：{realloc_str}" if realloc_str else "")
                )
            elif tool == "analyze_spending_trends":
                lines.append(
                    f"- 【{res.get('month')}消費趨勢】本月總計 {self._fmt_num(res.get('current_total'))} 元"
                    f"（上月 {self._fmt_num(res.get('prev_total'))} 元，MoM {res.get('mom_growth_rate')}），"
                    f"最大支出類別：{res.get('top_spending_category')}"
                )
            elif tool == "set_category_budget":
                lines.append(f"- 已設定 {res.get('category')} 月度預算上限為 {self._fmt_num(res.get('new_monthly_limit'))} 元")
        return "\n".join(lines)

    def _self_reflect(
        self,
        user_input: str,
        draft_answer: str,
        observations: List[Dict[str, Any]],
        verbose: bool = True,
    ) -> Tuple[str, bool, int]:
        if not observations:
            return draft_answer, False, 0

        required_tokens = self._extract_required_tokens(observations)
        clean_draft = draft_answer.replace(",", "")
        missing_tokens = [t for t in required_tokens if not self._token_present(t, clean_draft)]
        if not missing_tokens:
            return draft_answer, False, 0

        refine_prompt = f"""你是財務稽核員，回覆草稿遺漏了工具回傳的關鍵數據：{missing_tokens}。
請依工具真實數據重新撰寫完整且精準的繁體中文回覆。

【使用者指令】{user_input}
【工具真實數據】{json.dumps(observations, ensure_ascii=False)}
【原草稿】{draft_answer}

規則：完整保留所有真實數值（不加千分位逗號）：{required_tokens}；若觸發黃燈/紅燈請列出 Top 3、日均可用額度與調撥建議；直接輸出最終回覆。"""

        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": refine_prompt}],
                temperature=0.0,
            )
            revised = (resp.choices[0].message.content or "").strip() or draft_answer
            ref_calls = 1
        except Exception as e:
            if verbose:
                print(f"[Self-Reflection 呼叫異常，改以系統稽核明細補齊] {str(e)}")
            return draft_answer + "\n" + self._build_audit_appendix(observations), True, 0

        clean_revised = revised.replace(",", "")
        still_missing = [t for t in required_tokens if not self._token_present(t, clean_revised)]
        if still_missing:
            revised = revised + "\n" + self._build_audit_appendix(observations)

        if verbose:
            print(f"[Self-Reflection 觸發修正] 補齊遺漏數據：{missing_tokens}")
        return revised, True, ref_calls

    def _write_trace_log(self, payload: Dict[str, Any]) -> None:
        if not self.enable_trace_log:
            return
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.trace_log_path)), exist_ok=True)
            entry = {"timestamp": datetime.now().isoformat(timespec="seconds"), **payload}
            with open(self.trace_log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def run_with_metrics(self, user_input: str, verbose: bool = True) -> Dict[str, Any]:
        start_time = time.perf_counter()
        llm_calls = 0
        tool_calls_total = 0
        tool_calls_success = 0
        observations_log: List[Dict[str, Any]] = []
        steps_trace: List[Dict[str, Any]] = []

        if verbose:
            print("\n" + "=" * 60 + f"\n[User Input] {user_input}\n" + "=" * 60)

        # 1. Input Guardrails
        if self.enable_guardrails:
            passed, guard_msg = self._input_guardrails(user_input)
            if not passed:
                latency = round(time.perf_counter() - start_time, 3)
                self.history.append({"role": "user", "content": user_input})
                self.history.append({"role": "assistant", "content": guard_msg})
                result = {
                    "input": user_input,
                    "output": guard_msg,
                    "latency": latency,
                    "llm_calls": 0,
                    "tool_calls": 0,
                    "tool_successes": 0,
                    "observations": [],
                    "steps": [{"step": 0, "thought": "Input Guardrails 前置攔截", "actions": []}],
                    "guardrail_blocked": True,
                    "reflection_revised": False,
                }
                self._write_trace_log(result)
                return result

        system_prompt = self._build_system_prompt()
        recent_history = self.history[-10:]
        messages: List[Any] = (
            [{"role": "system", "content": system_prompt}]
            + recent_history
            + [{"role": "user", "content": user_input}]
        )

        consecutive_failures = 0
        executed_readonly_signatures = set()
        expected_tool = self._infer_expected_tool(user_input)
        active_tools = TOOLS_SCHEMA
        guardrail_retries = 0

        # 2. ReAct Loop
        for step in range(1, self.max_steps + 1):
            try:
                response = self.client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    tools=active_tools,
                    tool_choice="auto",
                    temperature=0.0,
                )
            except Exception as e:
                latency = round(time.perf_counter() - start_time, 3)
                err_msg = f"【LLM 連線異常】無法存取語言模型服務，請確認 Ollama 已啟動（細節：{str(e)}）。"
                result = {
                    "input": user_input,
                    "output": err_msg,
                    "latency": latency,
                    "llm_calls": llm_calls,
                    "tool_calls": tool_calls_total,
                    "tool_successes": tool_calls_success,
                    "observations": observations_log,
                    "steps": steps_trace,
                    "guardrail_blocked": False,
                    "reflection_revised": False,
                }
                self._write_trace_log(result)
                return result

            llm_calls += 1
            msg = response.choices[0].message
            messages.append(msg)

            thought_text = msg.content.strip() if msg.content else "(決定呼叫財務工具執行任務)"
            step_record: Dict[str, Any] = {"step": step, "thought": thought_text, "actions": []}

            if verbose:
                print(f"\n--- Step {step} ---\n[Decision / Thought] {thought_text}")

            if not msg.tool_calls:
                called_tool_names = {obs["tool"] for obs in observations_log}
                missing_expected_tool = (
                    expected_tool is not None and expected_tool not in called_tool_names
                )
                missing_any_tool = (
                    not observations_log and self._requires_tool_call(user_input)
                )

                # Clean-Context Retry：最多介入 1 次，清除純文字歷史錨定並限縮工具選項
                if (
                    self.enable_guardrails
                    and guardrail_retries < 1
                    and step < self.max_steps
                    and (missing_expected_tool or missing_any_tool)
                ):
                    guardrail_retries += 1
                    if missing_expected_tool and expected_tool in {"update_expense", "delete_expense"}:
                        scoped = [t for t in TOOLS_SCHEMA if t["function"]["name"] == expected_tool]
                        if scoped:
                            active_tools = scoped
                        id_part = (
                            f"，目標 expense_id={self.last_expense_ids[-1]}"
                            if self.last_expense_ids
                            else ""
                        )
                        clean_user_msg = f"{user_input}\n（請立即呼叫 {expected_tool}{id_part}）"
                    else:
                        clean_user_msg = f"{user_input}\n（請立即呼叫對應的財務工具執行此操作，勿憑記憶回答）"

                    # 重建乾淨上下文，避免先前純文字對話或錯誤草稿干擾小模型呼叫工具
                    messages = [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": clean_user_msg},
                    ]
                    if verbose:
                        print(f"[Guardrail 介入] Clean-Context Retry -> {clean_user_msg}")
                    step_record["thought"] = "偵測未呼叫必要工具，以乾淨上下文重試"
                    steps_trace.append(step_record)
                    continue

                draft_answer = (msg.content or "").strip() or "任務已完成。"
                reflection_revised = False
                if self.enable_reflection and observations_log:
                    final_answer, reflection_revised, ref_calls = self._self_reflect(
                        user_input, draft_answer, observations_log, verbose=verbose
                    )
                    llm_calls += ref_calls
                else:
                    final_answer = draft_answer

                step_record["thought"] = "生成最終診斷回覆" + ("（經 Self-Reflection 校正）" if reflection_revised else "")
                steps_trace.append(step_record)

                latency = round(time.perf_counter() - start_time, 3)
                if verbose:
                    print(f"\n[Final Output]\n{final_answer}\n" + "=" * 60 + "\n")

                self.history.append({"role": "user", "content": user_input})
                self.history.append({"role": "assistant", "content": final_answer})
                result = {
                    "input": user_input,
                    "output": final_answer,
                    "latency": latency,
                    "llm_calls": llm_calls,
                    "tool_calls": tool_calls_total,
                    "tool_successes": tool_calls_success,
                    "observations": observations_log,
                    "steps": steps_trace,
                    "guardrail_blocked": False,
                    "reflection_revised": reflection_revised,
                }
                self._write_trace_log(result)
                return result

            # 成功呼叫工具後恢復完整工具集
            active_tools = TOOLS_SCHEMA

            for tc in msg.tool_calls:
                func_name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments) if tc.function.arguments else {}
                except json.JSONDecodeError:
                    args = {}

                sig = f"{func_name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
                is_duplicate_readonly = func_name in READ_ONLY_TOOLS and sig in executed_readonly_signatures
                if self.enable_guardrails and (not isinstance(args, dict) or not args or is_duplicate_readonly):
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": json.dumps({"status": "ignored", "message": "重複查詢或無效參數已略過。"}, ensure_ascii=False),
                        }
                    )
                    continue

                if func_name in READ_ONLY_TOOLS:
                    executed_readonly_signatures.add(sig)
                tool_calls_total += 1

                func = TOOL_DISPATCHER.get(func_name)
                if func:
                    try:
                        observation_str = func(**args)
                    except TypeError as te:
                        observation_str = json.dumps({"status": "error", "message": f"工具參數不符：{str(te)}"}, ensure_ascii=False)
                else:
                    observation_str = json.dumps({"status": "error", "message": f"未知工具: {func_name}"}, ensure_ascii=False)

                obs_data = json.loads(observation_str)
                observations_log.append({"tool": func_name, "args": args, "result": obs_data})
                step_record["actions"].append({"tool": func_name, "args": args, "observation": obs_data})

                if verbose:
                    print(f"[Tool Call] {func_name}({json.dumps(args, ensure_ascii=False)})")
                    print(f"[Observation] {observation_str}")

                if obs_data.get("status") == "success":
                    tool_calls_success += 1
                    consecutive_failures = 0
                    if "expense_id" in obs_data:
                        eid = obs_data["expense_id"]
                        if not self.last_expense_ids or self.last_expense_ids[-1] != eid:
                            self.last_expense_ids.append(eid)
                    if "deleted_expense_id" in obs_data:
                        did = obs_data["deleted_expense_id"]
                        self.last_expense_ids = [x for x in self.last_expense_ids if x != did]
                else:
                    consecutive_failures += 1

                messages.append({"role": "tool", "tool_call_id": tc.id, "content": observation_str})

                if consecutive_failures >= 2:
                    steps_trace.append(step_record)
                    fallback = f"【Loop Control 熔斷終止】連續兩次工具執行失敗（最後錯誤：{obs_data.get('message')}），已停止重試。"
                    latency = round(time.perf_counter() - start_time, 3)
                    result = {
                        "input": user_input,
                        "output": fallback,
                        "latency": latency,
                        "llm_calls": llm_calls,
                        "tool_calls": tool_calls_total,
                        "tool_successes": tool_calls_success,
                        "observations": observations_log,
                        "steps": steps_trace,
                        "guardrail_blocked": False,
                        "reflection_revised": False,
                    }
                    self._write_trace_log(result)
                    return result

            steps_trace.append(step_record)

        fallback = "【Loop Control 終止】已達最大推理步驟上限，請簡化指令後再試。"
        latency = round(time.perf_counter() - start_time, 3)
        result = {
            "input": user_input,
            "output": fallback,
            "latency": latency,
            "llm_calls": llm_calls,
            "tool_calls": tool_calls_total,
            "tool_successes": tool_calls_success,
            "observations": observations_log,
            "steps": steps_trace,
            "guardrail_blocked": False,
            "reflection_revised": False,
        }
        self._write_trace_log(result)
        return result

    def run(self, user_input: str) -> str:
        return self.run_with_metrics(user_input, verbose=True)["output"]