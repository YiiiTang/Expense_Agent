import os
import sqlite3


def get_db_path() -> str:
    """動態取得資料庫路徑，支援環境變數切換與容器/本機自動適配"""
    env_path = os.getenv("DB_PATH")
    if env_path:
        return env_path

    in_container = os.path.exists("/run/.containerenv") or os.path.exists("/.dockerenv")
    if in_container:
        return "/app/data/finance.db"

    # Windows/Mac 本機執行時，預設存入專案根目錄下的 data/finance.db
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(project_root, "data", "finance.db")


def get_connection() -> sqlite3.Connection:
    db_path = get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """初始化 expenses 與 budgets 資料表"""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                item TEXT NOT NULL,
                amount REAL NOT NULL,
                category TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS budgets (
                category TEXT PRIMARY KEY,
                monthly_limit REAL NOT NULL
            )
        """)
        default_budgets = [
            ("餐飲", 6000.0),
            ("交通", 2000.0),
            ("娛樂", 3000.0),
            ("學習", 2000.0),
            ("生活", 3000.0),
            ("其他", 2000.0),
        ]
        cursor.executemany(
            "INSERT OR IGNORE INTO budgets (category, monthly_limit) VALUES (?, ?)",
            default_budgets,
        )
        conn.commit()