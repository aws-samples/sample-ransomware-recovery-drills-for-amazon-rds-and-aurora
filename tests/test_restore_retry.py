# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import importlib
import types

import pytest

drill04 = importlib.import_module("04_drill_mariadb_pitr_snapshot_frequency")
from drills.settings import Names  # noqa: E402

OURS = Names("drill-test").tags()


class AlreadyExists(Exception):
    pass


class FakeRds:
    def __init__(self, tags):
        self.tags = tags
        self.exceptions = types.SimpleNamespace(DBInstanceAlreadyExistsFault=AlreadyExists)

    def restore_db_instance_to_point_in_time(self, **_kw):
        raise AlreadyExists()

    def describe_db_instances(self, DBInstanceIdentifier):
        return {"DBInstances": [{"DBInstanceIdentifier": DBInstanceIdentifier, "TagList": self.tags}]}


def ctx_with(tags):
    return types.SimpleNamespace(rds=FakeRds(tags), names=Names("drill-test"))


ARGS = types.SimpleNamespace(instance_class="db.m6g.large", storage_gb=50)
OUT = {"DbSubnetGroupName": "g", "DbSecurityGroupId": "sg"}


def test_retried_restore_accepts_own_instance():
    assert drill04.restore(ctx_with(OURS), OUT, ARGS, "drill-test-pitr-far", None) == "already-started"


def test_retried_restore_refuses_foreign_instance():
    with pytest.raises(AlreadyExists):
        drill04.restore(ctx_with([]), OUT, ARGS, "drill-test-pitr-far", None)
