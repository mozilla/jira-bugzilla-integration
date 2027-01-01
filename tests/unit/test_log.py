import json
import logging
import logging.config
from datetime import UTC, date, datetime, time, timedelta, timezone

from jbi.log import CONFIG


def format_fields(**fields):
    formatter = logging.config.DictConfigurator({}).configure_formatter(
        dict(CONFIG["formatters"]["mozlog_json"])
    )
    record = logging.makeLogRecord(
        {"name": "jbi.runner", "levelno": logging.INFO, "msg": "event", **fields}
    )
    return json.loads(formatter.format(record))["Fields"]


def test_json_log_formats_nested_datetimes_as_iso_strings():
    event_time = datetime(2024, 4, 9, 15, 39, 56, tzinfo=UTC)
    creation_time = datetime(
        2024, 4, 9, 16, 39, 56, 123456, tzinfo=timezone(timedelta(hours=2))
    )
    event = {"time": event_time}
    bug = {"creation_time": creation_time, "comments": [{"creation_time": event_time}]}

    fields = format_fields(event=event, bug=bug)

    assert fields["event"] == {"time": "2024-04-09T15:39:56+00:00"}
    assert fields["bug"] == {
        "creation_time": "2024-04-09T16:39:56.123456+02:00",
        "comments": [{"creation_time": "2024-04-09T15:39:56+00:00"}],
    }
    assert event["time"] is event_time
    assert bug["creation_time"] is creation_time


def test_json_log_formats_naive_datetime_date_and_time():
    fields = format_fields(
        values=[datetime(2024, 4, 9, 15, 39, 56), date(2024, 4, 9), time(15, 39, 56)]
    )

    assert fields["values"] == [
        "2024-04-09T15:39:56",
        "2024-04-09",
        "15:39:56",
    ]


def test_json_log_preserves_other_values_and_repr_fallback():
    unsupported = object()
    values = {"count": 2, "enabled": True, "empty": None, "text": "unchanged"}

    fields = format_fields(values=values, unsupported=unsupported)

    assert fields["values"] == values
    assert fields["unsupported"] == repr(unsupported)
