# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Pure helpers for the snapshot-frequency PITR drill (kept separate so they are unit tested)."""
import datetime as dt

OFFSET = dt.timedelta(minutes=5)
MARKER_INTERVAL_S = 30


def restore_targets(second_snapshot_time):
    """Far target: 5 minutes before the second snapshot, so the closest earlier snapshot is the first one.
    Near target: 5 minutes after the second snapshot, so only a few minutes of logs are replayed."""
    t = second_snapshot_time.replace(microsecond=0)
    return t - OFFSET, t + OFFSET


def marker_ok(last_marker, target, interval_s=MARKER_INTERVAL_S):
    """The restored database's newest marker must fall within two marker intervals before the target,
    or within the target second itself. Restore times have whole-second precision and binary log event
    timestamps are whole seconds, so a transaction committed during the target second can be included
    (observed: a marker 0.86 seconds after the target time was present after the restore)."""
    if last_marker is None:
        return False
    if last_marker.tzinfo is None:
        last_marker = last_marker.replace(tzinfo=dt.timezone.utc)
    gap = (target - last_marker).total_seconds()
    return -1 < gap <= 2 * interval_s


def snapshots_between(snapshots, start, end):
    """Snapshots (any type) whose create time falls in [start, end); used to warn when an automated
    snapshot lands inside the replay window and would change what the drill measures."""
    return [s for s in snapshots if s.get("SnapshotCreateTime") and start <= s["SnapshotCreateTime"] < end]


def backup_window_far_from(now):
    """A 30-minute preferred backup window about 12 hours away, so no automated snapshot is taken mid-drill."""
    h = (now.hour + 12) % 24
    return f"{h:02d}:00-{h:02d}:30"


def parse_marker(value):
    if value is None:
        return None
    return dt.datetime.fromisoformat(value).replace(tzinfo=dt.timezone.utc)
