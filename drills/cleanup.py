# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Find and delete only the resources this sample created, identified by the drill-stack tag."""
from drills.settings import PURPOSE_TAG, STACK_TAG_KEY


def is_ours(tag_list, stack):
    tags = {t["Key"]: t["Value"] for t in tag_list or []}
    return tags.get(STACK_TAG_KEY) == stack and tags.get(PURPOSE_TAG[0]) == PURPOSE_TAG[1]


def _paged(client, op, key, **kw):
    for page in client.get_paginator(op).paginate(**kw):
        yield from page[key]


def lambda_enis(enis, function_name):
    """Split the VPC's network interfaces created for the SQL runner into (detached, in_use) ID lists.

    Lambda names its interfaces "AWS Lambda VPC ENI-<function name>". After the function is deleted
    they can stay in the subnets for a while and block subnet and security group deletion. Only
    interfaces with that exact description prefix are returned."""
    prefix = f"AWS Lambda VPC ENI-{function_name}"
    ours = [e for e in enis if (e.get("Description") or "").startswith(prefix)]
    detached = [e["NetworkInterfaceId"] for e in ours if e.get("Status") == "available"]
    in_use = [e["NetworkInterfaceId"] for e in ours if e.get("Status") != "available"]
    return detached, in_use


def plan(rds, stack):
    """Return a dict of resource identifiers to delete, in dependency-safe groups."""
    instances = [i for i in _paged(rds, "describe_db_instances", "DBInstances") if is_ours(i.get("TagList"), stack)]
    clusters = [c for c in _paged(rds, "describe_db_clusters", "DBClusters") if is_ours(c.get("TagList"), stack)]
    snapshots = [s for s in _paged(rds, "describe_db_snapshots", "DBSnapshots", SnapshotType="manual")
                 if is_ours(s.get("TagList"), stack)]
    cluster_snaps = [s for s in _paged(rds, "describe_db_cluster_snapshots", "DBClusterSnapshots", SnapshotType="manual")
                     if is_ours(s.get("TagList"), stack)]
    replicas = [i["DBInstanceIdentifier"] for i in instances if i.get("ReadReplicaSourceDBInstanceIdentifier")]
    cluster_members = [i["DBInstanceIdentifier"] for i in instances if i.get("DBClusterIdentifier")]
    standalone = [i["DBInstanceIdentifier"] for i in instances
                  if i["DBInstanceIdentifier"] not in replicas and i["DBInstanceIdentifier"] not in cluster_members]
    return {
        "read_replicas": replicas,
        "aurora_instances": cluster_members,
        "instances": standalone,
        "aurora_clusters": [c["DBClusterIdentifier"] for c in clusters],
        "snapshots": [s["DBSnapshotIdentifier"] for s in snapshots],
        "cluster_snapshots": [s["DBClusterSnapshotIdentifier"] for s in cluster_snaps],
    }
