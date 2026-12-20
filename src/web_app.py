import asyncio
import csv
import io
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Dict

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

try:
    from src.database import init_db, get_connection
    from src.tools import diagnose_budget_status, VALID_CATEGORIES
    from src.agent import ExpenseReActAgent
    from src.stt import LocalWhisperSTT
except ImportError:
    from database import init_db, get_connection
    from tools import diagnose_budget_status, VALID_CATEGORIES
    from agent import ExpenseReActAgent
    from stt import LocalWhisperSTT

load_dotenv()

agent_lock = asyncio.Lock()
agent: ExpenseReActAgent
stt_engine: LocalWhisperSTT


@asynccontextmanager
async def lifespan(app: FastAPI):
    global agent, stt_engine
    init_db()
    agent = ExpenseReActAgent(max_steps=5, enable_guardrails=True, enable_reflection=True)
    stt_engine = LocalWhisperSTT()
    yield


app = FastAPI(title="個人記帳與預算超支診斷智慧代理系統", lifespan=lifespan)

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")


class ChatRequest(BaseModel):
    message: str


def _build_dashboard_data(month: str) -> Dict[str, Any]:
    overview = json.loads(diagnose_budget_status(month, "全部"))
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, date, item, amount, category
            FROM expenses
            WHERE strftime('%Y-%m', date) = ?
            ORDER BY date DESC, id DESC
            LIMIT 15
            """,
            (month,),
        )
        recent = [dict(r) for r in cursor.fetchall()]

    return {
        "month": month,
        "model": agent.model,
        "whisper_model": stt_engine.model_size,
        "overview": overview,
        "recent_expenses": recent,
        "categories": list(VALID_CATEGORIES),
    }


@app.get("/")
async def serve_index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/dashboard")
async def get_dashboard(month: str = ""):
    target_month = month or datetime.now().strftime("%Y-%m")
    return await run_in_threadpool(_build_dashboard_data, target_month)


@app.post("/api/chat")
async def chat_endpoint(req: ChatRequest):
    text = req.message.strip()
    if not text:
        raise HTTPException(status_code=400, detail="輸入內容不可為空")
    async with agent_lock:
        result = await run_in_threadpool(agent.run_with_metrics, text, False)
        dashboard = await run_in_threadpool(_build_dashboard_data, datetime.now().strftime("%Y-%m"))
    return {"agent": result, "dashboard": dashboard}


@app.post("/api/voice")
async def voice_endpoint(
    audio: UploadFile = File(...),
    auto_send: bool = Form(True),
):
    audio_bytes = await audio.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="未收到有效音訊資料")

    stt_res = await run_in_threadpool(
        stt_engine.transcribe_bytes, audio_bytes, audio.filename or "voice.webm"
    )
    if stt_res.get("status") != "success" or not stt_res.get("text"):
        return {
            "stt": stt_res,
            "agent": None,
            "dashboard": await run_in_threadpool(_build_dashboard_data, datetime.now().strftime("%Y-%m")),
        }

    agent_res = None
    if auto_send:
        async with agent_lock:
            agent_res = await run_in_threadpool(agent.run_with_metrics, stt_res["text"], False)

    dashboard = await run_in_threadpool(_build_dashboard_data, datetime.now().strftime("%Y-%m"))
    return {"stt": stt_res, "agent": agent_res, "dashboard": dashboard}


@app.post("/api/reset-session")
async def reset_session():
    async with agent_lock:
        agent.reset_session()
    return {"status": "ok", "message": "已清除短期對話記憶（資料庫帳目保留）"}


@app.get("/api/export-csv")
async def export_csv():
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, date, item, amount, category FROM expenses ORDER BY date DESC, id DESC")
        rows = cursor.fetchall()

    output = io.StringIO()
    output.write("\ufeff")  # UTF-8 BOM 確保 Windows Excel 開啟不亂碼
    writer = csv.writer(output)
    writer.writerow(["ID", "日期", "品項", "金額", "類別"])
    for r in rows:
        writer.writerow([r["id"], r["date"], r["item"], r["amount"], r["category"]])

    output.seek(0)
    filename = f"expenses_{datetime.now().strftime('%Y%m%d')}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )