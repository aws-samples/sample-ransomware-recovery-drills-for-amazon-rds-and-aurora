# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Names, tags and constants shared by all drills."""
import re

PURPOSE_TAG = ("purpose", "ransomware-recovery-drill")
STACK_TAG_KEY = "drill-stack"
SECRET_PREFIX = "ransomware-drill/"  # nosec B105 - secret name prefix, not a password
DEFAULT_STACK = "ransomware-drill"
STACK_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{2,29}$")
RDS_CA_BUNDLE_URL = "https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem"
# PyMySQL for the SQL runner, as the pure-Python wheel from PyPI. The SHA-256 is the one PyPI publishes
# for this file; 01_deploy.py refuses to package anything else. Keep the version in step with
# lambda_sql_runner/requirements.txt (a unit test checks this).
PYMYSQL_WHEEL_URL = ("https://files.pythonhosted.org/packages/a3/60/acffa1e7261fdc68fadf6f196b66058e03dcb3df239f2c0acbfd11165845/"
                     "pymysql-1.2.4-py3-none-any.whl")
PYMYSQL_WHEEL_SHA256 = "e169bed906168fffd0088925f45b3df024c2775c6fd128da0df773d47c458840"
LAMBDA_RUNTIME = "python3.13"

# Polling and pacing intervals (seconds). The drills wait on AWS state changes and on the clock.
ROLE_PROPAGATION_WAIT_S = 10   # new IAM role not yet assumable by Lambda
BACKTRACK_POLL_S = 5
CLUSTER_POLL_S = 20
INSTANCE_POLL_S = 20
SNAPSHOT_POLL_S = 30
ENI_POLL_S = 30
SETTLE_BEFORE_GOOD_POINT_S = 5  # let the known-good writes commit before recording the good point
ATTACK_DELAY_S = 60            # gap between the good point (or last good batch) and the simulated attack
PROMOTE_SETTLE_S = 30          # status changes from available a few seconds after promote is requested


class Names:
    """Resource names derived from the CloudFormation stack name."""

    def __init__(self, stack):
        if not STACK_NAME_RE.match(stack) or "--" in stack or stack.endswith("-"):
            raise ValueError("stack name must be 3-30 characters: lowercase letters, digits and single hyphens, "
                             "starting with a letter")
        self.stack = stack
        self.function = f"{stack}-sql-runner"
        self.log_group = f"/aws/lambda/{stack}-sql-runner"
        self.mariadb_secret = f"{SECRET_PREFIX}{stack}-mariadb"
        self.aurora_cluster = f"{stack}-bt"
        self.aurora_instance = f"{stack}-bt-1"
        self.aurora_clone = f"{stack}-bt-clone"
        self.aurora_clone_instance = f"{stack}-bt-clone-1"
        self.mdb_source = f"{stack}-mdb-src"
        self.mdb_replica = f"{stack}-mdb-replica"
        self.pitr_source = f"{stack}-pitr"
        self.pitr_far = f"{stack}-pitr-far"
        self.pitr_near = f"{stack}-pitr-near"

    def tags(self):
        """Tags in the RDS / Lambda list format."""
        return [{"Key": PURPOSE_TAG[0], "Value": PURPOSE_TAG[1]}, {"Key": STACK_TAG_KEY, "Value": self.stack}]

    def tag_map(self):
        return {t["Key"]: t["Value"] for t in self.tags()}
