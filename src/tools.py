import calendar
import json
from datetime import datetime
from typing import Any, Dict, List, Optional

try:
    from src.database import get_connection
except ImportError:
    from database import get_connection

VALID_CATEGORIES = ("餐飲", "交通", "娛樂", "學習", "生活", "其他")
VALID_CATEGORY_SET = set(VALID_CATEGORIES)


def _error(message: str) -> str:
    return json.dumps({"status": "error", "message": message}, ensure_ascii=False)


def _compute_light(rate: float) -> str:
    if rate >= 100.0:
        return "RED_ALERT (>=100%)"
    if rate >= 80.0:
        return "WARNING_80% (80%~99%)"
    return "GREEN_OK (<80%)"


def _calc_days_left(year: int, mon: int) -> int:
    now = datetime.now()
    last_day = calendar.monthrange(year, mon)[1]
    if now.year == year and now.month == mon:
        return max(1, last_day - now.day + 1)
    return last_day


def _prev_month(month: str) -> str:
    year, mon = map(int, month.split("-"))
    if mon == 1:
        return f"{year - 1}-12"
    return f"{year}-{mon - 1:02d}"


def _quick_budget_snapshot(conn, month: str, category: str) -> Dict[str, Any]:
    """內部共用函式：計算該類別當月即時預算狀態（供主動預警使用）。"""
    cursor = conn.cursor()
    cursor.execute("SELECT monthly_limit FROM budgets WHERE category = ?", (category,))
    row = cursor.fetchone()
    if not row:
        return {}
    limit = float(row["monthly_limit"])
    cursor.execute(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM expenses WHERE strftime('%Y-%m', date) = ? AND category = ?",
        (month, category),
    )
    spent = round(float(cursor.fetchone()["s"]), 2)
    rate = (spent / limit * 100.0) if limit > 0 else 0.0
    remain = round(limit - spent, 2)
    year, mon = map(int, month.split("-"))
    days_left = _calc_days_left(year, mon)
    return {
        "month": month,
        "category": category,
        "limit": limit,
        "spent": spent,
        "usage_rate": f"{rate:.1f}%",
        "alert_status": _compute_light(rate),
        "remain": remain,
        "days_left": days_left,
        "daily_allowance": round(max(0.0, remain) / days_left, 1),
    }


def record_expense(date: str, item: str, amount: float, category: str) -> str:
    """工具 1：寫入單筆消費紀錄，並自動附帶該類別最新預算水位（主動預警觸發器）。"""
    try:
        dt = datetime.strptime(date, "%Y-%m-%d")
        item_clean = str(item).strip()
        if not item_clean:
            return _error("消費品項名稱不可為空")
        amt = float(amount)
        if amt <= 0:
            return _error("消費金額必須大於 0")
        if category not in VALID_CATEGORY_SET:
            return _error(f"無效類別 '{category}'，僅支援：{list(VALID_CATEGORIES)}")

        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO expenses (date, item, amount, category) VALUES (?, ?, ?, ?)",
                (date, item_clean, round(amt, 2), category),
            )
            expense_id = cursor.lastrowid
            conn.commit()
            snapshot = _quick_budget_snapshot(conn, dt.strftime("%Y-%m"), category)

        return json.dumps(
            {
                "status": "success",
                "expense_id": expense_id,
                "data": {
                    "date": date,
                    "item": item_clean,
                    "amount": round(amt, 2),
                    "category": category,
                },
                "proactive_budget_check": snapshot,
            },
            ensure_ascii=False,
        )
    except ValueError:
        return _error("日期或金額格式錯誤（日期必須為 YYYY-MM-DD，金額必須為正數）")
    except Exception as e:
        return _error(f"資料庫寫入異常: {str(e)}")


