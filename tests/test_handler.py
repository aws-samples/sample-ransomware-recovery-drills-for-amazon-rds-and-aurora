# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import datetime as dt
import decimal

import pymysql
import pytest

import handler

HOST = "drill-mdb-src.abcdefghij12.us-east-1.rds.amazonaws.com"
GOOD = {"host": HOST, "port": 3306, "secret_id": "ransomware-drill/x-mariadb", "statements": ["SELECT 1"]}  # nosec B105 - secret name, not a password


def test_valid_event_passes():
    assert handler.validate(dict(GOOD)) == (HOST, 3306, GOOD["secret_id"], ["SELECT 1"])


@pytest.mark.parametrize("field,value", [
    ("host", "example.com"),
    ("host", "evil.rds.amazonaws.com.example.com"),
    ("host", 123),
    ("port", "3306"),
    ("port", 70000),
    ("secret_id", "prod/db-password"),
    ("statements", []),
    ("statements", ["SELECT 1", " "]),
    ("statements", ["SELECT 1"] * 51),
])
def test_invalid_event_rejected(field, value):
    event = dict(GOOD)
    event[field] = value
    with pytest.raises(handler.InvalidRequest):
        handler.validate(event)


def test_invalid_event_never_reads_a_secret(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("secret must not be read for an invalid request")
    monkeypatch.setattr(handler, "credentials", boom)
    out = handler.lambda_handler({"host": "x"}, None)
    assert out["results"] == [] and "host must be" in out["error"]["message"]


def test_to_json_value():
    assert handler.to_json_value(dt.datetime(2026, 1, 2, 3, 4, 5, 6)) == "2026-01-02T03:04:05.000006"
    assert handler.to_json_value(decimal.Decimal("1.50")) == "1.50"
    assert handler.to_json_value(b"ab") == "ab"
    assert handler.to_json_value(dt.timedelta(seconds=90)) == 90.0
    assert handler.to_json_value(7) == 7


class FakeCursor:
    def __init__(self, script):
        self.script = script
        self.description = None
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql):
        result = self.script[sql]
        if isinstance(result, Exception):
            raise result
        self._rows = result
        self.description = [("c",)] if result is not None else None

    def fetchall(self):
        return self._rows

    def nextset(self):
        return None


class FakeConn:
    def __init__(self, script):
        self.script = script

    def cursor(self):
        return FakeCursor(self.script)


def test_run_statements_stops_at_first_error():
    conn = FakeConn({
        "SELECT 1": [{"one": 1}],
        "SELECT * FROM missing": pymysql.err.ProgrammingError(1146, "Table doesn't exist"),
        "SELECT 2": [{"two": 2}],
    })
    results, error = handler.run_statements(conn, ["SELECT 1", "SELECT * FROM missing", "SELECT 2"])
    assert results == [[{"one": 1}]]
    assert error == {"errno": 1146, "message": "Table doesn't exist", "index": 1}


def test_statement_without_result_set_returns_empty_list():
    results, error = handler.run_statements(FakeConn({"DROP TABLE t": None}), ["DROP TABLE t"])
    assert results == [[]] and error is None
