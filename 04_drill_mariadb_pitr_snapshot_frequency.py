#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Drill (optional, long-running): how much does a recent snapshot shorten RDS point-in-time restore?

On one RDS for MariaDB instance the drill loads about --target-gb of data, takes snapshot S1, runs a
steady write load for --write-minutes while writing a timestamp marker every 30 seconds, takes
snapshot S2, and keeps writing a little longer. It then starts two restores at the same time:

  far  - target 5 minutes before S2: the closest earlier snapshot is S1, so RDS replays the whole
         write period from the transaction logs
  near - target 5 minutes after S2: RDS starts from S2 and replays only a few minutes

Both restores use the source's instance class and storage. The drill times each restore, records the
RDS events, and checks the newest marker in each restored database against its target time.

With the defaults this takes about 6 hours and runs a db.m6g.large with 200 GiB gp3 storage; see the
README for cost. Resources are kept until you run 99_cleanup.py. Run with --help.
"""
import time

from drills import pitr, rds_ops
from drills.cleanup import is_ours
from drills.settings import INSTANCE_POLL_S, SNAPSHOT_POLL_S
from drills.context import Context, base_parser
from drills.timeline import Timeline, iso, utcnow

CHUNK_ROWS = 500_000
WRITE_ROWS = 50_000


class Load:
    def __init__(self, sql, host, port):
        self.sql, self.host, self.port = sql, host, port
        self.round = 0
        self.max_id = 0
        self.last_marker = 0.0

    def run(self, statements):
        return self.sql.run(self.host, self.port, statements)[0]

    def data_gb(self):
        sql = ("SELECT ROUND(SUM(data_length+index_length)/1073741824, 2) AS gb FROM information_schema.tables "
               "WHERE table_schema='drill'")
        r = self.run([sql])
        return float(r[0][0]["gb"] or 0)

    def write_round(self, note_prefix):
        # Every interpolated value is an integer computed here or a one-letter constant; no external input.
        if note_prefix not in ("w", "s", "t"):
            raise ValueError("unexpected marker prefix")
        rnd = int(self.round)
        lo = int((rnd * WRITE_ROWS) % max(self.max_id - WRITE_ROWS, 1))
        update = (f"UPDATE drill.big SET a=a+1, pad=REPEAT(CHAR(65+({rnd}%26)),255) "  # nosec B608
                  f"WHERE id BETWEEN {lo} AND {lo + WRITE_ROWS - 1}")
        stmts = [update]
        if time.monotonic() - self.last_marker >= pitr.MARKER_INTERVAL_S:
            stmts.append(f"INSERT INTO drill.marker(ts, note) VALUES (UTC_TIMESTAMP(6), '{note_prefix}{rnd}')")  # nosec B608
            self.last_marker = time.monotonic()
        self.run(stmts)
        self.round += 1


def create_source(ctx, tl, args, out, password):
    rds, n = ctx.rds, ctx.names
    window = pitr.backup_window_far_from(utcnow())
    rds.create_db_instance(
        DBInstanceIdentifier=n.pitr_source, Engine="mariadb", EngineVersion=args.engine_version,
        DBInstanceClass=args.instance_class, AllocatedStorage=args.storage_gb, StorageType="gp3",
        StorageEncrypted=True, MasterUsername="drilladmin", MasterUserPassword=password,
        DBSubnetGroupName=out["DbSubnetGroupName"], VpcSecurityGroupIds=[out["DbSecurityGroupId"]],
        PubliclyAccessible=False, MultiAZ=False, BackupRetentionPeriod=1, PreferredBackupWindow=window,
        AutoMinorVersionUpgrade=False, DeletionProtection=False, Tags=n.tags())
    tl.step("create-db-instance requested", instance=n.pitr_source, instance_class=args.instance_class,
            storage_gb=args.storage_gb, backup_window=window)
    tl.step("Source available", waited_s=rds_ops.wait_instance_status(rds, n.pitr_source))


def snapshot(ctx, tl, label, load, keep_writing):
    """Take a manual snapshot; optionally keep the write load running while it completes."""
    rds, n = ctx.rds, ctx.names
    sid = f"{n.pitr_source}-{label.lower()}-{utcnow():%H%M%S}"
    t0 = tl.step(f"{label}: create-db-snapshot requested", snapshot=sid)
    rds.create_db_snapshot(DBInstanceIdentifier=n.pitr_source, DBSnapshotIdentifier=sid, Tags=n.tags())
    while True:
        snap = rds.describe_db_snapshots(DBSnapshotIdentifier=sid)["DBSnapshots"][0]
        if snap["Status"] == "available":
            break
        if keep_writing:
            for _ in range(20):
                load.write_round("s")
        else:
            time.sleep(SNAPSHOT_POLL_S)
    tl.step(f"{label}: snapshot available", snapshot=sid, snapshot_create_time=iso(snap["SnapshotCreateTime"]),
            seconds_since_request=int((utcnow() - t0).total_seconds()))
    return snap


def restore(ctx, out, args, name, target):
    """Start a PITR. If a retried request finds the instance already created by the first attempt,
    accept it only when it carries this stack's tags."""
    rds = ctx.rds
    try:
        rds.restore_db_instance_to_point_in_time(
            SourceDBInstanceIdentifier=ctx.names.pitr_source, TargetDBInstanceIdentifier=name, RestoreTime=target,
            DBInstanceClass=args.instance_class, StorageType="gp3", AllocatedStorage=args.storage_gb,
            DBSubnetGroupName=out["DbSubnetGroupName"], VpcSecurityGroupIds=[out["DbSecurityGroupId"]],
            PubliclyAccessible=False, MultiAZ=False, Tags=ctx.names.tags())
    except rds.exceptions.DBInstanceAlreadyExistsFault:
        if not is_ours(rds_ops.instance(rds, name).get("TagList"), ctx.names.stack):
            raise
        return "already-started"
    return "started"


