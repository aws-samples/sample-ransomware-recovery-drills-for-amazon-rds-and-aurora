# Amazon RDS for MariaDB 与 Amazon Aurora MySQL 勒索恢复演练

这个示例用可重复、带计时的演练回答一个问题：攻击者改写或删除了数据之后，多快能把数据库恢复到攻击前那一刻，会丢失什么？每个演练都会在私有网络中创建自己的数据库，写入已知的正常数据，模拟攻击，执行恢复，检查结果，并输出一份带时间戳的时间线，可以作为演练记录保存。

> **注意：** This is sample code, for non-production usage. You should work with your security and
> legal teams to meet your organizational security, regulatory and compliance requirements before
> deployment.
>
> 本示例仅供非生产环境使用。部署前请与贵组织的安全和法务团队合作，满足组织的安全、监管和合规要求。

英文版见 [README.md](README.md)。

目录：
- [使用场景](#使用场景)
- [演练内容](#演练内容)
- [架构](#架构)
- [前提条件](#前提条件)
- [IAM 权限](#iam-权限)
- [快速开始](#快速开始)
- [时间线内容](#时间线内容)
- [示例结果](#示例结果)
- [费用](#费用)
- [清理](#清理)
- [安全考虑](#安全考虑)
- [局限](#局限)
- [测试](#测试)
- [安全](#安全)
- [许可证](#许可证)

## 使用场景

Multi-AZ 和只读副本能防硬件故障和可用区故障，但防不了勒索：主库上的 `UPDATE` 或 `DROP TABLE` 几秒内就会同步到备用库和只读副本。这时只能依赖备份。大库的时间点恢复（PITR）可能要几个小时，因为 RDS 要先恢复最近的快照，再把事务日志前滚到目标时间。

做攻防演练的团队需要的是自己数据上的真实数字，而不是估算。这些演练并排测量三种恢复方式：

| 方式 | 引擎 | 演练展示什么 |
|---|---|---|
| Aurora Backtrack | Aurora MySQL | 原地回退集群，不新建集群。可选先用写时复制克隆保留被攻击后的现场，供取证 |
| 延迟只读副本 | RDS for MariaDB | 副本没有被攻击，但最后一个延迟窗口内的写入会丢失 |
| 快照频率 | RDS for MariaDB | 在你指定大小的数据库上，较近的快照能把 PITR 缩短多少 |

## 演练内容

| 脚本 | 内容 | 实测耗时（见[示例结果](#示例结果)） |
|---|---|---|
| `01_deploy.py` | 部署私有网络和 SQL 执行函数（不创建数据库） | 3.5 到 4.5 分钟；对已有栈重复执行约 10 秒 |
| `02_drill_aurora_backtrack.py` | 开启 Backtrack 的 Aurora MySQL Serverless v2。加 `--clone-first` 会在回退前先克隆被攻击的集群 | 约 9 分钟；加 `--clone-first` 18 到 19 分钟 |
| `03_drill_mariadb_delayed_replica.py` | RDS for MariaDB 源实例加延迟只读副本：停止复制、提升 | `--delay-seconds 300` 约 28 分钟 |
| `04_drill_mariadb_pitr_snapshot_frequency.py` | 可选，耗时长：对同一实例做两次 PITR，一次离快照远，一次紧跟快照 | 默认参数（52.5 GB）约 7.5 小时；`--target-gb 5 --write-minutes 30 --storage-gb 50` 约 2 小时 |
| `99_cleanup.py` | 只删除带本栈标签的资源 | 演练后 35 到 50 分钟；`--keep-stack` 约 13 分钟 |

各演练说明：

**02 Aurora Backtrack。** Backtrack 只能在创建集群或从快照恢复时开启，所以演练会新建一个设置了 `BacktrackWindow` 的集群。演练写入 3 行数据，记录一个正常时间点，然后改写所有行、新建一张勒索说明表、删除原表。之后调用 `BacktrackDBCluster` 回退到正常时间点，检查原表和数据是否恢复、勒索说明表是否消失。加 `--clone-first` 时，回退前先给被攻击的集群创建写时复制克隆，并在回退后检查克隆是否仍保留被攻击后的状态。

**03 MariaDB 延迟副本。** 演练先在源实例上用 `mysql.rds_set_configuration` 设置 `target delay`，再创建只读副本。第 1 批数据在攻击前很早写入，第 2 批在攻击前 1 分钟写入。攻击后立即在副本上执行 `mysql.rds_stop_replication`，记录副本里的数据，然后提升副本。

**04 PITR 快照频率。** 在一个实例上生成约 `--target-gb` 的数据，打快照 S1，持续写入 `--write-minutes` 分钟（每 30 秒写一行时间标记），再打快照 S2。之后同时恢复两份：一份的目标时间在 S2 前 5 分钟（RDS 只能从 S1 起步，前滚整个写入期），另一份在 S2 后 5 分钟（RDS 从 S2 起步）。源实例的首选备份窗口会设在约 12 小时之后，避免中途产生自动快照；如果还是出现了，演练会给出警告。

## 架构

```
操作端（Python + boto3）
  |-- CloudFormation、RDS、Lambda、Secrets Manager API
  |-- RDS Data API  ------------------------------->  Aurora MySQL 集群（私有子网）
  '-- lambda:Invoke  -> SQL 执行 Lambda 函数（在 VPC 内）
                           |-- TLS，3306 端口 ------>  RDS for MariaDB 实例（私有子网）
                           '-- HTTPS ------------->  Secrets Manager 接口终端节点
```

- `infra/network.yaml` 创建：一个有两个私有子网、没有互联网网关和 NAT 网关的 VPC；DB 子网组；三个安全组（数据库只接受执行函数的 3306，终端节点只接受执行函数的 443，执行函数只能访问这两者）；Secrets Manager 接口终端节点；执行函数的 IAM 角色。
- 所有数据库都不开公网访问。Aurora 通过 [RDS Data API](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/data-api.html) 访问，不需要网络通路。RDS for MariaDB 没有 Data API，所以 `01_deploy.py` 会打包一个小的 Lambda 函数（`lambda_sql_runner/handler.py`、PyMySQL 和 Amazon RDS CA 证书包），在 VPC 内通过校验过的 TLS 执行 SQL。
- Aurora 集群使用 Secrets Manager 托管的主密码。MariaDB 演练使用自己的密钥（`ransomware-drill/<stack>-mariadb`），因为源实例开启 `ManageMasterUserPassword` 时，RDS for MariaDB 不允许创建只读副本。

## 前提条件

- 一个允许做测试的 AWS 账户，以及同时支持以下功能的区域：Aurora Backtrack（并非所有区域都支持，见[区域列表](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/AuroraMySQL.Managing.Backtrack.html#AuroraMySQL.Managing.Backtrack.Availability)）、Aurora Serverless v2、RDS for MariaDB 10.6 及以上、AWS Lambda。
- Python 3.10 及以上和 `pip`。部署步骤会从 PyPI 下载 PyMySQL wheel（并校验 `drills/settings.py` 中固定的 SHA-256）和 [Amazon RDS CA 证书包](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/UsingWithRDS.SSL.html)。
- 该账户的凭证（环境变量、profile 或 AWS IAM Identity Center）。

## IAM 权限

执行演练的操作者不持有任何 IAM 写权限。管理员在每个账户里部署一次
[`infra/operator-prerequisites.yaml`](infra/operator-prerequisites.yaml)，它创建：

- `RansomwareDrillCfnRole`：CloudFormation 服务角色。`01_deploy.py --cfn-role-arn` 把它交给
  CloudFormation，由它创建、更新和删除演练网络栈。
- `RansomwareDrillRunnerBoundary`：权限边界。服务角色只能在 `role/ransomware-drill-*` 下创建或修改角色，
  而且角色必须带着这个边界，服务角色也不能移除边界。因此通过演练栈创建的任何角色，权限都不会超过
  SQL 执行函数的需要。

[`docs/iam-policy.example.json`](docs/iam-policy.example.json) 是默认栈名 `ransomware-drill` 下的操作者策略示例。
使用前请替换账户 ID 和区域；如果使用 `--stack-name`，还要替换其中的 `ransomware-drill` 名称。策略只列出脚本实际调用的操作：

- CloudFormation：`CreateStack` 和 `UpdateStack` 只能使用 `RansomwareDrillCfnRole`（`cloudformation:RoleArn` 条件），
  另有 `DescribeStacks`、`DeleteStack`；`iam:PassRole` 只能把该角色交给 CloudFormation、把栈里的执行函数角色交给 Lambda。
  没有其他 IAM 操作。
- RDS：描述类操作作用于本区域所有资源；创建、恢复、提升、回退、快照、删除、`EnableHttpEndpoint` 和 `AddTagsToResource`
  只作用于 `db:`、`cluster:`、`snapshot:` 和 `cluster-snapshot:ransomware-drill-*`，并只能使用演练子网组和默认参数组、选项组。
  对演练集群的 `rds-data:ExecuteStatement`。
- Secrets Manager：创建、读取、删除和恢复 `ransomware-drill/*`；只有当 Aurora 托管密钥的 `aws:rds:primaryDBClusterArn`
  标签指向演练集群时，才能创建和读取它；`GetRandomPassword`。RDS 创建托管密钥需要 `kms:DescribeKey`。
- Lambda 和 CloudWatch Logs：创建、更新、读取、调用和删除 `ransomware-drill-*` 函数并打标签；删除它的日志组。
- EC2：描述网络接口、子网、安全组和 VPC，并删除执行函数遗留的已分离网络接口。Lambda 创建的网络接口没有标签，
  所以这个删除操作无法按标签限定。

这份策略经过实测：在一个区域里，用一个只挂这份策略（替换了账户 ID 和区域）的角色依次运行了 `01_deploy.py`（创建和更新）、
带 `--clone-first` 的 `02`、`03`、`04 --target-gb 1 --write-minutes 15 --storage-gb 20`、`99_cleanup.py --keep-stack --yes`
和 `99_cleanup.py --yes`，所有检查都通过。

执行函数自己的角色（定义在 `infra/network.yaml`）只有 AWS 托管策略 `AWSLambdaVPCAccessExecutionRole`，以及一个客户托管策略，
只允许对 `ransomware-drill/*` 执行 `secretsmanager:GetSecretValue`。

## 快速开始

每个脚本都必须传 `--expected-account`。如果凭证对应的账户不是这个，脚本会在做任何改动之前退出。请使用测试账户。

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

ACCOUNT=123456789012          # 你的测试账户
REGION=us-east-1              # 支持 Aurora Backtrack 的区域
COMMON="--expected-account $ACCOUNT --region $REGION"

# 每个账户一次，由管理员执行：
aws cloudformation deploy --region $REGION --stack-name ransomware-drill-operator-prereqs \
  --template-file infra/operator-prerequisites.yaml --capabilities CAPABILITY_NAMED_IAM

# 以操作者身份执行：
python 01_deploy.py $COMMON \
  --cfn-role-arn arn:aws:iam::$ACCOUNT:role/RansomwareDrillCfnRole \
  --runner-permissions-boundary-arn arn:aws:iam::$ACCOUNT:policy/RansomwareDrillRunnerBoundary
python 02_drill_aurora_backtrack.py $COMMON --clone-first
python 03_drill_mariadb_delayed_replica.py $COMMON --delay-seconds 300
# 可选，耗时最长、费用最高（默认参数约 7.5 小时）：
python 04_drill_mariadb_pitr_snapshot_frequency.py $COMMON --target-gb 50 --write-minutes 120

python 99_cleanup.py $COMMON          # 只打印清理计划
python 99_cleanup.py $COMMON --yes    # 执行删除
```

用 `--profile NAME` 指定 profile，用 `--stack-name NAME` 同时运行多套互不影响的环境。每个演练脚本只有在所有检查都通过时才以状态码 0 退出。耗时长的演练请在不会被中断的环境里运行，例如 `tmux`，或不会休眠的主机。

每个栈上每个演练只跑一次；要重复跑，先执行 `99_cleanup.py --keep-stack --yes`。

## 时间线内容

每次运行会写出 `results/<演练>-<UTC 时间>/timeline.md` 和 `timeline.jsonl`，包括：每一步的 UTC 时间和距开始的秒数、测得的耗时、被恢复资源的 RDS 事件，以及检查项的 PASS/FAIL 表。时间线里有账户 ID、ARN 和终端节点地址，所以 `results/` 已加入 `.gitignore`，分享前请先检查。

## 示例结果

以下数字全部来自用本示例脚本在测试账户的亚太（新加坡）和美国西部（俄勒冈）区域完整运行一次的结果，参数如表中所示。两个区域都跑过的演练，给出的是两个区域的范围。演练 02 和 03 只有几行数据。数据量、写入量、实例规格和存储不同，结果也会不同。

| 演练 | 测量项 | 结果 |
|---|---|---|
| 02 | `BacktrackDBCluster` 从发起到 `COMPLETED`，回退 1 到 10 分钟的变更 | 30 到 42 秒 |
| 02 `--clone-first` | 从发起克隆到克隆集群可用 / 克隆实例可用 | 162 到 184 秒 / 519 到 524 秒（约 9 分钟） |
| 03 `--delay-seconds 300` | `mysql.rds_stop_replication` | 1 秒，副本没有被攻击 |
| 03 | 延迟窗口内的写入（第 2 批） | 丢失 |
| 03 | `PromoteReadReplica` 从发起到可用（含提升后的自动备份） | 272 到 274 秒（约 4.5 分钟） |

演练 04，`db.m6g.large`，远端和近端恢复同时发起：

| 测量项 | 默认参数（美国西部（俄勒冈）） | `--target-gb 5 --write-minutes 30 --storage-gb 50`（新加坡） |
|---|---|---|
| 生成的数据量 | 52.5 GB，约 21 分钟 | 6.2 GB，约 2.5 分钟 |
| 每个手动快照（S1、S2）的创建时间 | 约 54 到 55 分钟 | 约 9 到 11.5 分钟 |
| 远端恢复需要前滚的 S1 之后的日志 | 约 2 小时 50 分钟，其中约 1 小时 55 分钟有写入负载 | 约 34 分钟，其中约 25 分钟有写入负载 |
| 远端恢复：从发起到 "Restored from DB instance" 事件 / 到 `available` | 约 2 小时 8 分钟 / 约 3 小时 5 分钟 | 约 43 分钟 / 约 57 分钟 |
| 近端恢复（S2 后约 5 分钟）：同上 | 约 13 分钟 / 约 27 分钟 | 约 15 分钟 / 约 30 分钟 |
| 恢复后、`available` 之前的自动备份（远端 / 近端） | 约 54 分钟 / 约 11 分钟 | 约 11 分钟 / 约 11 分钟 |
| 恢复后库中最新的时间标记 | 在目标时间前 3 到 21 秒 | 在目标时间前 10 秒以内 |

在 52.5 GB、写入 2 小时的情况下，从 5 分钟前的快照起步的恢复约 27 分钟可用；需要从将近 3 小时前的快照前滚日志的恢复约 3 小时才可用。两次运行中近端恢复都快得多，这与 RDS 从 S2（手动快照）起步恢复近端实例的推断一致，也符合 [re:Post 知识中心](https://repost.aws/knowledge-center/rds-mysql-pitr)的说法（PITR 先恢复最近的自动或手动备份，再应用事务日志）。RDS 事件里不会写出恢复是从哪个快照起步的。远端恢复后的自动备份也更久，因为它距上一次快照的变更更多。

## 费用

演练创建的资源在存在期间都会计费。参见 [Amazon RDS 定价](https://aws.amazon.com/rds/pricing/)、[Aurora 定价](https://aws.amazon.com/rds/aurora/pricing/)（含 Backtrack 变更记录和 Data API 请求）、[AWS Lambda 定价](https://aws.amazon.com/lambda/pricing/)、接口终端节点的 [AWS PrivateLink 定价](https://aws.amazon.com/privatelink/pricing/)（按可用区按小时计费），以及 [Secrets Manager 定价](https://aws.amazon.com/secrets-manager/pricing/)。

| 演练 | 主要计费资源 |
|---|---|
| 01 | 两个可用区的接口终端节点（栈存在期间按小时计费） |
| 02 | 0.5 到 2 ACU 的 Aurora Serverless v2；加 `--clone-first` 时再多一个集群；Backtrack 变更记录 |
| 03 | 两台 `db.t4g.small`，各 20 GiB gp3 |
| 04 | 三台 `db.m6g.large`，各 200 GiB gp3；两个手动快照 |

演练 04 费用最高。调小 `--target-gb`、`--write-minutes` 和 `--storage-gb` 可以降低费用、缩短时间；在 6.2 GB 时远端和近端恢复仍有明显差距（见示例结果），但绝对耗时比 52.5 GB 时短得多。

## 清理

```bash
python 99_cleanup.py --expected-account $ACCOUNT --region $REGION          # 只看计划
python 99_cleanup.py --expected-account $ACCOUNT --region $REGION --yes
```

脚本只删除同时带有 `purpose=ransomware-recovery-drill` 和 `drill-stack=<stack>` 标签的资源：只读副本、Aurora 实例和集群、独立实例（不留最终快照，并删除自动备份）、带标签的手动快照、MariaDB 密钥（默认 7 天恢复期，加 `--force-delete-secret` 立即删除）、执行函数和它的日志组，最后删除栈。函数删除后，Lambda 可能把它的网络接口留在子网里，导致子网和安全组删不掉；脚本会删除描述中带执行函数名、已分离的网络接口，等待仍在使用的接口释放，然后再删除栈。一次实测中，函数删除 18 分钟后这些接口仍然存在。`--keep-stack` 只删除数据库和密钥。

## 安全考虑

资产、信任边界、威胁和缓解措施见 [`docs/threat-model.md`](docs/threat-model.md)。

- 数据库没有公网终端节点，VPC 没有互联网通路。到 MariaDB 的流量使用 TLS，并按 Amazon RDS CA 证书包校验，包括主机名校验。
- SQL 执行函数只接受形如 Amazon RDS 实例终端节点的主机，只读取 `ransomware-drill/` 下的密钥，它的角色也读不了别的。它是测试工具，会执行调用者发送的任何 SQL，所以请把它的 `lambda:InvokeFunction` 权限限制给执行演练的人员。
- 存储使用 AWS 托管密钥加密。为了能够清理，删除保护是关闭的；生产数据库不要沿用这些设置。
- 账户校验（`--expected-account`）是因为演练会创建和删除数据库，在错误的账户里运行是最可能出现的失误。
- 本示例不开启 VPC 流日志和 AWS CloudTrail。如果需要演练的审计记录，请在测试账户里自行开启。
- 安全由 AWS 和你共同负责，见 [AWS 责任共担模型](https://aws.amazon.com/compliance/shared-responsibility-model/)。
- 本示例不配置备份防护。防勒索还应考虑用 [AWS Backup 跨账户复制](https://docs.aws.amazon.com/aws-backup/latest/devguide/create-cross-account-backup.html)和 [AWS Backup Vault Lock](https://docs.aws.amazon.com/aws-backup/latest/devguide/vault-lock.html)，并按资源类型查看[功能支持表](https://docs.aws.amazon.com/aws-backup/latest/devguide/backup-feature-availability.html)（例如逻辑隔离 Vault 支持 Aurora，但不支持 RDS DB 实例）。

## 局限

- 演练 02 需要支持 Backtrack 的区域和 Aurora MySQL 版本。Backtrack 回退整个集群，窗口最长 72 小时，不能在已有集群上补开；开启了二进制日志的集群执行回退通常会失败，除非强制执行（强制会打断下游复制）。
- 演练 03 无法找回延迟窗口内的写入，演练只展示这个缺口，不负责补回。提升后的实例在显示 `available` 之前能否连接，没有测量。
- 演练 04 只比较同一实例的两次恢复，不测试按小时打快照时快照互相重叠的情况（52.5 GB 时每个手动快照约 55 分钟），也不测量实例在恢复后自动备份期间能否连接。
- 数据和写入模式都是合成的。请用这些耗时比较不同方案，在依赖某个恢复时间之前，先用自己数据的副本重跑演练。

## 测试

单元测试离线运行，不需要 AWS 凭证：

```bash
pip install -r requirements-dev.txt
python -m pytest
```

## 安全

更多信息见 [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications)。

## 许可证

本项目采用 MIT-0 许可证，见 [LICENSE](LICENSE) 文件。
