# Threat model

This document covers the security surface of the sample: what it creates, who can use it, what can go
wrong, and what the code does about it. It is written for reviewers and for anyone who adapts the
sample. The sample is for non-production test accounts.

## Scope and assets

| Asset | Where | Why it matters |
|---|---|---|
| Drill databases (Aurora MySQL cluster and clone, RDS for MariaDB instances, PITR copies) | Private subnets of the drill VPC | Contain only synthetic data, but can be read, changed or deleted by anyone with access |
| MariaDB master password | Secrets Manager secret `ransomware-drill/<stack>-mariadb` | Full control of the MariaDB drill instances |
| Aurora master password | Secret managed by Aurora (`ManageMasterUserPassword`) | Full control of the Aurora drill cluster |
| SQL runner Lambda function `<stack>-sql-runner` and its role | Drill VPC | Runs any SQL it is sent against the MariaDB drill instances |
| Operator credentials | Operator workstation | Create and delete drill databases, stacks and secrets; no IAM write actions |
| CloudFormation service role and runner permissions boundary | `infra/operator-prerequisites.yaml`, deployed once by an administrator | Cap what the drill stack can create in IAM |
| Drill timelines in `results/` | Operator workstation | Contain account ID, ARNs, endpoints and timings |

Out of scope: production databases, backup protection (cross-account copies, AWS Backup Vault Lock),
and the security of the operator workstation itself.

## Trust boundaries and data flows

1. Operator workstation → AWS APIs (CloudFormation, RDS, RDS Data API, Lambda, Secrets Manager, STS)
   over HTTPS with the operator's credentials.
2. Operator → `lambda:InvokeFunction` on the SQL runner, passing a host, a port, a secret name and SQL.
3. SQL runner → Secrets Manager through an interface VPC endpoint (HTTPS, port 443).
4. SQL runner → MariaDB instances over TLS on port 3306, with the server certificate and host name
   verified against the Amazon RDS CA bundle.
5. `01_deploy.py` → the internet: downloads the PyMySQL wheel from PyPI (fixed URL and SHA-256) and the
   Amazon RDS CA bundle from `https://truststore.pki.rds.amazonaws.com/`.

## Threats and mitigations

