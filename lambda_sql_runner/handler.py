# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""In-VPC SQL runner for the RDS for MariaDB drills.

The drill databases live in private subnets with no public endpoint. The drill CLI invokes this
function with a list of SQL statements; the function connects over TLS (verified against the
Amazon RDS CA bundle packaged next to this file), runs the statements in order and returns rows.

Event:
    {"host": "<instance>.<id>.<region>.rds.amazonaws.com", "port": 3306,
     "secret_id": "ransomware-drill/<name>", "statements": ["SELECT 1", ...]}

Response:
    {"results": [[{col: value}, ...], ...], "error": null | {"errno": int, "message": str, "index": int}}

A failing statement stops the batch; the error is returned rather than raised so the drill can
record expected failures (for example, privilege errors) in its timeline.
"""
import datetime as dt
import decimal
import json
import os
import re

import boto3
import pymysql

SECRET_PREFIX = "ransomware-drill/"  # nosec B105 - secret name prefix, not a password
HOST_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\.[a-z0-9]+\.[a-z0-9-]+\.rds\.amazonaws\.com$")
MAX_STATEMENTS = 50
CA_BUNDLE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rds-global-bundle.pem")

_secrets = boto3.client("secretsmanager")


class InvalidRequest(ValueError):
    """The event does not match the expected shape."""


def validate(event):
    """Return (host, port, secret_id, statements) or raise InvalidRequest."""
    if not isinstance(event, dict):
        raise InvalidRequest("event must be an object")
    host = event.get("host")
    if not isinstance(host, str) or not HOST_RE.match(host):
        raise InvalidRequest("host must be an Amazon RDS instance endpoint")
    port = event.get("port", 3306)
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise InvalidRequest("port must be an integer between 1 and 65535")
    secret_id = event.get("secret_id")
    if not isinstance(secret_id, str) or not secret_id.startswith(SECRET_PREFIX):
        raise InvalidRequest(f"secret_id must start with {SECRET_PREFIX}")
    statements = event.get("statements")
    if (not isinstance(statements, list) or not statements or len(statements) > MAX_STATEMENTS
            or not all(isinstance(s, str) and s.strip() for s in statements)):
        raise InvalidRequest(f"statements must be a list of 1 to {MAX_STATEMENTS} non-empty strings")
    return host, port, secret_id, statements


def to_json_value(value):
    """Convert driver values to JSON-safe values."""
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return value


def credentials(secret_id):
    secret = json.loads(_secrets.get_secret_value(SecretId=secret_id)["SecretString"])
    return secret["username"], secret["password"]


def connect(host, port, user, password):
    return pymysql.connect(
        host=host, port=port, user=user, password=password,
        ssl_ca=CA_BUNDLE, ssl_verify_cert=True, ssl_verify_identity=True,
        connect_timeout=10, read_timeout=840, write_timeout=840, autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,
    )


def run_statements(conn, statements):
    results = []
    with conn.cursor() as cur:
        for index, sql in enumerate(statements):
            try:
                cur.execute(sql)
            except pymysql.MySQLError as exc:
                errno = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
                message = exc.args[1] if len(exc.args) > 1 else str(exc)
                return results, {"errno": errno, "message": str(message), "index": index}
            rows = cur.fetchall() if cur.description else []
            while cur.nextset():
                pass
            results.append([{k: to_json_value(v) for k, v in row.items()} for row in rows])
    return results, None


def lambda_handler(event, _context):
    try:
        host, port, secret_id, statements = validate(event)
    except InvalidRequest as exc:
        return {"results": [], "error": {"errno": None, "message": str(exc), "index": None}}
    user, password = credentials(secret_id)
    try:
        conn = connect(host, port, user, password)
    except pymysql.MySQLError as exc:
        return {"results": [], "error": {"errno": exc.args[0] if exc.args else None,
                                         "message": "connection failed", "index": None}}
    try:
        results, error = run_statements(conn, statements)
    finally:
        conn.close()
    return {"results": results, "error": error}
