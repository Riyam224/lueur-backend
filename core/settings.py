import sys
import os
from pathlib import Path
import dj_database_url
import sentry_sdk
from sentry_sdk.integrations.django import DjangoIntegration
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get("SECRET_KEY", "fallback-local-dev-key")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
FIREBASE_CREDENTIALS_PATH = os.environ.get("FIREBASE_CREDENTIALS_PATH", "")
DEBUG = os.environ.get("DEBUG", "False") == "True"
ALLOWED_HOSTS = [
    "web-production-f8628.up.railway.app",
    "127.0.0.1",
    ".railway.app",
]

CORS_ALLOWED_ORIGINS = [
    "https://web-production-f8628.up.railway.app",
]
CORS_ALLOW_CREDENTIALS = True

CSRF_TRUSTED_ORIGINS = [
    "https://web-production-f8628.up.railway.app",
]

AUTH_USER_MODEL = "accounts.User"

# DatabaseCache, not LocMemCache: LocMemCache is per-process, so with multiple
# gunicorn workers (Procfile: --workers 2) the Groq budget guard's counters
# (therapist/groq_budget_guard.py) would be split across workers instead of
# shared, roughly doubling the real ceiling it thinks it's enforcing.
# DatabaseCache uses the existing Postgres instance already provisioned on
# Railway, so no new service is needed.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.db.DatabaseCache",
        "LOCATION": "django_cache_table",
        # The default of 300 culls rows in key order once exceeded, which
        # would delete the Groq budget counters as weekly letters pile up.
        # Expired rows are removed first, so live rows stay far below this.
        "OPTIONS": {"MAX_ENTRIES": 10_000},
    }
}

INSTALLED_APPS = [
    "jazzmin",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "corsheaders",
    "rest_framework",
    "drf_spectacular",
    "therapist",
    "accounts",
]

JAZZMIN_SETTINGS = {
    "site_title": "Lueur Admin",
    "site_header": "Lueur Admin",
    "site_brand": "Lueur Admin",
    "welcome_sign": "Welcome to the Lueur Admin dashboard",
    "copyright": "Lueur",
    "custom_css": "admin/css/lueur-admin.css",
    "icons": {
        "auth": "fas fa-user-shield",
        "auth.Group": "fas fa-users",
        "accounts": "fas fa-user-circle",
        "accounts.User": "fas fa-user",
        "therapist": "fas fa-book-open",
        "therapist.JournalEntry": "fas fa-comment-dots",
    },
}
JAZZMIN_UI_TWEAKS = {
    # "united" is the closest built-in Bootswatch match to Tangerine Glow
    # (--bs-primary: #e95420, an Ubuntu-orange) — flatly's primary was blue/navy (#2c3e50).
    "theme": "united",
    "sidebar": "sidebar-dark-primary",
    "navbar": "navbar-white navbar-light",
    # Locks the admin to light mode permanently — no dark/auto toggle, no
    # following the visitor's OS light/dark preference.
    "default_theme_mode": "light",
}

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "core.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

WSGI_APPLICATION = "core.wsgi.application"

DATABASES = {
    "default": dj_database_url.config(
        default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}",
        conn_max_age=600,
    )
}

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "core.storage.LenientManifestStaticFilesStorage",
    },
}

REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
        "rest_framework.renderers.BrowsableAPIRenderer",
    ],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "core.firebase_auth.FirebaseAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.UserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "user": "60/minute",
        "ai_generate": "20/minute",
        "luna_chat": "20/min",
        "delete_all": "5/minute",
    },
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
}


SPECTACULAR_SETTINGS = {
    "TITLE": "Lueur API",
    "DESCRIPTION": """
## Welcome to the Lueur API 🌱

Lueur is an AI companion app featuring Luna, who responds to your mood check-ins and journal entries, using a growing
plant metaphor to encourage daily check-ins. This API handles user accounts and
AI-powered mood journaling.

### Features
- 🌸 Firebase-authenticated user accounts
- 💬 AI-powered empathetic responses from Luna (Groq openai/gpt-oss-20b)
- 📔 Mood journal with history tracking
- 😔 Emoji-based mood selection
- 📝 Weekly personalized letters from Luna

### Authentication
All endpoints require a valid **Firebase ID token** in the `Authorization: Bearer <token>`
header. See the FirebaseAuth scheme below.
    """,
    "VERSION": "1.0.0",
    "CONTACT": {
        "name": "Riyam",
        "email": "riyam.thekluge@gmail.com",
    },
    "LICENSE": {"name": "MIT"},
    "SERVE_INCLUDE_SCHEMA": False,
    "TAGS": [
        {
            "name": "Companion",
            "description": "AI mood journal endpoints (Luna)",
        },
        {
            "name": "Accounts",
            "description": "Firebase-authenticated account management endpoints",
        },
    ],
}

TESTING = "test" in sys.argv

if not DEBUG and not TESTING:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True


SENTRY_DSN = os.environ.get("SENTRY_DSN", "")
SENTRY_ENVIRONMENT = os.environ.get("SENTRY_ENVIRONMENT", "development")

# Journal entries and Luna chat content must never leave the server into
# Sentry, so any of these keys (however nested) get redacted from request
# body data before an event is sent. Keys must match this API's actual
# field/variable names (see therapist/serializers.py, therapist/ai_model.py).
_SENTRY_REDACT_FIELDS = {
    "thoughts",
    "content",
    "ai_reply",
    "transcript",
    "memory_summary",
    "reported_text",
    "user_message",
    "comment",
}


def _sentry_redact(value):
    if isinstance(value, dict):
        return {
            k: "[REDACTED]" if isinstance(k, str) and k.lower() in _SENTRY_REDACT_FIELDS
            else _sentry_redact(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_sentry_redact(item) for item in value]
    return value


def _sentry_before_send(event, hint):
    request_info = event.get("request")
    if isinstance(request_info, dict) and "data" in request_info:
        request_info["data"] = _sentry_redact(request_info["data"])
    return event


if SENTRY_DSN and not TESTING:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[DjangoIntegration()],
        traces_sample_rate=0.1,
        send_default_pii=False,
        # Python (unlike Dart) captures local variable values in stack
        # frames by default, which would bypass before_send's key-based
        # redaction entirely (it only scrubs event["request"]["data"]).
        # Disabling this closes that channel site-wide.
        include_local_variables=False,
        environment=SENTRY_ENVIRONMENT,
        before_send=_sentry_before_send,
    )