| # | Threat | Mitigation in the sample | Residual risk and operator action |
|---|---|---|---|
| T1 | Drill runs in the wrong account and creates or deletes resources there | Every script requires `--expected-account` and stops before any change when `sts:GetCallerIdentity` returns a different account | Use a dedicated test account |
| T2 | Cleanup deletes resources that the sample did not create | `99_cleanup.py` only selects resources tagged both `purpose=ransomware-recovery-drill` and `drill-stack=<stack>`; it prints the plan and deletes nothing without `--yes`; it only deletes network interfaces whose description names the stack's runner function | Anyone who can tag resources can make them look like drill resources; review the printed plan |
| T3 | Database reachable from the internet | No internet gateway or NAT gateway in the template; subnets do not map public IPs; every database is created with `PubliclyAccessible=False`; a unit test fails if any script sets it to true | None known for the drill VPC |
| T4 | Lateral movement from the databases | Database and endpoint security groups have no outbound rule except a placeholder to `127.0.0.1/32`; inbound only from the runner's security group | — |
| T5 | SQL runner abused to run arbitrary SQL | It is a test harness and runs whatever SQL its caller sends, so the control point is `lambda:InvokeFunction`. It only connects to hosts that match an Amazon RDS instance endpoint pattern, only reads secrets under `ransomware-drill/`, and returns errors instead of raising them | Grant `lambda:InvokeFunction` only to people running drills. The function could connect to another RDS instance in the same VPC if one existed; the drill VPC contains only drill databases |
| T6 | Runner role reads unrelated secrets | A customer managed policy (no inline policy) allows only `secretsmanager:GetSecretValue` on `secret:ransomware-drill/*`; trust policy allows only `lambda.amazonaws.com` with `aws:SourceAccount` set to the stack's account. When deployed with `infra/operator-prerequisites.yaml`, the role also carries the `RansomwareDrillRunnerBoundary` permissions boundary | — |
| T7 | Credentials exposed in transit to MariaDB | TLS with `ssl_verify_cert` and `ssl_verify_identity` against the RDS CA bundle packaged in the function | — |
| T8 | Secrets leak through logs or the repository | The runner never logs credentials; timelines record SQL results but not passwords; `results/` is in `.gitignore`; gitleaks reports no findings in the directory or the git history | Review timelines before sharing them; they contain account IDs and endpoints |
| T9 | MariaDB master password managed outside Secrets Manager rotation | RDS for MariaDB rejects read replica creation when the source uses `ManageMasterUserPassword`, so drill 03 and 04 store their own secret, generated with `secretsmanager:GetRandomPassword` (32 characters) | The secret is not rotated; it lives only as long as the drill stack. Cleanup schedules it for deletion (7-day recovery window, or immediately with `--force-delete-secret`) |
| T10 | Tampered dependency or CA bundle in the deployment package | PyMySQL is downloaded as one pure-Python wheel from a fixed PyPI URL and packaged only if its SHA-256 matches the value pinned in `drills/settings.py`; member paths are checked before packaging; no pip or other external command runs. The CA bundle URL is a fixed HTTPS constant and the download is checked for PEM content | The CA bundle is not hash-pinned, because Amazon RDS updates it; it is fetched over HTTPS from the RDS trust store. Use a private mirror if your policy requires one |
| T11 | Data loss from the drill itself | Drills only touch databases they create; deletion protection is off on drill databases so cleanup can delete them | Do not point the scripts at existing databases; do not copy the deletion-protection setting to production |
| T12 | Operator permissions broader than needed | `docs/iam-policy.example.json` lists only the actions the scripts call. Describe actions use `Resource: "*"` with a Region condition. RDS create, modify, delete, restore, promote, backtrack and snapshot actions are limited to `db:`, `cluster:`, `snapshot:` and `cluster-snapshot:ransomware-drill-*`, plus the drill subnet group and the default parameter and option groups. Secrets Manager access is limited to `secret:ransomware-drill/*` and to the Aurora-managed secret whose `aws:rds:primaryDBClusterArn` tag names a drill cluster. CloudFormation, Lambda and logs actions are limited to the drill names. The policy was tested by running every script with a role that had only this policy | `ec2:DeleteNetworkInterface` uses `network-interface/*`, because the interfaces Lambda creates carry no tags; `99_cleanup.py` deletes only detached interfaces whose description names the stack's runner function. The names assume the default stack name `ransomware-drill`; change them if you use `--stack-name` |
| T13 | Storage contents readable at rest | All drill databases are created with storage encryption (AWS managed key) | Use a customer managed key if your policy requires it |
| T14 | Operator escalates its own privileges through IAM | The operator policy contains no IAM write action. The stack is deployed by the CloudFormation service role `RansomwareDrillCfnRole` from `infra/operator-prerequisites.yaml`, which an administrator deploys once; the operator may only pass that role to CloudFormation (`iam:PassRole` with `iam:PassedToService`, and `cloudformation:RoleArn` on `CreateStack` and `UpdateStack`). The service role can create or change roles only under `role/ransomware-drill-*` and only while they carry the `RansomwareDrillRunnerBoundary` permissions boundary, and it is denied removing or replacing a boundary. Neither the service role nor the boundary matches `ransomware-drill-*`, so neither can be changed through the stack | Anyone who can update the stack can still create roles up to the boundary (CloudWatch Logs for the runner, Lambda network interfaces, reading `ransomware-drill/*` secrets). Restrict who can deploy the prerequisites, and review changes to `infra/network.yaml` |

## What this sample does not do

- It does not protect backups from deletion. For ransomware resilience, also copy backups to a
  separate account with AWS Backup and lock the vault with AWS Backup Vault Lock.
- It does not monitor or detect attacks.
- It does not make any compliance claim.
