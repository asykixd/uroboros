import logging
import os

import pytest

from uroboros import logs

SAMPLE = """\
2026-10-03 10:00:00,001 [INFO] uroboros: Готов
2026-10-03 10:00:01,002 [ERROR] uroboros.dispatcher: Ошибка в команде x
Traceback (most recent call last):
  File "x.py", line 1
ValueError: boom
2026-10-03 10:00:02,003 [WARNING] uroboros.loader: Файл пропал
"""


@pytest.mark.parametrize(
    ("name", "level"),
    [("error", 40), ("WARN", 30), ("Warning", 30), ("10", 10), ("nope", None)],
)
def test_parse_level(name, level):
    assert logs.parse_level(name) == level


def test_filter_keeps_traceback_with_its_record():
    lines = logs.filter_records(SAMPLE, logging.ERROR)
    assert lines[0].endswith("Ошибка в команде x")
    assert lines[-1] == "ValueError: boom"
    assert len(lines) == 4


def test_filter_all_levels():
    assert len(logs.filter_records(SAMPLE, logging.NOTSET)) == 6


def test_formatter_masks_known_credentials(monkeypatch):
    token = "123456:example_secret_telegram_token"
    api_hash = "private-api-hash-value"
    monkeypatch.setenv("UROBOROS_API_HASH", api_hash)
    message = f"Failed {token}, {api_hash} and https://example.org/?token=private-query-token"
    record = logging.LogRecord("test", logging.ERROR, __file__, 1, message, (), None)
    formatted = logs._Formatter(logs.FORMAT).format(record)
    assert not any(value in formatted for value in (token, api_hash, "private-query-token"))
    assert formatted.count("[redacted]") == 3


def test_tail_uses_uroboros_handler_and_reads_a_bounded_tail(tmp_path, monkeypatch):
    path = tmp_path / "uroboros.log"
    rotated = path.with_suffix(".log.1")
    root = logging.getLogger()
    with_handler = logs._LogHandler(path, backupCount=1)
    discard = logging.FileHandler(os.devnull)
    root.addHandler(discard)
    try:
        assert logs.log_files() == []
        root.addHandler(with_handler)
        rotated.write_text("old\\n" * 200 + SAMPLE, "utf-8")
        path.write_text("2026-10-03 10:00:03,003 [INFO] uroboros: new\n", "utf-8")
        monkeypatch.setattr(logs, "TAIL_BYTES", 230)
        lines = logs.tail(2)
        assert len(lines) == 2 and lines[-1].endswith("new") and lines[0].endswith("Файл пропал")
    finally:
        for handler in (discard, with_handler):
            root.removeHandler(handler)
            handler.close()


def test_tail_reads_after_rollover(tmp_path):
    root = logging.getLogger()
    handler = logs._LogHandler(tmp_path / "uroboros.log", maxBytes=150, backupCount=1, encoding="utf-8")
    handler.setFormatter(logs._Formatter(logs.FORMAT))
    root.addHandler(handler)
    try:
        for label in ("first", "second", "third"):
            record = logging.LogRecord("test", logging.INFO, __file__, 1, "%s %s", (label, "x" * 50), None)
            handler.handle(record)
            assert f"test: {label} " in logs.tail(1)[0]
        assert len(logs.log_files()) == 2
        assert "test: second " in logs.tail(2)[0]
    finally:
        root.removeHandler(handler)
        handler.close()
