#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Drill: simulate ransomware on Aurora MySQL, then rewind the cluster with Backtrack.

Creates an Aurora MySQL Serverless v2 cluster with Backtrack enabled (Backtrack can only be turned on
at creation or snapshot restore), writes known-good rows, records a good point in time, then
overwrites every row, drops the table and leaves a ransom note. With --clone-first the drill keeps
the attacked state in a copy-on-write clone for forensics before rewinding the original cluster.
Every step is timed. Resources are kept until you run 99_cleanup.py. Run with --help.
"""
import time

from drills import rds_ops
from drills.context import Context, base_parser
from drills.sql import DataApiSql
from drills.settings import ATTACK_DELAY_S, BACKTRACK_POLL_S, CLUSTER_POLL_S, SETTLE_BEFORE_GOOD_POINT_S
from drills.timeline import Timeline, iso, utcnow


def create_cluster(ctx, tl, args, out):
    rds, n = ctx.rds, ctx.names
    if rds_ops.exists(rds_ops.cluster, rds, n.aurora_cluster):
        tl.step("Cluster already exists, reusing it", cluster=n.aurora_cluster)
    else:
        kw = {}
        if args.engine_version:
            kw["EngineVersion"] = args.engine_version
        rds.create_db_cluster(
            DBClusterIdentifier=n.aurora_cluster, Engine="aurora-mysql", MasterUsername="drilladmin",
            ManageMasterUserPassword=True, BacktrackWindow=args.backtrack_window,
            ServerlessV2ScalingConfiguration={"MinCapacity": args.min_acu, "MaxCapacity": args.max_acu},
            EnableHttpEndpoint=True, DBSubnetGroupName=out["DbSubnetGroupName"],
            VpcSecurityGroupIds=[out["DbSecurityGroupId"]], BackupRetentionPeriod=1, StorageEncrypted=True,
            DeletionProtection=False, Tags=n.tags(), **kw)
        tl.step("create-db-cluster requested", cluster=n.aurora_cluster, backtrack_window_s=args.backtrack_window)
    if not rds_ops.exists(rds_ops.instance, rds, n.aurora_instance):
        rds.create_db_instance(DBInstanceIdentifier=n.aurora_instance, DBClusterIdentifier=n.aurora_cluster,
                               Engine="aurora-mysql", DBInstanceClass="db.serverless", Tags=n.tags())
        tl.step("create-db-instance requested (db.serverless)", instance=n.aurora_instance)
    secs = rds_ops.wait_instance_status(rds, n.aurora_instance)
    c = rds_ops.cluster(rds, n.aurora_cluster)
    tl.step("Writer instance available", waited_s=secs, engine_version=c["EngineVersion"],
            backtrack_window=c.get("BacktrackWindow"), http_endpoint=c.get("HttpEndpointEnabled"))
    if not c.get("BacktrackWindow"):
        raise SystemExit("Backtrack is not enabled on the cluster. Check Region and engine version support.")
    return c


def wait_backtrackable(rds, cluster_id, timeout_s=900):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if rds_ops.cluster(rds, cluster_id).get("EarliestBacktrackTime"):
            return
        time.sleep(CLUSTER_POLL_S)
    raise SystemExit("EarliestBacktrackTime did not appear")


def tables(db):
    return sorted(next(iter(r.values())) for r in db.query("SHOW TABLES FROM drill"))


def make_clone(ctx, tl, args, out, source):
    rds, n = ctx.rds, ctx.names
    t0 = tl.step("Create copy-on-write clone of the attacked cluster (keeps the evidence)")
    rds.restore_db_cluster_to_point_in_time(
        SourceDBClusterIdentifier=n.aurora_cluster, DBClusterIdentifier=n.aurora_clone, RestoreType="copy-on-write",
        UseLatestRestorableTime=True, DBSubnetGroupName=out["DbSubnetGroupName"],
        VpcSecurityGroupIds=[out["DbSecurityGroupId"]],
        ServerlessV2ScalingConfiguration={"MinCapacity": args.min_acu, "MaxCapacity": args.max_acu},
        DeletionProtection=False, Tags=n.tags())
    rds_ops.wait_cluster_status(rds, n.aurora_clone)
    tl.step("Clone cluster available", seconds_since_request=int((utcnow() - t0).total_seconds()))
    rds.create_db_instance(DBInstanceIdentifier=n.aurora_clone_instance, DBClusterIdentifier=n.aurora_clone,
                           Engine="aurora-mysql", DBInstanceClass="db.serverless", Tags=n.tags())
    rds_ops.wait_instance_status(rds, n.aurora_clone_instance)
    tl.step("Clone instance available", seconds_since_request=int((utcnow() - t0).total_seconds()))
    clone = rds_ops.cluster(rds, n.aurora_clone)
    if not clone.get("HttpEndpointEnabled"):
        rds.enable_http_endpoint(ResourceArn=clone["DBClusterArn"])
    # The clone keeps the source's master user and password.
    secret = (clone.get("MasterUserSecret") or source["MasterUserSecret"])["SecretArn"]
    return DataApiSql(ctx.client("rds-data"), clone["DBClusterArn"], secret)


def backtrack(ctx, tl, good):
    rds, n = ctx.rds, ctx.names
    t0 = tl.step("backtrack-db-cluster requested", backtrack_to=iso(good))
    bid = rds.backtrack_db_cluster(DBClusterIdentifier=n.aurora_cluster, BacktrackTo=good)["BacktrackIdentifier"]
    while True:
        bt = [b for b in rds.describe_db_cluster_backtracks(DBClusterIdentifier=n.aurora_cluster)["DBClusterBacktracks"]
              if b["BacktrackIdentifier"] == bid][0]
        if bt["Status"] in ("COMPLETED", "FAILED"):
            break
        time.sleep(BACKTRACK_POLL_S)
    tl.step(f"Backtrack {bt['Status']}", seconds_since_request=int((utcnow() - t0).total_seconds()),
            backtrack_to=bt.get("BacktrackTo"), backtracked_from=bt.get("BacktrackedFrom"))
    if bt["Status"] != "COMPLETED":
        raise SystemExit("Backtrack failed")


def main():
    p = base_parser(__doc__)
    p.add_argument("--clone-first", action="store_true",
                   help="keep the attacked state in a copy-on-write clone before backtracking")
    p.add_argument("--backtrack-window", type=int, default=3600, help="target backtrack window in seconds (max 259200)")
    p.add_argument("--min-acu", type=float, default=0.5)
    p.add_argument("--max-acu", type=float, default=2.0)
    p.add_argument("--engine-version", help="Aurora MySQL version (default: the Region default)")
    args = p.parse_args()
    ctx = Context(args)
    out = ctx.outputs()
    if args.clone_first and rds_ops.exists(rds_ops.cluster, ctx.rds, ctx.names.aurora_clone):
        raise SystemExit(f"Clone {ctx.names.aurora_clone} already exists from an earlier run. Run 99_cleanup.py first.")
    tl = Timeline("aurora-backtrack" + ("-clone-first" if args.clone_first else ""), args.results_dir)

    c = create_cluster(ctx, tl, args, out)
    wait_backtrackable(ctx.rds, ctx.names.aurora_cluster)
    db = DataApiSql(ctx.client("rds-data"), c["DBClusterArn"], c["MasterUserSecret"]["SecretArn"])

    for sql in ("CREATE DATABASE IF NOT EXISTS drill", "DROP TABLE IF EXISTS drill.orders",
                "DROP TABLE IF EXISTS drill.ransom_note",
                "CREATE TABLE drill.orders(id INT PRIMARY KEY, v VARCHAR(20))",
                "INSERT INTO drill.orders VALUES (1,'good'),(2,'good'),(3,'good')"):
        db.query(sql)
    tl.step("Known-good rows written", rows=db.query("SELECT * FROM drill.orders ORDER BY id"))
    time.sleep(SETTLE_BEFORE_GOOD_POINT_S)
    good = tl.step("Good point in time recorded")
    time.sleep(ATTACK_DELAY_S)

    for sql in ("UPDATE drill.orders SET v='ENCRYPTED'", "CREATE TABLE drill.ransom_note(msg VARCHAR(80))",
                "INSERT INTO drill.ransom_note VALUES ('simulated ransom note')", "DROP TABLE drill.orders"):
        db.query(sql)
    tl.step("Simulated attack done: rows overwritten, table dropped, ransom note added", tables=tables(db))

    clone_db = make_clone(ctx, tl, args, out, c) if args.clone_first else None
    backtrack(ctx, tl, good)

    rows = db.query("SELECT * FROM drill.orders ORDER BY id")
    tl.check("Original cluster: orders table restored with 3 good rows",
             len(rows) == 3 and all(r["v"] == "good" for r in rows), str(rows))
    tl.check("Original cluster: ransom note gone", "ransom_note" not in tables(db), str(tables(db)))
    if clone_db:
        ct = tables(clone_db)
        tl.check("Clone keeps the attacked state (ransom note present, orders dropped)",
                 "ransom_note" in ct and "orders" not in ct, str(ct))

    tl.step("RDS cluster events", events=rds_ops.events(ctx.rds, "db-cluster", ctx.names.aurora_cluster, tl.started))
    print(f"\nTimeline: {tl.save()}")
    print("Resources are kept. Run 99_cleanup.py when you no longer need them.")
    raise SystemExit(0 if tl.all_passed() else 1)


if __name__ == "__main__":
    main()
