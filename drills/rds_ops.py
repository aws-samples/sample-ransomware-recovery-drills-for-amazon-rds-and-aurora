# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Polling helpers for RDS. Built-in waiters give up after 30 minutes, which is too short for
read replica creation and point-in-time restores of larger databases, so these poll longer."""
import time


class WaitTimeout(RuntimeError):
    pass


def _poll(fetch, done, timeout_s, interval_s, what, sleep=time.sleep, monotonic=time.monotonic):
    start = monotonic()
    while True:
        value = fetch()
        if done(value):
            return int(monotonic() - start), value
        if monotonic() - start > timeout_s:
            raise WaitTimeout(f"timed out after {timeout_s}s waiting for {what} (last state: {value})")
        sleep(interval_s)


def instance(rds, ident):
    return rds.describe_db_instances(DBInstanceIdentifier=ident)["DBInstances"][0]


def cluster(rds, ident):
    return rds.describe_db_clusters(DBClusterIdentifier=ident)["DBClusters"][0]


def exists(fn, rds, ident):
    try:
        fn(rds, ident)
        return True
    except rds.exceptions.ClientError as exc:
        if exc.response["Error"]["Code"] in ("DBInstanceNotFound", "DBInstanceNotFoundFault",
                                              "DBClusterNotFoundFault"):
            return False
        raise


def wait_instance_status(rds, ident, status="available", timeout_s=7200, interval_s=30, **kw):
    """Return seconds waited."""
    secs, _ = _poll(lambda: instance(rds, ident)["DBInstanceStatus"], lambda s: s == status,
                    timeout_s, interval_s, f"{ident} to be {status}", **kw)
    return secs


def wait_cluster_status(rds, ident, status="available", timeout_s=3600, interval_s=20, **kw):
    secs, _ = _poll(lambda: cluster(rds, ident)["Status"], lambda s: s == status,
                    timeout_s, interval_s, f"{ident} to be {status}", **kw)
    return secs


def wait_snapshot(rds, snapshot_id, timeout_s=7200, interval_s=30, **kw):
    secs, snap = _poll(lambda: rds.describe_db_snapshots(DBSnapshotIdentifier=snapshot_id)["DBSnapshots"][0],
                       lambda s: s["Status"] == "available", timeout_s, interval_s, f"snapshot {snapshot_id}", **kw)
    return secs, snap


def endpoint(rds, ident):
    ep = instance(rds, ident)["Endpoint"]
    return ep["Address"], ep["Port"]


def events(rds, source_type, ident, since):
    """RDS events for one source since a datetime, oldest first, as (iso time, message)."""
    out, marker = [], None
    while True:
        kw = {"SourceType": source_type, "SourceIdentifier": ident, "StartTime": since}
        if marker:
            kw["Marker"] = marker
        resp = rds.describe_events(**kw)
        out += [(e["Date"].isoformat(), e["Message"]) for e in resp.get("Events", [])]
        marker = resp.get("Marker")
        if not marker:
            return out
