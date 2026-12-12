import os

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://wallet:wallet@localhost:5432/wallet")
DB_POOL_MIN = int(os.environ.get("DB_POOL_MIN", "5"))
DB_POOL_MAX = int(os.environ.get("DB_POOL_MAX", "40"))
# Seconds a request waits for a pooled connection before answering 503 SERVICE_BUSY.
DB_ACQUIRE_TIMEOUT = float(os.environ.get("DB_ACQUIRE_TIMEOUT", "5"))
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "dev-admin-token")
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "mock")  # mock | anthropic
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5")
# Nightly job time, in Asia/Kolkata.
RECON_DAILY_AT = os.environ.get("RECON_DAILY_AT", "02:00")
LOCAL_TZ = "Asia/Kolkata"
