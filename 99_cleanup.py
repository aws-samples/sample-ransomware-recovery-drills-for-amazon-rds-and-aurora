#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Delete everything this sample created for one stack: databases (no final snapshot), their
automated backups, tagged manual snapshots, the MariaDB secret, the SQL runner function and its log
group, and finally the CloudFormation stack. Only resources tagged drill-stack=<stack> and
purpose=ransomware-recovery-drill are touched. Without --yes it only prints the plan. Run with --help.
"""
import time

from drills import rds_ops
from drills.cleanup import lambda_enis, plan
from drills.context import Context, base_parser
from drills.settings import ENI_POLL_S, INSTANCE_POLL_S


def wait_gone(rds, kind, idents, timeout_s=3600):
    fetch = rds_ops.instance if kind == "instance" else rds_ops.cluster
    deadline = time.monotonic() + timeout_s
    for ident in idents:
        while rds_ops.exists(fetch, rds, ident):
            if time.monotonic() > deadline:
                raise SystemExit(f"timed out waiting for {ident} to be deleted")
            time.sleep(INSTANCE_POLL_S)
        print(f"  deleted {ident}")


def delete_instances(rds, idents):
    for ident in idents:
        print(f"Deleting DB instance {ident}")
        rds.delete_db_instance(DBInstanceIdentifier=ident, SkipFinalSnapshot=True, DeleteAutomatedBackups=True)
    wait_gone(rds, "instance", idents)


def delete_aurora_instances(rds, idents):
    for ident in idents:
        print(f"Deleting Aurora instance {ident}")
        rds.delete_db_instance(DBInstanceIdentifier=ident)
    wait_gone(rds, "instance", idents)


def main():
    p = base_parser(__doc__)
    p.add_argument("--yes", action="store_true", help="actually delete (otherwise print the plan only)")
    p.add_argument("--keep-stack", action="store_true", help="delete databases but keep the network and function")
    p.add_argument("--force-delete-secret", action="store_true",
                   help="delete the secret immediately instead of after the 7-day recovery window")
    args = p.parse_args()
    ctx = Context(args)
    rds, n = ctx.rds, ctx.names
    todo = plan(rds, n.stack)
    print("Plan:")
    for group, items in todo.items():
        print(f"  {group}: {', '.join(items) if items else '-'}")
    print(f"  secret: {n.mariadb_secret}\n  function: {n.function}\n  log group: {n.log_group}")
    print(f"  stack: {'(kept)' if args.keep_stack else n.stack}")
    if not args.yes:
        print("\nNothing deleted. Re-run with --yes to delete the resources above.")
        return

    delete_instances(rds, todo["read_replicas"])
    delete_aurora_instances(rds, todo["aurora_instances"])
    delete_instances(rds, todo["instances"])
    for ident in todo["aurora_clusters"]:
        print(f"Deleting Aurora cluster {ident}")
        rds.delete_db_cluster(DBClusterIdentifier=ident, SkipFinalSnapshot=True, DeleteAutomatedBackups=True)
    wait_gone(rds, "cluster", todo["aurora_clusters"])
    for sid in todo["snapshots"]:
        print(f"Deleting snapshot {sid}")
        rds.delete_db_snapshot(DBSnapshotIdentifier=sid)
    for sid in todo["cluster_snapshots"]:
        print(f"Deleting cluster snapshot {sid}")
        rds.delete_db_cluster_snapshot(DBClusterSnapshotIdentifier=sid)

    sm = ctx.client("secretsmanager")
    try:
        kw = {"ForceDeleteWithoutRecovery": True} if args.force_delete_secret else {"RecoveryWindowInDays": 7}
        sm.delete_secret(SecretId=n.mariadb_secret, **kw)
        print(f"Deleted secret {n.mariadb_secret}")
    except sm.exceptions.ResourceNotFoundException:
        pass
    except sm.exceptions.InvalidRequestException as exc:
        if "marked for deletion" not in str(exc):
            raise
        print(f"Secret {n.mariadb_secret} is already scheduled for deletion")

    if args.keep_stack:
        print("Done (stack kept).")
        return
    cfn = ctx.client("cloudformation")
    try:
        vpc_id = ctx.outputs().get("VpcId")
    except cfn.exceptions.ClientError as exc:
        if "does not exist" not in str(exc):
            raise
        vpc_id = None
    lam, logs = ctx.client("lambda"), ctx.client("logs")
    try:
        lam.delete_function(FunctionName=n.function)
        print(f"Deleted function {n.function}")
    except lam.exceptions.ResourceNotFoundException:
        pass
    try:
        logs.delete_log_group(logGroupName=n.log_group)
        print(f"Deleted log group {n.log_group}")
    except logs.exceptions.ResourceNotFoundException:
        pass
    if vpc_id is None:
        print(f"Stack {n.stack} does not exist. Done.")
        return
    release_lambda_enis(ctx.client("ec2"), vpc_id, n.function)
    print(f"Deleting stack {n.stack}")
    cfn.delete_stack(StackName=n.stack)
    cfn.get_waiter("stack_delete_complete").wait(StackName=n.stack, WaiterConfig={"Delay": 30, "MaxAttempts": 120})
    print("Done.")


def release_lambda_enis(ec2, vpc_id, function_name, timeout_s=3600):
    """Wait until the deleted function's network interfaces are gone, deleting detached ones."""
    print("Waiting for the SQL runner's network interfaces to be released (this can take tens of minutes)")
    deadline = time.monotonic() + timeout_s
    while True:
        enis = ec2.describe_network_interfaces(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])["NetworkInterfaces"]
        detached, in_use = lambda_enis(enis, function_name)
        for eni in detached:
            try:
                ec2.delete_network_interface(NetworkInterfaceId=eni)
                print(f"  deleted detached network interface {eni}")
            except ec2.exceptions.ClientError as exc:
                if exc.response["Error"]["Code"] != "InvalidNetworkInterfaceID.NotFound":
                    raise
        if not detached and not in_use:
            return
        if time.monotonic() > deadline:
            raise SystemExit(f"network interfaces still in use after {timeout_s}s: {in_use}")
        time.sleep(ENI_POLL_S)


if __name__ == "__main__":
    main()
