from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _as_bool(val: str | None, default: bool = False) -> bool:
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    host: str = os.getenv("HOST", "0.0.0.0")
    port: int = int(os.getenv("PORT", "8765"))

    robot_id: str = os.getenv("YUNZHIJIA_ROBOT_ID", "").strip()
    secret: str = os.getenv("YUNZHIJIA_SECRET", "test-secret").strip()
    verify_sign: bool = _as_bool(os.getenv("YUNZHIJIA_VERIFY_SIGN"), False)
    webhook_url: str = os.getenv("YUNZHIJIA_WEBHOOK_URL", "").strip()
    ws_enabled: bool = _as_bool(os.getenv("YUNZHIJIA_WS_ENABLED"), True)
    eid: str = os.getenv("YUNZHIJIA_EID", "").strip()
    meeting_secret: str = os.getenv("YUNZHIJIA_MEETING_SECRET", "").strip()
    meeting_base_url: str = os.getenv("YUNZHIJIA_MEETING_BASE_URL", "https://www.yunzhijia.com").strip().rstrip("/")

    llm_base_url: str = os.getenv("LLM_BASE_URL", "").strip().rstrip("/")
    llm_api_key: str = os.getenv("LLM_API_KEY", "").strip()
    llm_model: str = os.getenv("LLM_MODEL", "").strip()
    llm_timeout: float = float(os.getenv("LLM_TIMEOUT", "45"))

    kb_root: Path = Path(os.getenv("KB_ROOT", r"D:\工作笔记\智慧记业务架构"))
    kb_engine_db: Path = Path(
        os.getenv("KB_ENGINE_DB", r"D:\工作笔记\智慧记业务架构\_index\kb_engine.db")
    )
    bot_db_path: Path = Path(os.getenv("BOT_DB_PATH", str(BASE_DIR / "data" / "bot.db")))

    daily_remind_times: tuple[str, ...] = tuple(
        t.strip()
        for t in os.getenv("DAILY_REMIND_TIMES", "09:30,17:30").split(",")
        if t.strip()
    )


settings = Settings()