def update_expense(
    expense_id: int,
    item: Optional[str] = None,
    amount: Optional[float] = None,
    category: Optional[str] = None,
    date: Optional[str] = None,
) -> str:
    """工具 2：依據交易 ID 修改既有消費紀錄，支援跨輪指代更正並回傳最新預算水位。"""
    try:
        eid = int(expense_id)
        if amount is not None and float(amount) <= 0:
            return _error("修改後的金額必須大於 0")
        if category is not None and category not in VALID_CATEGORY_SET:
            return _error(f"無效類別 '{category}'，僅支援：{list(VALID_CATEGORIES)}")
        if date is not None:
            datetime.strptime(date, "%Y-%m-%d")

        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, date, item, amount, category FROM expenses WHERE id = ?",
                (eid,),
            )
            existing = cursor.fetchone()
            if not existing:
                return _error(f"找不到編號為 {eid} 的消費紀錄")

            new_date = date if date is not None else existing["date"]
            new_item = item.strip() if item is not None and item.strip() else existing["item"]
            new_amount = round(float(amount), 2) if amount is not None else existing["amount"]
            new_category = category if category is not None else existing["category"]

            cursor.execute(
                "UPDATE expenses SET date = ?, item = ?, amount = ?, category = ? WHERE id = ?",
                (new_date, new_item, new_amount, new_category, eid),
            )
            conn.commit()
            dt = datetime.strptime(new_date, "%Y-%m-%d")
            snapshot = _quick_budget_snapshot(conn, dt.strftime("%Y-%m"), new_category)

        return json.dumps(
            {
                "status": "success",
                "expense_id": eid,
                "updated_data": {
                    "date": new_date,
                    "item": new_item,
                    "amount": new_amount,
                    "category": new_category,
                },
                "proactive_budget_check": snapshot,
            },
            ensure_ascii=False,
        )
    except ValueError:
        return _error("參數格式錯誤（日期需為 YYYY-MM-DD，金額與編號需為數字）")
    except Exception as e:
        return _error(f"更新失敗: {str(e)}")


def delete_expense(expense_id: int) -> str:
    """工具 3：依交易編號精準刪除單筆誤記消費（整庫清空仍由 Guardrails 禁止）。"""
    try:
        eid = int(expense_id)
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, date, item, amount, category FROM expenses WHERE id = ?",
                (eid,),
            )
            existing = cursor.fetchone()
            if not existing:
                return _error(f"找不到編號為 {eid} 的消費紀錄，無法刪除")
            deleted_data = dict(existing)
            cursor.execute("DELETE FROM expenses WHERE id = ?", (eid,))
            conn.commit()

        return json.dumps(
            {
                "status": "success",
                "deleted_expense_id": eid,
                "deleted_data": deleted_data,
            },
            ensure_ascii=False,
        )
    except ValueError:
        return _error("交易編號必須為整數")
    except Exception as e:
        return _error(f"刪除失敗: {str(e)}")


def query_expenses(
    start_date: str,
    end_date: str,
    category: Optional[str] = None,
    keyword: Optional[str] = None,
) -> str:
    """工具 4：依日期區間、類別與品項關鍵字查詢歷史消費明細、筆數與總金額。"""
    try:
        dt_start = datetime.strptime(start_date, "%Y-%m-%d")
        dt_end = datetime.strptime(end_date, "%Y-%m-%d")
        if dt_start > dt_end:
            return _error("起始日期不可晚於結束日期")

        if category and category != "全部" and category not in VALID_CATEGORY_SET:
            return _error(f"無效類別 '{category}'，僅支援：{list(VALID_CATEGORIES)} 或 全部")

        kw = keyword.strip() if isinstance(keyword, str) and keyword.strip() else None

        conditions = ["date BETWEEN ? AND ?"]
        params: List[Any] = [start_date, end_date]

        if category and category != "全部":
            conditions.append("category = ?")
            params.append(category)

        if kw:
            conditions.append("item LIKE ?")
            params.append(f"%{kw}%")

        sql = f"""
            SELECT id, date, item, amount, category
            FROM expenses
            WHERE {' AND '.join(conditions)}
            ORDER BY date DESC, id DESC
        """

        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            rows = [dict(row) for row in cursor.fetchall()]

        total = round(sum(r["amount"] for r in rows), 2)
        result: Dict[str, Any] = {
            "status": "success",
            "start_date": start_date,
            "end_date": end_date,
            "category": category or "全部",
            "count": len(rows),
            "total_amount": total,
            "records": rows,
        }
        if kw:
            result["keyword"] = kw
        return json.dumps(result, ensure_ascii=False)
    except ValueError:
        return _error("日期格式錯誤，必須為 YYYY-MM-DD")
    except Exception as e:
        return _error(f"查詢失敗: {str(e)}")


def diagnose_budget_status(month: str, category: str) -> str:
    """工具 5：計算預算使用率、燈號、Top 3 高額消費、日均額度與跨類別預算調撥建議。"""
    try:
        dt = datetime.strptime(month, "%Y-%m")
        year, mon = dt.year, dt.month
        if category != "全部" and category not in VALID_CATEGORY_SET:
            return _error(f"無效類別 '{category}'，僅支援：{list(VALID_CATEGORIES)} 或 全部")

        days_left = _calc_days_left(year, mon)

        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT category, monthly_limit FROM budgets")
            budget_map = {r["category"]: float(r["monthly_limit"]) for r in cursor.fetchall()}

            cursor.execute(
                """
                SELECT item, amount, date, category
                FROM expenses
                WHERE strftime('%Y-%m', date) = ?
                ORDER BY amount DESC
                """,
                (month,),
            )
            all_expenses = [dict(r) for r in cursor.fetchall()]

        if category == "全部":
            total_limit = round(sum(budget_map.values()), 2)
            total_spent = round(sum(e["amount"] for e in all_expenses), 2)
            total_rate = (total_spent / total_limit * 100.0) if total_limit > 0 else 0.0
            total_remain = round(total_limit - total_spent, 2)
            total_daily = round(max(0.0, total_remain) / days_left, 1)

            breakdown = []
            for cat in VALID_CATEGORIES:
                c_limit = budget_map.get(cat, 0.0)
                c_spent = round(sum(e["amount"] for e in all_expenses if e["category"] == cat), 2)
                c_rate = (c_spent / c_limit * 100.0) if c_limit > 0 else 0.0
                breakdown.append(
                    {
                        "category": cat,
                        "limit": c_limit,
                        "spent": c_spent,
                        "usage_rate": f"{c_rate:.1f}%",
                        "alert_status": _compute_light(c_rate),
                        "remain": round(c_limit - c_spent, 2),
                    }
                )

            return json.dumps(
                {
                    "status": "success",
                    "month": month,
                    "category": "全部",
                    "limit": total_limit,
                    "spent": total_spent,
                    "usage_rate": f"{total_rate:.1f}%",
                    "alert_status": _compute_light(total_rate),
                    "remain": total_remain,
                    "days_left": days_left,
                    "daily_allowance": total_daily,
                    "top3_expenses": all_expenses[:3],
                    "category_breakdown": breakdown,
                },
                ensure_ascii=False,
            )

        if category not in budget_map:
            return _error(f"尚未設定 {category} 預算")
        limit = budget_map[category]
        expenses = [e for e in all_expenses if e["category"] == category]
        spent = round(sum(e["amount"] for e in expenses), 2)
        rate = (spent / limit * 100.0) if limit > 0 else 0.0
        remain = round(limit - spent, 2)
        light = _compute_light(rate)
        daily_allowance = round(max(0.0, remain) / days_left, 1)
        top3 = [{"item": e["item"], "amount": e["amount"], "date": e["date"]} for e in expenses[:3]]

        reallocation_suggestions: List[Dict[str, Any]] = []
        if rate >= 80.0:
            needed = round(abs(remain) + 500, 0) if remain < 0 else round(spent - limit * 0.75, 0)
            candidates = []
            for other_cat in VALID_CATEGORIES:
                if other_cat == category:
                    continue
                o_limit = budget_map.get(other_cat, 0.0)
                o_spent = sum(e["amount"] for e in all_expenses if e["category"] == other_cat)
                o_rate = (o_spent / o_limit * 100.0) if o_limit > 0 else 100.0
                safe_surplus = round(o_limit * 0.8 - o_spent, 0)
                if o_rate < 60.0 and safe_surplus >= 200:
                    candidates.append((other_cat, safe_surplus))
            candidates.sort(key=lambda x: x[1], reverse=True)
            for other_cat, surplus in candidates[:2]:
                transfer = int(min(surplus, max(300, needed)))
                reallocation_suggestions.append(
                    {
                        "from_category": other_cat,
                        "suggested_transfer": transfer,
                        "source_safe_surplus": int(surplus),
                    }
                )

        return json.dumps(
            {
                "status": "success",
                "month": month,
                "category": category,
                "limit": limit,
                "spent": spent,
                "usage_rate": f"{rate:.1f}%",
                "alert_status": light,
                "remain": remain,
                "days_left": days_left,
                "daily_allowance": daily_allowance,
                "top3_expenses": top3,
                "reallocation_suggestions": reallocation_suggestions,
            },
            ensure_ascii=False,
        )
    except ValueError:
        return _error("月份格式錯誤，必須為 YYYY-MM")
    except Exception as e:
        return _error(f"診斷運算錯誤: {str(e)}")


