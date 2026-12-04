#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Drill: recover RDS for MariaDB from a simulated attack with a delayed read replica.

Creates a private MariaDB source and a read replica that applies changes --delay-seconds late. It
writes batch 1, waits until the replica has applied it, writes batch 2 shortly before the attack,
then overwrites and drops the table on the source. The drill immediately stops replication on the
replica, records what the replica holds, and promotes the replica. Expected outcome: the replica is
not attacked, but writes made inside the last delay window (batch 2) are missing. Resources are kept
until you run 99_cleanup.py. Run with --help.
"""
import time

from drills import rds_ops
from drills.context import Context, base_parser
from drills.settings import ATTACK_DELAY_S, PROMOTE_SETTLE_S
from drills.timeline import Timeline, utcnow


def create_source(ctx, tl, args, out, password):
    rds, n = ctx.rds, ctx.names
    if rds_ops.exists(rds_ops.instance, rds, n.mdb_source):
        tl.step("Source already exists, reusing it", instance=n.mdb_source)
    else:
        rds.create_db_instance(
            DBInstanceIdentifier=n.mdb_source, Engine="mariadb", EngineVersion=args.engine_version,
            DBInstanceClass=args.instance_class, AllocatedStorage=20, StorageType="gp3", StorageEncrypted=True,
            MasterUsername="drilladmin", MasterUserPassword=password, DBSubnetGroupName=out["DbSubnetGroupName"],
            VpcSecurityGroupIds=[out["DbSecurityGroupId"]], PubliclyAccessible=False, MultiAZ=False,
            BackupRetentionPeriod=1, DeletionProtection=False, Tags=n.tags())
        tl.step("create-db-instance requested (source)", instance=n.mdb_source, engine_version=args.engine_version)
    tl.step("Source available", waited_s=rds_ops.wait_instance_status(rds, n.mdb_source))


def main():
    p = base_parser(__doc__)
    p.add_argument("--delay-seconds", type=int, default=300, help="replication delay, 120 to 86400 (default 300)")
    p.add_argument("--instance-class", default="db.t4g.small")
    p.add_argument("--engine-version", default="10.11", help="MariaDB 10.6 or later (default 10.11)")
    args = p.parse_args()
    if not 120 <= args.delay_seconds <= 86400:
        p.error("--delay-seconds must be between 120 and 86400")
    ctx = Context(args)
    out, n, rds = ctx.outputs(), ctx.names, ctx.rds
    if rds_ops.exists(rds_ops.instance, rds, n.mdb_replica):
        raise SystemExit(f"{n.mdb_replica} already exists from an earlier run. Run 99_cleanup.py first.")
    tl = Timeline("mariadb-delayed-replica", args.results_dir)
    sql = ctx.lambda_sql()

    create_source(ctx, tl, args, out, ctx.ensure_mariadb_secret())
    src = rds_ops.endpoint(rds, n.mdb_source)
    sql.run(*src, [f"CALL mysql.rds_set_configuration('target delay', {int(args.delay_seconds)})"])
    tl.step("target delay set on source", configuration=sql.query(*src, "CALL mysql.rds_show_configuration"))

    t0 = utcnow()
    rds.create_db_instance_read_replica(DBInstanceIdentifier=n.mdb_replica, SourceDBInstanceIdentifier=n.mdb_source,
                                        DBInstanceClass=args.instance_class, PubliclyAccessible=False,
                                        VpcSecurityGroupIds=[out["DbSecurityGroupId"]], Tags=n.tags())
    tl.step("create-db-instance-read-replica requested", instance=n.mdb_replica)
    rds_ops.wait_instance_status(rds, n.mdb_replica)
    rep = rds_ops.endpoint(rds, n.mdb_replica)
    status = sql.query(*rep, "SHOW SLAVE STATUS")[0]
    tl.step("Replica available", seconds_since_request=int((utcnow() - t0).total_seconds()),
            **{k: status.get(k) for k in ("Slave_IO_Running", "Slave_SQL_Running", "SQL_Delay", "Using_Gtid")})

    gtid = "SELECT @@gtid_binlog_pos AS gtid"
    res, _ = sql.run(*src, ["CREATE DATABASE IF NOT EXISTS drill", "DROP TABLE IF EXISTS drill.orders",
                            "CREATE TABLE drill.orders(id INT PRIMARY KEY, v VARCHAR(20), batch VARCHAR(10))",
                            "INSERT INTO drill.orders VALUES (1,'good','batch1'),(2,'good','batch1')", gtid])
    tl.step("Batch 1 written on source", gtid=res[-1][0]["gtid"])
    wait = args.delay_seconds + 60
    tl.step(f"Waiting {wait}s so the replica applies batch 1")
    time.sleep(wait)

    res, _ = sql.run(*src, ["INSERT INTO drill.orders VALUES (3,'good','batch2'),(4,'good','batch2')", gtid])
    tl.step("Batch 2 written on source (last good writes)", gtid=res[-1][0]["gtid"])
    time.sleep(ATTACK_DELAY_S)

    res, _ = sql.run(*src, ["UPDATE drill.orders SET v='ENCRYPTED'", "DROP TABLE drill.orders", gtid])
    tl.step("Simulated attack done on source: rows overwritten, table dropped", gtid=res[-1][0]["gtid"])

    t1 = utcnow()
    sql.run(*rep, ["CALL mysql.rds_stop_replication"])
    tl.step("Replication stopped on the delayed replica", seconds=int((utcnow() - t1).total_seconds()))
    res, _ = sql.run(*rep, ["SELECT @@gtid_slave_pos AS applied", "SELECT * FROM drill.orders ORDER BY id"])
    rows = res[1]
    tl.step("Replica contents after stop", applied_gtid=res[0][0]["applied"], rows=rows)
    tl.check("Replica was not attacked (no ENCRYPTED rows, table present)",
             rows and all(r["v"] == "good" for r in rows), str(rows))
    tl.check("Batch 1 is on the replica", {1, 2} <= {r["id"] for r in rows}, str([r["id"] for r in rows]))
    batch2_lost = not ({3, 4} & {r["id"] for r in rows})
    tl.step("Observation: batch 2 (written inside the delay window) is " + ("missing" if batch2_lost else "present"))

    t2 = utcnow()
    rds.promote_read_replica(DBInstanceIdentifier=n.mdb_replica, BackupRetentionPeriod=1)
    tl.step("promote-read-replica requested")
    time.sleep(PROMOTE_SETTLE_S)
    rds_ops.wait_instance_status(rds, n.mdb_replica)
    tl.step("Promoted instance available", seconds_since_request=int((utcnow() - t2).total_seconds()))
    res, _ = sql.run(*rep, ["SELECT @@read_only AS ro", "SELECT * FROM drill.orders ORDER BY id"])
    tl.check("Promoted instance is writable", res[0][0]["ro"] == 0, str(res[0]))
    tl.check("Promoted instance holds the pre-attack batch 1 rows",
             {1, 2} <= {r["id"] for r in res[1]} and all(r["v"] == "good" for r in res[1]), str(res[1]))

    tl.step("RDS events for the replica", events=rds_ops.events(rds, "db-instance", n.mdb_replica, tl.started))
    print(f"\nTimeline: {tl.save()}")
    print("Resources are kept. Run 99_cleanup.py when you no longer need them.")
    raise SystemExit(0 if tl.all_passed() else 1)


if __name__ == "__main__":
    main()
