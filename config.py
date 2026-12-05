import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen-plus")

DB_PATH = str((BASE_DIR / os.getenv("DB_PATH", "./data/sample_ecommerce.sqlite")).resolve())
WORKSPACE_DIR = str((BASE_DIR / os.getenv("WORKSPACE_DIR", "./workspace")).resolve())
CHECKPOINT_DB = str((BASE_DIR / os.getenv("CHECKPOINT_DB", "./checkpoints.sqlite")).resolve())

SANDBOX_IMAGE = os.getenv("SANDBOX_IMAGE", "data-agent-sandbox:latest")
SANDBOX_TIMEOUT = int(os.getenv("SANDBOX_TIMEOUT", "15"))
SANDBOX_MEM_LIMIT = os.getenv("SANDBOX_MEM_LIMIT", "512m")

MAX_RETRIES = int(os.getenv("MAX_RETRIES", "3"))
ENABLE_HITL = os.getenv("ENABLE_HITL", "false").lower() == "true"

os.makedirs(WORKSPACE_DIR, exist_ok=True)
