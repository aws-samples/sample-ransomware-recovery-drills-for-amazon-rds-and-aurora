# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import io
import json

import pytest

from drills.sql import DataApiSql, LambdaSql, SqlError, records_to_rows


def test_records_to_rows():
    resp = {"columnMetadata": [{"label": "id"}, {"label": "v"}, {"label": "n"}],
            "records": [[{"longValue": 1}, {"stringValue": "good"}, {"isNull": True}]]}
    assert records_to_rows(resp) == [{"id": 1, "v": "good", "n": None}]


class DatabaseResumingException(Exception):
    pass


class FakeDataApi:
    def __init__(self, failures):
        self.failures = list(failures)
        self.calls = 0

    def execute_statement(self, **kw):
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        return {"columnMetadata": [{"label": "x"}], "records": [[{"longValue": 1}]]}


def test_data_api_retries_transient_errors():
    client = FakeDataApi([DatabaseResumingException("resuming")])
    db = DataApiSql(client, "arn:cluster", "arn:secret", sleep=lambda _s: None)
    assert db.query("SELECT 1 x") == [{"x": 1}]
    assert client.calls == 2


def test_data_api_raises_other_errors():
    db = DataApiSql(FakeDataApi([ValueError("syntax error")]), "a", "s", sleep=lambda _s: None)
    with pytest.raises(SqlError):
        db.query("SELEC 1")


class FakeLambda:
    def __init__(self, bodies, function_error=None):
        self.bodies = list(bodies)
        self.function_error = function_error
        self.payloads = []

    def invoke(self, FunctionName, Payload):
        self.payloads.append(json.loads(Payload))
        resp = {"Payload": io.BytesIO(json.dumps(self.bodies.pop(0)).encode())}
        if self.function_error:
            resp["FunctionError"] = self.function_error
        return resp


def test_lambda_sql_returns_results_and_sends_secret_id():
    lam = FakeLambda([{"results": [[{"a": 1}]], "error": None}])
    sql = LambdaSql(lam, "fn", "ransomware-drill/s-mariadb")
    assert sql.query("h", 3306, "SELECT 1 a") == [{"a": 1}]
    assert lam.payloads[0]["secret_id"] == "ransomware-drill/s-mariadb"


def test_lambda_sql_sql_error_raises_unless_allowed():
    body = {"results": [], "error": {"errno": 1146, "message": "Table doesn't exist", "index": 0}}
    with pytest.raises(SqlError) as exc:
        LambdaSql(FakeLambda([body]), "fn", "s").run("h", 3306, ["SELECT * FROM missing"])
    assert exc.value.errno == 1146
    _, err = LambdaSql(FakeLambda([body]), "fn", "s").run("h", 3306, ["SELECT * FROM missing"], allow_error=True)
    assert err["errno"] == 1146


def test_lambda_sql_retries_connection_failures():
    lam = FakeLambda([{"results": [], "error": {"errno": 2003, "message": "connection failed", "index": None}},
                      {"results": [[{"a": 1}]], "error": None}])
    sql = LambdaSql(lam, "fn", "s", sleep=lambda _s: None)
    assert sql.query("h", 3306, "SELECT 1 a") == [{"a": 1}]


def test_lambda_function_error_raises():
    with pytest.raises(SqlError):
        LambdaSql(FakeLambda([{"errorMessage": "boom"}], function_error="Unhandled"), "fn", "s").run("h", 1, ["x"])
