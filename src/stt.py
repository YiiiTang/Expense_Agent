import os
import tempfile
import time
from typing import Dict, Any, Optional

from faster_whisper import WhisperModel


class LocalWhisperSTT:
    """100% 本地離線語音辨識（基於 faster-whisper CTranslate2）"""

    def __init__(self) -> None:
        self.model_size = os.getenv("WHISPER_MODEL", "small")
        self.device = os.getenv("WHISPER_DEVICE", "cpu")
        self.compute_type = os.getenv("WHISPER_COMPUTE_TYPE", "int8")
        self.cache_dir = self._resolve_cache_dir()
        self._model: Optional[WhisperModel] = None

    @staticmethod
    def _resolve_cache_dir() -> str:
        env_dir = os.getenv("WHISPER_CACHE_DIR")
        if env_dir:
            return env_dir
        in_container = os.path.exists("/run/.containerenv") or os.path.exists("/.dockerenv")
        if in_container:
            return "/app/models"
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return os.path.join(project_root, "models")

    def _get_model(self) -> WhisperModel:
        if self._model is None:
            os.makedirs(self.cache_dir, exist_ok=True)
            self._model = WhisperModel(
                self.model_size,
                device=self.device,
                compute_type=self.compute_type,
                download_root=self.cache_dir,
            )
        return self._model

    def transcribe_bytes(self, audio_bytes: bytes, filename: str = "voice.webm") -> Dict[str, Any]:
        """將瀏覽器錄製的音訊位元組轉為繁體中文文字。"""
        start = time.perf_counter()
        suffix = os.path.splitext(filename)[1] or ".webm"
        temp_path = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                tmp.write(audio_bytes)
                temp_path = tmp.name

            model = self._get_model()
            segments, info = model.transcribe(
                temp_path,
                language="zh",
                beam_size=5,
                vad_filter=False,
                initial_prompt=(
                    "以下是繁體中文的個人記帳與預算查詢對話，"
                    "常見詞彙包含：餐飲、交通、娛樂、學習、生活、其他、預算、超支、元、塊。"
                ),
            )
            text = "".join(seg.text for seg in segments).strip()
            latency = round(time.perf_counter() - start, 3)
            return {
                "status": "success",
                "text": text,
                "language": info.language,
                "stt_latency": latency,
                "model": f"faster-whisper-{self.model_size}",
            }
        except Exception as e:
            return {
                "status": "error",
                "text": "",
                "message": f"本地語音辨識失敗：{str(e)}",
                "stt_latency": round(time.perf_counter() - start, 3),
            }
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass