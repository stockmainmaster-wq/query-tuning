import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
GITHUB_REPO = os.getenv("GITHUB_REPO", "").strip()  # "owner/query-tuning"
GITHUB_BRANCH = os.getenv("GITHUB_BRANCH", "main").strip()
GITHUB_DATA_PATH = "data"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"

_raw_fallbacks = os.getenv("GEMINI_FALLBACK_MODELS", "gemini-3.5-flash-lite")
GEMINI_FALLBACK_MODELS = [
    m.strip() for m in _raw_fallbacks.split(",") if m.strip() and m.strip() != GEMINI_MODEL
]