def analyze_spending_trends(month: str) -> str:
    """工具 6：比較指定月份與上個月的消費趨勢（MoM 增減幅、各類別變化與最大佔比）。"""
    try:
        datetime.strptime(month, "%Y-%m")
        prev = _prev_month(month)

        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT category, SUM(amount) AS total, COUNT(*) AS cnt FROM expenses WHERE strftime('%Y-%m', date) = ? GROUP BY category",
                (month,),
            )
            curr_map = {r["category"]: {"total": round(float(r["total"]), 2), "count": r["cnt"]} for r in cursor.fetchall()}

            cursor.execute(
                "SELECT category, SUM(amount) AS total FROM expenses WHERE strftime('%Y-%m', date) = ? GROUP BY category",
                (prev,),
            )
            prev_map = {r["category"]: round(float(r["total"]), 2) for r in cursor.fetchall()}

        curr_total = round(sum(v["total"] for v in curr_map.values()), 2)
        prev_total = round(sum(prev_map.values()), 2)
        diff = round(curr_total - prev_total, 2)
        mom_rate = f"{(diff / prev_total * 100.0):+.1f}%" if prev_total > 0 else "上月無紀錄"

        category_trends = []
        for cat in VALID_CATEGORIES:
            c_val = curr_map.get(cat, {}).get("total", 0.0)
            p_val = prev_map.get(cat, 0.0)
            if c_val > 0 or p_val > 0:
                share = f"{(c_val / curr_total * 100.0):.1f}%" if curr_total > 0 else "0.0%"
                category_trends.append(
                    {
                        "category": cat,
                        "current_month_spent": c_val,
                        "prev_month_spent": p_val,
                        "change_amount": round(c_val - p_val, 2),
                        "share_of_total": share,
                    }
                )
        category_trends.sort(key=lambda x: x["current_month_spent"], reverse=True)
        top_cat = category_trends[0]["category"] if category_trends else "無"

        return json.dumps(
            {
                "status": "success",
                "month": month,
                "prev_month": prev,
                "current_total": curr_total,
                "prev_total": prev_total,
                "mom_diff": diff,
                "mom_growth_rate": mom_rate,
                "top_spending_category": top_cat,
                "category_trends": category_trends,
            },
            ensure_ascii=False,
        )
    except ValueError:
        return _error("月份格式錯誤，必須為 YYYY-MM")
    except Exception as e:
        return _error(f"趨勢分析錯誤: {str(e)}")


