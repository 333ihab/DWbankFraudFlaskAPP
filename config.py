"""Application configuration loaded from environment variables (.env)."""
import os

from dotenv import load_dotenv

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))


def _bool(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


class Config:
    # Flask
    SECRET_KEY = os.getenv("SECRET_KEY", "dev-only-change-me")
    DEBUG = _bool("FLASK_DEBUG", False)
    APP_NAME = os.getenv("APP_NAME", "Bank Fraud Intelligence Portal")

    # SQL Server
    DB_DRIVER = os.getenv("DB_DRIVER", "ODBC Driver 17 for SQL Server")
    DB_SERVER = os.getenv("DB_SERVER", "localhost")
    DB_NAME = os.getenv("DB_NAME", "BankFraudDW")
    DB_TRUSTED_CONNECTION = _bool("DB_TRUSTED_CONNECTION", True)
    DB_USER = os.getenv("DB_USER", "")
    DB_PASSWORD = os.getenv("DB_PASSWORD", "")
    DB_ENCRYPT = _bool("DB_ENCRYPT", False)
    DB_TRUST_SERVER_CERTIFICATE = _bool("DB_TRUST_SERVER_CERTIFICATE", True)
    DB_TIMEOUT = int(os.getenv("DB_TIMEOUT", "5"))               # connect timeout (s)
    DB_QUERY_TIMEOUT = int(os.getenv("DB_QUERY_TIMEOUT", "60"))  # per-query timeout (s)
