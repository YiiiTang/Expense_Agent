import os
import sqlite3
from typing import List, Tuple

DEFAULT_BUDGETS: List[Tuple[str, float]] = [
    ("餐飲", 6000.0),
    ("交通", 2000.0),
    ("娛樂", 3000.0),
    ("學習", 2000.0),
    ("生活", 3000.0),
    ("其他", 2000.0),
]


def get_db_path() -> str:
    """動態取得資料庫路徑，支援環境變數切換與 Podman/Docker 容器及本機自動適配。"""
    env_path = os.getenv("DB_PATH")
    if env_path:
        return env_path

    in_container = os.path.exists("/run/.containerenv") or os.path.exists("/.dockerenv")
    if in_container:
        return "/app/data/finance.db"

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(project_root, "data", "finance.db")


def get_connection() -> sqlite3.Connection:
    """建立 SQLite 連線，啟用 WAL 模式與逾時等待以降低併發鎖定風險。"""
    db_path = get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=15000;")
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """初始化 expenses 與 budgets 資料表、常用索引及預設月度預算。"""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                item TEXT NOT NULL,
                amount REAL NOT NULL,
                category TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS budgets (
                category TEXT PRIMARY KEY,
                monthly_limit REAL NOT NULL
            )
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_expenses_date ON expenses (date)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses (category)"
        )
        cursor.executemany(
            "INSERT OR IGNORE INTO budgets (category, monthly_limit) VALUES (?, ?)",
            DEFAULT_BUDGETS,
        )
        conn.commit()


def reset_db() -> None:
    """清空帳目並恢復預設預算（供自動化評測與開發重置使用，不暴露給 LLM Tool）。"""
    init_db()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM expenses")
        cursor.execute("DELETE FROM sqlite_sequence WHERE name='expenses'")
        cursor.execute("DELETE FROM budgets")
        cursor.executemany(
            "INSERT INTO budgets (category, monthly_limit) VALUES (?, ?)",
            DEFAULT_BUDGETS,
        )
        conn.commit()