def main():
    p = base_parser(__doc__)
    p.add_argument("--target-gb", type=float, default=50, help="data to generate before S1 (default 50)")
    p.add_argument("--load-cap-minutes", type=int, default=90, help="stop generating data after this long")
    p.add_argument("--write-minutes", type=int, default=120, help="write load between S1 and S2 (default 120)")
    p.add_argument("--instance-class", default="db.m6g.large")
    p.add_argument("--storage-gb", type=int, default=200)
    p.add_argument("--engine-version", default="10.11")
    args = p.parse_args()
    ctx = Context(args)
    out, n, rds = ctx.outputs(), ctx.names, ctx.rds
    for ident in (n.pitr_source, n.pitr_far, n.pitr_near):
        if rds_ops.exists(rds_ops.instance, rds, ident):
            raise SystemExit(f"{ident} already exists from an earlier run. Run 99_cleanup.py first.")
    tl = Timeline("mariadb-pitr-snapshot-frequency", args.results_dir)
    sql = ctx.lambda_sql()

    create_source(ctx, tl, args, out, ctx.ensure_mariadb_secret())
    load = Load(sql, *rds_ops.endpoint(rds, n.pitr_source))
    load.run(["CREATE DATABASE IF NOT EXISTS drill",
              "CREATE TABLE drill.big(id BIGINT PRIMARY KEY, a INT, pad CHAR(255), pad2 VARCHAR(700))",
              "CREATE TABLE drill.marker(ts DATETIME(6) PRIMARY KEY, note VARCHAR(40))"])

    t0, start = time.monotonic(), 1
    while time.monotonic() - t0 < args.load_cap_minutes * 60:
        end = start + CHUNK_ROWS - 1
        start, end = int(start), int(end)  # integers only: they become a Sequence-engine table name
        insert = (f"INSERT INTO drill.big SELECT seq, seq%1000, REPEAT('x',255), REPEAT(MD5(seq),11) "  # nosec B608
                  f"FROM drill.seq_{start}_to_{end}")
        load.run([insert])
        start = end + 1
        if (start // CHUNK_ROWS) % 10 == 0 and load.data_gb() >= args.target_gb:
            break
    load.max_id = start - 1
    tl.step("Data generated", rows=load.max_id, data_gb=load.data_gb(), seconds=int(time.monotonic() - t0))

    s1 = snapshot(ctx, tl, "S1", load, keep_writing=False)
    tl.step(f"Write load for {args.write_minutes} minutes")
    t1 = time.monotonic()
    while time.monotonic() - t1 < args.write_minutes * 60:
        load.write_round("w")
    tl.step("Write load done", rounds=load.round)
    s2 = snapshot(ctx, tl, "S2", load, keep_writing=True)

    far, near = pitr.restore_targets(s2["SnapshotCreateTime"])
    while utcnow() < near + pitr.OFFSET:
        load.write_round("t")
    tl.step("Writes stopped", far_target=iso(far), near_target=iso(near))
    while rds_ops.instance(rds, n.pitr_source)["LatestRestorableTime"] < near:
        time.sleep(INSTANCE_POLL_S)

    snaps = rds.describe_db_snapshots(DBInstanceIdentifier=n.pitr_source)["DBSnapshots"]
    extra = [s["DBSnapshotIdentifier"] for s in pitr.snapshots_between(snaps, s1["SnapshotCreateTime"], far)
             if s["DBSnapshotIdentifier"] != s1["DBSnapshotIdentifier"]]
    if extra:
        tl.step("WARNING: other snapshots fall inside the far replay window; the comparison is not clean",
                snapshots=extra)

    started = {}
    for name, target in ((n.pitr_far, far), (n.pitr_near, near)):
        outcome = restore(ctx, out, args, name, target)
        started[name] = tl.step(f"restore-db-instance-to-point-in-time requested: {name}", restore_time=iso(target),
                                outcome=outcome)

    pending = {n.pitr_far: far, n.pitr_near: near}
    while pending:
        for name in list(pending):
            if rds_ops.instance(rds, name)["DBInstanceStatus"] == "available":
                tl.step(f"{name} available", seconds_since_request=int((utcnow() - started[name]).total_seconds()))
                del pending[name]
        time.sleep(INSTANCE_POLL_S)

    for name, target in ((n.pitr_far, far), (n.pitr_near, near)):
        evs = rds_ops.events(rds, "db-instance", name, started[name])
        restored = next((d for d, m in evs if m.startswith("Restored from DB instance")), None)
        tl.step(f"{name}: RDS events", restored_event=restored, events=evs)
        r = sql.query(*rds_ops.endpoint(rds, name), "SELECT MAX(ts) AS last_marker FROM drill.marker")
        last = pitr.parse_marker(r[0]["last_marker"])
        tl.check(f"{name}: newest marker is within 60s before, or in the same second as, the target {iso(target)}",
                 pitr.marker_ok(last, target), f"last marker {r[0]['last_marker']}")

    print(f"\nTimeline: {tl.save()}")
    print("Resources are kept. Run 99_cleanup.py when you no longer need them.")
    raise SystemExit(0 if tl.all_passed() else 1)


if __name__ == "__main__":
    main()
