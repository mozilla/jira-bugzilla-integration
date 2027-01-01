"""
Dedicated module for logging configuration and setup
"""

import json
import logging
import logging.config
import sys
from datetime import date, datetime, time

from dockerflow.logging import MozlogFormatter, SafeJSONEncoder

from jbi.environment import get_settings

settings = get_settings()


class _ISODateJSONEncoder(SafeJSONEncoder):
    def default(self, value: object) -> object:
        if isinstance(value, (datetime, date, time)):
            return value.isoformat()
        return super().default(value)


class JBIJsonLogFormatter(MozlogFormatter):
    """Preserve the Mozlog schema while serializing dates as ISO strings."""

    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(self.convert_record(record), cls=_ISODateJSONEncoder)


CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "request_id": {
            "()": "dockerflow.logging.RequestIdLogFilter",
        },
    },
    "formatters": {
        "mozlog_json": {
            "()": "jbi.log.JBIJsonLogFormatter",
            "logger_name": "jbi",
        },
        "text": {
            "format": "%(asctime)s %(levelname)-8s [%(rid)s] %(name)-15s %(message)s",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
    },
    "handlers": {
        "console": {
            "level": settings.log_level.upper(),
            "class": "logging.StreamHandler",
            "filters": ["request_id"],
            "formatter": "text"
            if settings.log_format.lower() == "text"
            else "mozlog_json",
            "stream": sys.stdout,
        },
        "null": {
            "class": "logging.NullHandler",
        },
    },
    "loggers": {
        "": {"handlers": ["console"]},
        "request.summary": {"level": logging.INFO},
        "jbi": {"level": logging.DEBUG},
        "uvicorn": {"level": logging.INFO},
        "uvicorn.access": {"handlers": ["null"], "propagate": False},
    },
}