def set_category_budget(category: str, monthly_limit: float) -> str:
    """工具 7：設定或更新指定類別的每月預算上限。"""
    try:
        if category not in VALID_CATEGORY_SET:
            return _error(f"無效類別 '{category}'，僅支援：{list(VALID_CATEGORIES)}")
        limit_val = round(float(monthly_limit), 2)
        if limit_val <= 0:
            return _error("預算上限必須大於 0")

        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO budgets (category, monthly_limit) VALUES (?, ?)
                ON CONFLICT(category) DO UPDATE SET monthly_limit = excluded.monthly_limit
                """,
                (category, limit_val),
            )
            conn.commit()

        return json.dumps(
            {"status": "success", "category": category, "new_monthly_limit": limit_val},
            ensure_ascii=False,
        )
    except ValueError:
        return _error("預算上限必須為有效正數")
    except Exception as e:
        return _error(f"預算設定失敗: {str(e)}")


TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "record_expense",
            "description": "將單筆消費紀錄寫入資料庫並回傳最新預算水位。若一句話有多筆消費請拆分為多次呼叫。",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "消費日期 YYYY-MM-DD"},
                    "item": {"type": "string", "description": "消費品項名稱"},
                    "amount": {"type": "number", "description": "消費金額（正數）"},
                    "category": {"type": "string", "enum": list(VALID_CATEGORIES), "description": "消費分類"},
                },
                "required": ["date", "item", "amount", "category"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_expense",
            "description": "依據交易編號 (expense_id) 修改既有消費紀錄的金額、品項、類別或日期。",
            "parameters": {
                "type": "object",
                "properties": {
                    "expense_id": {"type": "integer", "description": "要修改的消費紀錄編號 ID"},
                    "item": {"type": "string", "description": "新的品項名稱（選填）"},
                    "amount": {"type": "number", "description": "新的金額（選填，大於0）"},
                    "category": {"type": "string", "enum": list(VALID_CATEGORIES), "description": "新的分類（選填）"},
                    "date": {"type": "string", "description": "新的日期 YYYY-MM-DD（選填）"},
                },
                "required": ["expense_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_expense",
            "description": "依據交易編號 (expense_id) 刪除單筆誤記的消費紀錄（僅限單筆）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "expense_id": {"type": "integer", "description": "要刪除的單筆消費紀錄編號 ID"},
                },
                "required": ["expense_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_expenses",
            "description": "依日期區間、類別與品項關鍵字查詢歷史消費明細、筆數與總金額。",
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": {"type": "string", "description": "起始日期 YYYY-MM-DD"},
                    "end_date": {"type": "string", "description": "結束日期 YYYY-MM-DD"},
                    "category": {"type": "string", "enum": list(VALID_CATEGORIES) + ["全部"], "description": "篩選類別（選填）"},
                    "keyword": {"type": "string", "description": "品項名稱模糊搜尋關鍵字，例如「咖啡」、「星巴克」、「計程車」（選填）"},
                },
                "required": ["start_date", "end_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "diagnose_budget_status",
            "description": "計算特定月份與類別（或「全部」）的預算使用率、預警燈號、Top 3 高額消費、日均額度與跨類別預算調撥建議。",
            "parameters": {
                "type": "object",
                "properties": {
                    "month": {"type": "string", "description": "查詢月份 YYYY-MM"},
                    "category": {"type": "string", "enum": list(VALID_CATEGORIES) + ["全部"], "description": "預算類別或全部"},
                },
                "required": ["month", "category"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_spending_trends",
            "description": "分析指定月份與上個月的消費趨勢變化（月增減率 MoM、各類別佔比與最大花費來源）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "month": {"type": "string", "description": "分析月份 YYYY-MM"},
                },
                "required": ["month"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_category_budget",
            "description": "設定或更新指定類別的每月預算上限。",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {"type": "string", "enum": list(VALID_CATEGORIES), "description": "預算類別"},
                    "monthly_limit": {"type": "number", "description": "每月預算上限（正數）"},
                },
                "required": ["category", "monthly_limit"],
            },
        },
    },
]

TOOL_DISPATCHER = {
    "record_expense": record_expense,
    "update_expense": update_expense,
    "delete_expense": delete_expense,
    "query_expenses": query_expenses,
    "diagnose_budget_status": diagnose_budget_status,
    "analyze_spending_trends": analyze_spending_trends,
    "set_category_budget": set_category_budget,
}