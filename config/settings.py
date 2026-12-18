"""Django settings for the local prototype.

Local demonstration settings: DEBUG, no Redis. The database backend is chosen
by environment: SQLite by default (host tests and the plain venv launch) and
PostgreSQL when ``DB_ENGINE=postgres`` or ``POSTGRES_HOST`` is set (Docker
Compose variant 2). Secrets and integration addresses may be overridden
through environment variables; defaults are suitable for a local demo only.
"""
from pathlib import Path
import os

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "да")


# --- Core -----------------------------------------------------------------
SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY",
    "django-insecure-local-demo-only-change-me-0a1b2c3d4e5f6g7h8i9j",
)

DEBUG = _env_bool("DJANGO_DEBUG", True)

_default_hosts = "127.0.0.1,localhost,[::1],testserver"
ALLOWED_HOSTS = [
    host.strip()
    for host in os.environ.get("DJANGO_ALLOWED_HOSTS", _default_hosts).split(",")
    if host.strip()
]

CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",")
    if origin.strip()
]

# --- Applications ---------------------------------------------------------
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "accounts.apps.AccountsConfig",
    "works.apps.WorksConfig",
    "matching.apps.MatchingConfig",
    "reports.apps.ReportsConfig",
    "integration.apps.IntegrationConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "config.middleware.ApiGuest401Middleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "accounts.context_processors.role_info",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# --- Database -------------------------------------------------------------
# Two backends, selected by environment variables only:
#   * default (host tests, plain venv launch): SQLite file at SQLITE_DB_PATH or
#     BASE_DIR/db.sqlite3 -- behaviour unchanged, no PostgreSQL needed;
#   * Docker Compose variant 2: PostgreSQL when DB_ENGINE=postgres (or
#     postgresql) OR POSTGRES_HOST is set; NAME/USER/PASSWORD/HOST/PORT come
#     from POSTGRES_* variables (see docker-compose.yml). psycopg[binary] is
#     installed in the Docker image; the host .venv does not need it.
_db_engine = (os.environ.get("DB_ENGINE") or "").strip().lower()
_postgres_host = (os.environ.get("POSTGRES_HOST") or "").strip()
_use_postgres = _db_engine in ("postgres", "postgresql") or bool(_postgres_host)

if _use_postgres:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.environ.get("POSTGRES_DB", "ap_system"),
            "USER": os.environ.get("POSTGRES_USER", "ap_system"),
            "PASSWORD": os.environ.get("POSTGRES_PASSWORD", "ap_system_demo"),
            "HOST": _postgres_host or "db",
            "PORT": os.environ.get("POSTGRES_PORT", "5432"),
        }
    }
else:
    _db_path = os.environ.get("SQLITE_DB_PATH")
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": Path(_db_path).resolve() if _db_path else BASE_DIR / "db.sqlite3",
            "OPTIONS": {"timeout": 20},
        }
    }

# --- Authentication -------------------------------------------------------
AUTH_USER_MODEL = "accounts.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/works/"
LOGOUT_REDIRECT_URL = "/login/"

# --- Internationalization / time ------------------------------------------
LANGUAGE_CODE = "ru"
TIME_ZONE = "Europe/Samara"
USE_I18N = True
USE_TZ = True  # store UTC in the database, render in Europe/Samara

# --- Static and media -----------------------------------------------------
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

MEDIA_URL = "/media/"
# Local default stays BASE_DIR / "media"; containers point this at a mounted
# volume (e.g. MEDIA_ROOT=/data/media in docker-compose.yml).
_media_root = (os.environ.get("MEDIA_ROOT") or "").strip()
MEDIA_ROOT = Path(_media_root).expanduser() if _media_root else BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Prototype integration configuration ----------------------------------
# Address of the university mock IS; the integration app reads these.
MOCK_IS_URL = os.environ.get("MOCK_IS_URL", "http://127.0.0.1:8090/api/results")
MOCK_IS_TIMEOUT = float(os.environ.get("MOCK_IS_TIMEOUT", "3"))

# Convenience flags exposed to application code (seed_demo reads env itself).
DEMO = _env_bool("DEMO", False)
