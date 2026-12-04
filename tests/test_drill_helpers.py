# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import datetime as dt
import json
import os

import pytest

from drills import pitr
from drills.cleanup import is_ours, lambda_enis, plan
from drills.context import AccountMismatch, check_account
from drills.rds_ops import WaitTimeout, _poll
from drills.settings import Names
from drills.timeline import Timeline, iso

UTC = dt.timezone.utc


def test_names_and_tags():
    n = Names("ransomware-drill")
    assert n.mariadb_secret == "ransomware-drill/ransomware-drill-mariadb"  # nosec B105 - secret name, not a password
    assert n.function == "ransomware-drill-sql-runner"
    assert n.tag_map() == {"purpose": "ransomware-recovery-drill", "drill-stack": "ransomware-drill"}


@pytest.mark.parametrize("bad", ["Ab", "1abc", "a--b", "abc-", "a" * 31, "a_b"])
def test_bad_stack_names(bad):
    with pytest.raises(ValueError):
        Names(bad)


def test_account_guard():
    check_account("123456789012", "123456789012")
    with pytest.raises(AccountMismatch):
        check_account("210987654321", "123456789012")


def test_restore_targets():
    s2 = dt.datetime(2026, 1, 1, 3, 51, 5, 44000, tzinfo=UTC)
    far, near = pitr.restore_targets(s2)
    assert iso(far) == "2026-01-01T03:46:05Z" and iso(near) == "2026-01-01T03:56:05Z"


def test_marker_ok():
    target = dt.datetime(2026, 1, 1, 3, 45, 48, tzinfo=UTC)
    assert pitr.marker_ok(pitr.parse_marker("2026-01-01T03:45:18.211697"), target)
    assert pitr.marker_ok(pitr.parse_marker("2026-01-01T03:45:48.855671"), target)  # inside the target second
    assert not pitr.marker_ok(pitr.parse_marker("2026-01-01T03:45:49"), target)   # next second
    assert not pitr.marker_ok(pitr.parse_marker("2026-01-01T03:46:00"), target)   # after target
    assert not pitr.marker_ok(pitr.parse_marker("2026-01-01T03:40:00"), target)   # too early
    assert not pitr.marker_ok(None, target)


def test_backup_window_far_from():
    assert pitr.backup_window_far_from(dt.datetime(2026, 1, 1, 13, 5, tzinfo=UTC)) == "01:00-01:30"


def test_snapshots_between():
    t = lambda h: dt.datetime(2026, 1, 1, h, tzinfo=UTC)  # noqa: E731
    snaps = [{"DBSnapshotIdentifier": "a", "SnapshotCreateTime": t(1)},
             {"DBSnapshotIdentifier": "b", "SnapshotCreateTime": t(2)},
             {"DBSnapshotIdentifier": "c"}]
    assert [s["DBSnapshotIdentifier"] for s in pitr.snapshots_between(snaps, t(1), t(2))] == ["a"]


def test_timeline_writes_files(tmp_path):
    clock_values = iter([dt.datetime(2026, 1, 1, 0, 0, s, tzinfo=UTC) for s in range(10)])
    tl = Timeline("drill", str(tmp_path), clock=lambda: next(clock_values), echo=lambda _m: None)
    tl.step("first", a=1)
    tl.check("works", True, "ok")
    path = tl.save()
    md = open(path, encoding="utf-8").read()
    assert "| first |" in md and "| works | PASS | ok |" in md
    lines = open(os.path.join(tl.dir, "timeline.jsonl"), encoding="utf-8").read().splitlines()
    assert json.loads(lines[0])["elapsed_s"] == 1
    assert tl.all_passed()


def test_poll_timeout():
    ticks = iter(range(0, 1000, 10))
    with pytest.raises(WaitTimeout):
        _poll(lambda: "creating", lambda s: s == "available", 25, 1, "x",
              sleep=lambda _s: None, monotonic=lambda: next(ticks))


OURS = [{"Key": "purpose", "Value": "ransomware-recovery-drill"}, {"Key": "drill-stack", "Value": "s1"}]


def test_is_ours_requires_both_tags():
    assert is_ours(OURS, "s1")
    assert not is_ours(OURS, "s2")
    assert not is_ours([{"Key": "drill-stack", "Value": "s1"}], "s1")
    assert not is_ours(None, "s1")


class FakePaginator:
    def __init__(self, pages):
        self.pages = pages

    def paginate(self, **_kw):
        return self.pages


class FakeRds:
    def __init__(self, data):
        self.data = data

    def get_paginator(self, op):
        return FakePaginator([self.data.get(op, {})])


def test_plan_only_selects_tagged_resources_and_groups_them():
    rds = FakeRds({
        "describe_db_instances": {"DBInstances": [
            {"DBInstanceIdentifier": "src", "TagList": OURS},
            {"DBInstanceIdentifier": "rep", "TagList": OURS, "ReadReplicaSourceDBInstanceIdentifier": "src"},
            {"DBInstanceIdentifier": "bt-1", "TagList": OURS, "DBClusterIdentifier": "bt"},
            {"DBInstanceIdentifier": "production-db", "TagList": []},
        ]},
        "describe_db_clusters": {"DBClusters": [{"DBClusterIdentifier": "bt", "TagList": OURS},
                                                {"DBClusterIdentifier": "prod", "TagList": []}]},
        "describe_db_snapshots": {"DBSnapshots": [{"DBSnapshotIdentifier": "s", "TagList": OURS}]},
        "describe_db_cluster_snapshots": {"DBClusterSnapshots": []},
    })
    p = plan(rds, "s1")
    assert p == {"read_replicas": ["rep"], "aurora_instances": ["bt-1"], "instances": ["src"],
                 "aurora_clusters": ["bt"], "snapshots": ["s"], "cluster_snapshots": []}


def test_lambda_enis_only_matches_the_runner():
    enis = [
        {"NetworkInterfaceId": "eni-1", "Status": "available", "Description": "AWS Lambda VPC ENI-s1-sql-runner-abc"},
        {"NetworkInterfaceId": "eni-2", "Status": "in-use", "Description": "AWS Lambda VPC ENI-s1-sql-runner-def"},
        {"NetworkInterfaceId": "eni-3", "Status": "available", "Description": "AWS Lambda VPC ENI-other-function"},
        {"NetworkInterfaceId": "eni-4", "Status": "in-use", "Description": "VPC Endpoint Interface vpce-123"},
        {"NetworkInterfaceId": "eni-5", "Status": "available"},
    ]
    assert lambda_enis(enis, "s1-sql-runner") == (["eni-1"], ["eni-2"])


def test_clients_retry_connection_errors_longer():
    from drills.context import CLIENT_CONFIG, RDS_CONFIG
    assert CLIENT_CONFIG.retries == {"mode": "standard", "max_attempts": 10}
    assert RDS_CONFIG.retries == CLIENT_CONFIG.retries and RDS_CONFIG.read_timeout == 300
