import os

from lando.main.logging import MozLogFormatter
from lando.settings import *  # noqa: F403

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "OPTIONS": {"MAX_ENTRIES": 10000},
    },
    "db": {
        "BACKEND": "django.core.cache.backends.db.DatabaseCache",
        "LOCATION": "lando_db_cache",
    },
}

STORAGES = {
    "staticfiles": {
        "BACKEND": "lando.main.support.CachedGoogleCloudStorage",
    },
}

# If missing, we default to  `STATIC_URL`, from the `from settings import *`.
# This allows the code to run in a local environment configured to simulate a remote
# environment.
STATIC_URL = os.getenv("STATIC_URL", STATIC_URL)  # noqa: F405
GS_BUCKET_NAME = os.getenv("GS_BUCKET_NAME")
GS_PROJECT_ID = os.getenv("GS_PROJECT_ID")
GS_QUERYSTRING_AUTH = False

COMPRESS_CACHE_BACKEND = "db"
COMPRESS_URL = STATIC_URL
COMPRESS_STORAGE = "lando.main.support.CachedGoogleCloudStorage"
COMPRESS_OFFLINE = True
COMPRESS_OFFLINE_MANIFEST_STORAGE = COMPRESS_STORAGE
SENTRY_DSN = os.getenv("SENTRY_DSN")

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOGGING = {
    "version": 1,
    "formatters": {"mozlog": {"()": MozLogFormatter, "mozlog_logger": "lando"}},
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "mozlog",
        },
        "null": {"class": "logging.NullHandler"},
    },
    "loggers": {
        "celery": {"level": LOG_LEVEL, "handlers": ["console"]},
        "django": {"level": LOG_LEVEL, "handlers": ["console"]},
        "lando": {"level": LOG_LEVEL, "handlers": ["console"]},
        # TODO: for below, see bug 1887030.
        "request.summary": {"level": LOG_LEVEL, "handlers": ["console"]},
    },
    "root": {"handlers": ["null"]},
    "disable_existing_loggers": True,
}

EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = os.getenv("EMAIL_HOST")
EMAIL_PORT = os.getenv("EMAIL_PORT")
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD")
EMAIL_USE_TLS = True
EMAIL_USE_SSL = False
EMAIL_TIMEOUT = 60
