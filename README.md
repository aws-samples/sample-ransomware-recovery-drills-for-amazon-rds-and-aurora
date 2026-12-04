# Ransomware recovery drills for Amazon RDS for MariaDB and Amazon Aurora MySQL

This sample runs timed, repeatable drills that answer one question: if an attacker overwrites or
drops your data, how fast can you get the database back to the moment before the attack, and what do
you lose? Each drill creates its own databases in a private network, writes known-good data, simulates
the attack, recovers, checks the result, and writes a timestamped timeline you can keep as evidence.

> **Note:** This is sample code, for non-production usage. You should work with your security and
> legal teams to meet your organizational security, regulatory and compliance requirements before
> deployment.

A Chinese version of this guide is in [README.zh-CN.md](README.zh-CN.md).

Contents:
- [Use case](#use-case)
- [The drills](#the-drills)
- [Architecture](#architecture)
- [Prerequisites](#prerequisites)
- [IAM permissions](#iam-permissions)
- [Quick start](#quick-start)
- [What the timelines contain](#what-the-timelines-contain)
- [Example results](#example-results)
- [Costs](#costs)
- [Cleanup](#cleanup)
- [Security considerations](#security-considerations)
- [Limitations](#limitations)
- [Testing](#testing)
- [Security](#security)
- [License](#license)

## Use case

Multi-AZ deployments and read replicas protect against hardware and Availability Zone failures, but
not against ransomware: an `UPDATE` or `DROP TABLE` on the primary reaches the standby and the
replicas within seconds. Recovery then depends on backups, and a point-in-time restore (PITR) of a
large RDS instance can take hours because RDS restores the closest snapshot and replays transaction
logs up to the target time.

Teams that run attack-and-defense exercises need numbers for their own data, not estimates. These
drills measure three recovery options side by side:

| Option | Engine | What the drill shows |
|---|---|---|
| Aurora Backtrack | Aurora MySQL | Rewinds the cluster in place, without a new cluster. Optional copy-on-write clone keeps the attacked state for forensics. |
| Delayed read replica | RDS for MariaDB | The replica is not attacked, but writes from the last delay window are lost. |
| Snapshot frequency | RDS for MariaDB | How much a recent snapshot shortens PITR on a database of the size you choose. |

## The drills

| Script | Drill | Measured duration (see [Example results](#example-results)) |
|---|---|---|
| `01_deploy.py` | Deploys the private network and the SQL runner function (no databases) | 3.5 to 4.5 minutes; about 10 seconds when re-run on an existing stack |
| `02_drill_aurora_backtrack.py` | Aurora MySQL Serverless v2 with Backtrack. Add `--clone-first` to clone the attacked cluster before rewinding. | About 9 minutes; 18 to 19 minutes with `--clone-first` |
| `03_drill_mariadb_delayed_replica.py` | RDS for MariaDB source plus a delayed read replica; stop replication, promote | About 28 minutes with `--delay-seconds 300` |
| `04_drill_mariadb_pitr_snapshot_frequency.py` | Optional and long: two PITRs of the same instance, one far from a snapshot and one just after a snapshot | About 7.5 hours with the defaults (52.5 GB); about 2 hours with `--target-gb 5 --write-minutes 30 --storage-gb 50` |
| `99_cleanup.py` | Deletes only the resources tagged for your stack | 35 to 50 minutes after the drills; about 13 minutes with `--keep-stack` |

Drill details:

**02 Aurora Backtrack.** Backtrack can only be enabled when a cluster is created or restored from a
snapshot, so the drill creates a new cluster with `BacktrackWindow` set. It writes three rows, records
a good point in time, then overwrites every row, adds a ransom-note table and drops the original
table. It calls `BacktrackDBCluster` to the good point and checks that the table and rows are back
and the ransom note is gone. With `--clone-first` it first creates a copy-on-write clone of the
attacked cluster and checks afterwards that the clone still holds the attacked state.

**03 MariaDB delayed replica.** The drill sets `target delay` on the source with
`mysql.rds_set_configuration`, then creates the read replica. Batch 1 is written well before the
attack and batch 2 one minute before it. After the attack the drill immediately runs
`mysql.rds_stop_replication` on the replica, records what it holds, and promotes the replica.

**04 PITR snapshot frequency.** One instance gets about `--target-gb` of generated data, snapshot S1,
`--write-minutes` of steady writes with a timestamp marker every 30 seconds, and snapshot S2. The
drill restores two copies at the same time: one 5 minutes before S2 (RDS must start from S1 and
replay the whole write period) and one 5 minutes after S2 (RDS starts from S2). The source's
preferred backup window is set about 12 hours away so that an automated snapshot does not land in
the middle; the drill warns if one does.

## Architecture

```
Operator workstation (Python + boto3)
  |-- CloudFormation, RDS, Lambda, Secrets Manager APIs
  |-- RDS Data API  ------------------------------->  Aurora MySQL cluster (private subnets)
  '-- lambda:Invoke  -> SQL runner Lambda function (in the VPC)
                           |-- TLS, port 3306 ----->  RDS for MariaDB instances (private subnets)
                           '-- HTTPS ------------->  Secrets Manager interface endpoint
```

- `infra/network.yaml` creates a VPC with two private subnets and no internet gateway or NAT gateway,
  a DB subnet group, three security groups (databases accept 3306 only from the runner; the endpoint
  accepts 443 only from the runner; the runner may only reach those two), a Secrets Manager interface
  endpoint, and the runner's IAM role.
- No database is publicly accessible. Aurora is reached through the
  [RDS Data API](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/data-api.html), which
  needs no network path. RDS for MariaDB has no Data API, so `01_deploy.py` packages a small Lambda
  function (`lambda_sql_runner/handler.py`, PyMySQL, and the Amazon RDS CA bundle) that runs SQL
  inside the VPC over verified TLS.
- The Aurora cluster uses a master password managed by Secrets Manager. The MariaDB drills use their
  own secret (`ransomware-drill/<stack>-mariadb`), because RDS for MariaDB rejects read replica
  creation when the source uses `ManageMasterUserPassword`.

## Prerequisites

- An AWS account you are allowed to run tests in, and an AWS Region where all of these are available:
  Aurora Backtrack (not every Region supports it; see the
  [Region table](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/AuroraMySQL.Managing.Backtrack.html#AuroraMySQL.Managing.Backtrack.Availability)),
  Aurora Serverless v2, RDS for MariaDB 10.6 or later, and AWS Lambda.
- Python 3.10 or later and `pip`. The deploy step downloads the PyMySQL wheel from PyPI (it checks the
  SHA-256 pinned in `drills/settings.py`) and the
  [Amazon RDS CA bundle](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/UsingWithRDS.SSL.html).
- Credentials for the account (environment, profile, or AWS IAM Identity Center).

## IAM permissions

The operator who runs the drills holds no IAM write permissions. An administrator deploys
[`infra/operator-prerequisites.yaml`](infra/operator-prerequisites.yaml) once per account. It creates:

- `RansomwareDrillCfnRole`, a CloudFormation service role. `01_deploy.py --cfn-role-arn` passes it to
  CloudFormation, which uses it to create, update and delete the drill network stack.
- `RansomwareDrillRunnerBoundary`, a permissions boundary. The service role can create or change roles
  only under `role/ransomware-drill-*`, only while they carry this boundary, and it cannot remove a
  boundary. Every role created through the drill stack is therefore capped at what the SQL runner needs.

[`docs/iam-policy.example.json`](docs/iam-policy.example.json) is an example operator policy for the
default stack name `ransomware-drill`. Replace the account ID and Region before use, and the
`ransomware-drill` names if you use `--stack-name`. It lists only the actions the scripts call:

- CloudFormation: `CreateStack` and `UpdateStack` only with `RansomwareDrillCfnRole`
  (`cloudformation:RoleArn` condition), `DescribeStacks`, `DeleteStack`; `iam:PassRole` of that role to
  CloudFormation and of the stack's runner role to Lambda. No other IAM action.
- RDS: describe actions on all resources in the Region; create, restore, promote, backtrack, snapshot,
  delete, `EnableHttpEndpoint` and `AddTagsToResource` only on `db:`, `cluster:`, `snapshot:` and
  `cluster-snapshot:ransomware-drill-*`, using the drill subnet group and the default parameter and
  option groups. `rds-data:ExecuteStatement` on the drill clusters.
- Secrets Manager: create, read, delete and restore `ransomware-drill/*`; create and read the Aurora-managed
  secret only when its `aws:rds:primaryDBClusterArn` tag names a drill cluster; `GetRandomPassword`.
  `kms:DescribeKey`, which RDS needs to create the managed secret.
- Lambda and CloudWatch Logs: create, update, read, invoke and delete `ransomware-drill-*`; tag it; delete
  its log group.
- EC2: describe network interfaces, subnets, security groups and VPCs, and delete detached network
  interfaces left by the runner. Lambda-created interfaces carry no tags, so this delete action is not
  scoped by tag.

The policy was tested in one Region with a role that had only this policy (and the account ID and
Region replaced): `01_deploy.py` (create and update), `02` with `--clone-first`, `03`, `04` with
`--target-gb 1 --write-minutes 15 --storage-gb 20`, `99_cleanup.py --keep-stack --yes` and
`99_cleanup.py --yes`. All checks passed.

The runner function's own role (in `infra/network.yaml`) has the AWS managed
`AWSLambdaVPCAccessExecutionRole` policy and a customer managed policy that allows only
`secretsmanager:GetSecretValue` on `ransomware-drill/*`.

## Quick start

Every script requires `--expected-account` and stops before making any change if your credentials
resolve to a different account. Use a test account.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

ACCOUNT=123456789012          # your test account
REGION=us-east-1              # a Region that supports Aurora Backtrack
COMMON="--expected-account $ACCOUNT --region $REGION"

# Once per account, by an administrator:
aws cloudformation deploy --region $REGION --stack-name ransomware-drill-operator-prereqs \
  --template-file infra/operator-prerequisites.yaml --capabilities CAPABILITY_NAMED_IAM

# As the operator:
python 01_deploy.py $COMMON \
  --cfn-role-arn arn:aws:iam::$ACCOUNT:role/RansomwareDrillCfnRole \
  --runner-permissions-boundary-arn arn:aws:iam::$ACCOUNT:policy/RansomwareDrillRunnerBoundary
python 02_drill_aurora_backtrack.py $COMMON --clone-first
python 03_drill_mariadb_delayed_replica.py $COMMON --delay-seconds 300
# Optional, the longest and most expensive drill (about 7.5 hours with these defaults):
python 04_drill_mariadb_pitr_snapshot_frequency.py $COMMON --target-gb 50 --write-minutes 120

python 99_cleanup.py $COMMON          # prints the plan
python 99_cleanup.py $COMMON --yes    # deletes
```

Add `--profile NAME` to use a named profile, and `--stack-name NAME` to run several independent
copies. Each drill script exits with status 0 only if all of its checks pass. Long drills should run
where the session will not be interrupted (for example in `tmux`, or on a host that will not sleep).

Run each drill once per stack; to repeat a drill, run `99_cleanup.py --keep-stack --yes` first.

## What the timelines contain

Each run writes `results/<drill>-<UTC time>/timeline.md` and `timeline.jsonl`: every step with its
UTC time and seconds since the start, the measured durations, the RDS events for the recovered
resource, and a PASS/FAIL table of checks. Timelines contain account IDs, ARNs and endpoints, so
`results/` is in `.gitignore`; review them before sharing.

## Example results

All numbers below come from one full run of these scripts in a test account, in the Asia Pacific
(Singapore) and US West (Oregon) Regions, with the parameters shown. Where both Regions ran a drill,
the range covers both. Drills 02 and 03 use a few rows of data. Your numbers will differ with data
size, write volume, instance class and storage.

| Drill | Measurement | Result |
|---|---|---|
| 02 | `BacktrackDBCluster` request to `COMPLETED`, rewinding 1 to 10 minutes of changes | 30 to 42 seconds |
| 02 `--clone-first` | Clone request to clone cluster available / clone instance available | 162 to 184 seconds / 519 to 524 seconds (about 9 minutes) |
| 03 `--delay-seconds 300` | `mysql.rds_stop_replication` | 1 second; replica not attacked |
| 03 | Writes made inside the delay window (batch 2) | Lost |
| 03 | `PromoteReadReplica` request to available (includes the automatic backup after promotion) | 272 to 274 seconds (about 4.5 minutes) |

Drill 04, `db.m6g.large`, far and near restores started at the same time:

| Measurement | Defaults (US West (Oregon)) | `--target-gb 5 --write-minutes 30 --storage-gb 50` (Singapore) |
|---|---|---|
| Generated data | 52.5 GB in about 21 minutes | 6.2 GB in about 2.5 minutes |
| Time to create each manual snapshot (S1, S2) | About 54 to 55 minutes | About 9 to 11.5 minutes |
| Logs the far restore replays after S1 | About 2 hours 50 minutes, about 1 hour 55 minutes of it under write load | About 34 minutes, about 25 minutes of it under write load |
| Far restore: request to "Restored from DB instance" event / to `available` | About 2 hours 8 minutes / about 3 hours 5 minutes | About 43 minutes / about 57 minutes |
| Near restore (about 5 minutes after S2): same measurements | About 13 minutes / about 27 minutes | About 15 minutes / about 30 minutes |
| Automatic backup after the restore, before `available` (far / near) | About 54 minutes / about 11 minutes | About 11 minutes / about 11 minutes |
| Newest marker in each restored database | 3 to 21 seconds before its target time | Within 10 seconds before its target time |

With 52.5 GB and two hours of writes, a restore that started from a snapshot taken 5 minutes earlier
was usable after about 27 minutes; one that had to replay the logs since a snapshot almost three
hours older took about 3 hours. In both runs the near restore finished much sooner, consistent with
RDS starting it from S2, a manual snapshot, as the
[re:Post Knowledge Center](https://repost.aws/knowledge-center/rds-mysql-pitr) describes (PITR
restores the most recent automated or manual backup, then applies transaction logs). The RDS events
do not name the snapshot a restore started from. The post-restore backup also took longer on the far
restore, which had more changes since the last snapshot.

## Costs

You pay for what the drills create while it exists. See
[Amazon RDS pricing](https://aws.amazon.com/rds/pricing/), [Aurora pricing](https://aws.amazon.com/rds/aurora/pricing/)
(including Backtrack change records and Data API requests), [AWS Lambda pricing](https://aws.amazon.com/lambda/pricing/),
[AWS PrivateLink pricing](https://aws.amazon.com/privatelink/pricing/) for the interface endpoint
(billed per hour per Availability Zone), and [Secrets Manager pricing](https://aws.amazon.com/secrets-manager/pricing/).

| Drill | Main billable resources |
|---|---|
| 01 | Interface endpoint in two Availability Zones (hourly while the stack exists) |
| 02 | Aurora Serverless v2 at 0.5 to 2 ACU, plus a second cluster with `--clone-first`; Backtrack change records |
| 03 | Two `db.t4g.small` instances with 20 GiB gp3 |
| 04 | Three `db.m6g.large` instances with 200 GiB gp3 each, two manual snapshots |

Drill 04 is the expensive one. Reduce `--target-gb`, `--write-minutes` and `--storage-gb` to make it
cheaper and shorter. At 6.2 GB the far and near restores still differed clearly (see Example results),
but the absolute times were much shorter than at 52.5 GB.

## Cleanup

```bash
python 99_cleanup.py --expected-account $ACCOUNT --region $REGION          # dry run
python 99_cleanup.py --expected-account $ACCOUNT --region $REGION --yes
```

The script deletes only resources tagged `purpose=ransomware-recovery-drill` and
`drill-stack=<stack>`: read replicas, Aurora instances and clusters, standalone instances (without a
final snapshot and with their automated backups), tagged manual snapshots, the MariaDB secret (after
a 7-day recovery window, or immediately with `--force-delete-secret`), the runner function and its log
group, and then the stack. Lambda can leave the function's network interfaces in the subnets after the
function is deleted, which blocks subnet and security group deletion; the script deletes detached
interfaces whose description names the runner function and waits for in-use ones before it deletes the
stack. In one run the interfaces were still there 18 minutes after the function was deleted. `--keep-stack` deletes only the databases and the secret.

## Security considerations

See [`docs/threat-model.md`](docs/threat-model.md) for the assets, trust boundaries, threats and
mitigations.

- The databases have no public endpoint, and the VPC has no internet path. Traffic to MariaDB uses TLS
  verified against the Amazon RDS CA bundle, including host name verification.
- The SQL runner accepts only hosts that look like Amazon RDS instance endpoints and only secrets
  under `ransomware-drill/`; its role can read nothing else. It is a test harness that runs whatever
  SQL its caller sends, so restrict `lambda:InvokeFunction` on it to the people running drills.
- Storage is encrypted with the AWS managed key. Deletion protection is off so cleanup can work; do
  not reuse these settings for production databases.
- The account guard (`--expected-account`) exists because drills create and delete databases; running
  one in the wrong account is the most likely mistake.
- The sample does not turn on VPC flow logs or AWS CloudTrail. Turn them on in your test account if you
  need an audit trail of the drills.
- Security is a shared responsibility between AWS and you; see the
  [AWS Shared Responsibility Model](https://aws.amazon.com/compliance/shared-responsibility-model/).
- This sample does not configure backup protection. For ransomware resilience, also consider copying
  backups to a separate account with [AWS Backup](https://docs.aws.amazon.com/aws-backup/latest/devguide/create-cross-account-backup.html)
  and [AWS Backup Vault Lock](https://docs.aws.amazon.com/aws-backup/latest/devguide/vault-lock.html),
  and check the [feature availability table](https://docs.aws.amazon.com/aws-backup/latest/devguide/backup-feature-availability.html)
  for your resource type (for example, logically air-gapped vaults support Aurora but not RDS DB instances).

## Limitations

- Drill 02 needs a Region and Aurora MySQL version that support Backtrack. Backtrack rewinds the
  whole cluster, has a maximum window of 72 hours, cannot be added to an existing cluster, and on clusters
  with binary logging enabled a backtrack typically fails unless forced (forcing breaks downstream replication).
- Drill 03 cannot recover writes made inside the delay window; the drill shows the gap rather than
  closing it. Whether a promoted instance accepts connections before it reports `available` is not
  measured.
- Drill 04 compares two restores of one instance. It does not test overlapping hourly snapshots (at
  52.5 GB each manual snapshot took about 55 minutes), and it does not measure whether an instance
  accepts connections while it is in the post-restore backup.
- The data and write patterns are synthetic. Use the timings to compare options, then repeat the
  drills against a copy of your own data before you rely on a recovery time.

## Testing

Unit tests run offline and need no AWS credentials:

```bash
pip install -r requirements-dev.txt
python -m pytest
```

## Security

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
