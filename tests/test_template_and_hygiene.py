# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Static checks on the template and the repository that guard the sample's security posture."""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = open(os.path.join(ROOT, "infra", "network.yaml"), encoding="utf-8").read()


def source_files():
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in (".git", ".venv", "venv", "results", "__pycache__")]
        for f in files:
            if f.endswith((".py", ".yaml", ".md", ".txt", ".ini")):
                yield os.path.join(base, f)


def test_template_has_no_internet_path():
    for forbidden in ("AWS::EC2::InternetGateway", "AWS::EC2::NatGateway", "0.0.0.0/0", "MapPublicIpOnLaunch: true"):
        assert forbidden not in TEMPLATE


def test_runner_can_read_only_drill_secrets():
    assert "secret:ransomware-drill/*" in TEMPLATE
    assert "secretsmanager:*" not in TEMPLATE


def test_scripts_never_make_databases_public():
    for path in source_files():
        if path.endswith(".py") and "tests" not in path:
            text = open(path, encoding="utf-8").read()
            assert "PubliclyAccessible=True" not in text, path


def test_every_python_file_has_spdx_header():
    for path in source_files():
        if path.endswith((".py", ".yaml")):
            head = open(path, encoding="utf-8").read(400)
            assert "SPDX-License-Identifier: MIT-0" in head, path


def test_no_real_account_ids():
    allowed = {"123456789012", "210987654321"}
    for path in source_files():
        for match in re.findall(r"(?<!\d)\d{12}(?!\d)", open(path, encoding="utf-8").read()):
            assert match in allowed, f"{path}: {match}"


def _operator_statements():
    import json
    with open(os.path.join(ROOT, "docs", "iam-policy.example.json"), encoding="utf-8") as f:
        return json.load(f)["Statement"]


def _actions(statement):
    actions = statement["Action"]
    return [actions] if isinstance(actions, str) else actions


def test_operator_policy_has_no_wildcard_service_actions_or_iam_writes():
    for st in _operator_statements():
        for action in _actions(st):
            assert not action.endswith(":*") and action != "*", action
            if action.startswith("iam:"):
                assert action == "iam:PassRole", action


def test_operator_passes_roles_only_to_named_services():
    for st in _operator_statements():
        if "iam:PassRole" in _actions(st):
            assert "iam:PassedToService" in st["Condition"]["StringEquals"]
            assert st["Resource"] != "*"


def test_operator_stack_changes_require_the_service_role():
    for st in _operator_statements():
        acts = _actions(st)
        if "cloudformation:CreateStack" in acts or "cloudformation:UpdateStack" in acts:
            assert "cloudformation:RoleArn" in st["Condition"]["StringEquals"]


def test_operator_rds_writes_are_scoped_to_drill_resources():
    for st in _operator_statements():
        writes = [a for a in _actions(st) if a.startswith("rds:") and not a.startswith("rds:Describe")]
        if writes:
            resources = st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]]
            assert "*" not in resources, st["Sid"]


def test_deploy_role_can_only_create_bounded_roles():
    prereqs = open(os.path.join(ROOT, "infra", "operator-prerequisites.yaml"), encoding="utf-8").read()
    assert '"iam:PermissionsBoundary": !Ref RunnerPermissionsBoundary' in prereqs
    assert "iam:DeleteRolePermissionsBoundary" in prereqs and "Effect: Deny" in prereqs
    # neither the service role nor the boundary may match the names the service role can change
    assert "RoleName: RansomwareDrillCfnRole" in prereqs
    assert "ManagedPolicyName: RansomwareDrillRunnerBoundary" in prereqs
    assert "PermissionsBoundary: !If [HasRunnerBoundary" in TEMPLATE
