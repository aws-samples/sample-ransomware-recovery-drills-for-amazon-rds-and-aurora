# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import json
import secrets
import types

from drills.context import Context
from drills.settings import Names


class NotFound(Exception):
    pass


class InvalidRequest(Exception):
    pass


class FakeSm:
    def __init__(self, state):
        self.state = state  # "missing", "scheduled" or "active"
        self.password = secrets.token_hex(8)  # generated at run time, never a fixed test value
        self.calls = []
        self.exceptions = types.SimpleNamespace(ResourceNotFoundException=NotFound,
                                                InvalidRequestException=InvalidRequest)

    def get_secret_value(self, SecretId):
        self.calls.append("get")
        if self.state == "missing":
            raise NotFound()
        if self.state == "scheduled":
            raise InvalidRequest("You can't perform this operation on the secret because it was marked for deletion.")
        return {"SecretString": json.dumps({"username": "drilladmin", "password": self.password})}

    def restore_secret(self, SecretId):
        self.calls.append("restore")
        self.state = "active"

    def get_random_password(self, **_kw):
        return {"RandomPassword": self.password}

    def create_secret(self, **_kw):
        self.calls.append("create")


def ctx_with(sm):
    ctx = Context.__new__(Context)
    ctx.names = Names("drill-test")
    ctx.client = lambda _name: sm
    return ctx


def test_secret_scheduled_for_deletion_is_restored():
    sm = FakeSm("scheduled")
    assert ctx_with(sm).ensure_mariadb_secret() == sm.password
    assert sm.calls == ["get", "restore", "get"]


def test_missing_secret_is_created():
    sm = FakeSm("missing")
    assert ctx_with(sm).ensure_mariadb_secret() == sm.password
    assert sm.calls == ["get", "create"]


def test_existing_secret_is_reused():
    sm = FakeSm("active")
    assert ctx_with(sm).ensure_mariadb_secret() == sm.password
    assert sm.calls == ["get"]
