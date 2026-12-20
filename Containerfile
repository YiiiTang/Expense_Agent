FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    DB_PATH=/app/data/finance.db \
    TRACE_LOG_PATH=/app/logs/trace.jsonl \
    WHISPER_CACHE_DIR=/app/models

WORKDIR /app

# 安裝 ffmpeg 以支援瀏覽器 webm/ogg/mp4 等各式錄音格式解碼
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
COPY tests/ ./tests/

RUN mkdir -p /app/data /app/logs /app/models /app/documents

EXPOSE 8000

CMD ["uvicorn", "src.web_app:app", "--host", "0.0.0.0", "--port", "8000"]