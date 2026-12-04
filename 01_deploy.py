#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Deploy the private drill network (CloudFormation) and the in-VPC SQL runner Lambda function.

No database is created here; each drill creates its own databases. Run with --help.
"""
import hashlib
import io
import os
import time
import urllib.request
import zipfile

from drills.context import REPO_ROOT, Context, base_parser
from drills.settings import (LAMBDA_RUNTIME, PYMYSQL_WHEEL_SHA256, PYMYSQL_WHEEL_URL, RDS_CA_BUNDLE_URL,
                             ROLE_PROPAGATION_WAIT_S)

TEMPLATE = os.path.join(REPO_ROOT, "infra", "network.yaml")
RUNNER_DIR = os.path.join(REPO_ROOT, "lambda_sql_runner")


def deploy_stack(ctx):
    cfn = ctx.client("cloudformation")
    with open(TEMPLATE, encoding="utf-8") as f:
        body = f.read()
    kw = {"StackName": ctx.names.stack, "TemplateBody": body, "Capabilities": ["CAPABILITY_IAM"],
          "Tags": ctx.names.tags()}
    if ctx.args.cfn_role_arn:
        # CloudFormation acts with this service role, so the operator needs no IAM or EC2 write actions.
        kw["RoleARN"] = ctx.args.cfn_role_arn
        kw["Parameters"] = [{"ParameterKey": "RunnerPermissionsBoundaryArn",
                             "ParameterValue": ctx.args.runner_permissions_boundary_arn}]
    try:
        cfn.describe_stacks(StackName=ctx.names.stack)
        try:
            cfn.update_stack(**kw)
            waiter = "stack_update_complete"
        except cfn.exceptions.ClientError as exc:
            if "No updates are to be performed" not in str(exc):
                raise
            print("Stack is up to date")
            return
    except cfn.exceptions.ClientError as exc:
        if "does not exist" not in str(exc):
            raise
        cfn.create_stack(**kw)
        waiter = "stack_create_complete"
    print(f"Waiting for stack {ctx.names.stack} ...")
    cfn.get_waiter(waiter).wait(StackName=ctx.names.stack, WaiterConfig={"Delay": 15, "MaxAttempts": 120})
    print("Stack ready")


def download(url):
    """Fetch a fixed HTTPS constant from drills.settings (never user input)."""
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-HTTPS download: {url}")
    with urllib.request.urlopen(url, timeout=60) as resp:  # nosec B310  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected, dynamic-urllib-use-detected
        return resp.read()


def verified_wheel(data, sha256):
    """Return the wheel as an open zip file after checking its SHA-256 and member paths."""
    digest = hashlib.sha256(data).hexdigest()
    if digest != sha256:
        raise ValueError(f"PyMySQL wheel SHA-256 mismatch: expected {sha256}, got {digest}")
    wheel = zipfile.ZipFile(io.BytesIO(data))
    for name in wheel.namelist():
        if name.startswith("/") or ".." in name.split("/"):
            raise ValueError(f"unsafe path in wheel: {name}")
    return wheel


def build_zip():
    """Package handler.py, PyMySQL and the Amazon RDS CA bundle into an in-memory zip.

    PyMySQL is pure Python, so its wheel is unpacked as is; no pip and no subprocess are involved."""
    wheel = verified_wheel(download(PYMYSQL_WHEEL_URL), PYMYSQL_WHEEL_SHA256)
    ca = download(RDS_CA_BUNDLE_URL)
    if b"BEGIN CERTIFICATE" not in ca:
        raise ValueError("downloaded CA bundle is not PEM")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in wheel.namelist():
            if not name.endswith("/"):
                z.writestr(name, wheel.read(name))
        z.write(os.path.join(RUNNER_DIR, "handler.py"), "handler.py")
        z.writestr("rds-global-bundle.pem", ca)
    return buf.getvalue()


def deploy_function(ctx, zip_bytes):
    lam = ctx.client("lambda")
    out = ctx.outputs()
    config = {
        "Role": out["RunnerRoleArn"], "Runtime": LAMBDA_RUNTIME, "Handler": "handler.lambda_handler",
        "Timeout": 900, "MemorySize": 512,
        "VpcConfig": {"SubnetIds": out["SubnetIds"].split(","), "SecurityGroupIds": [out["RunnerSecurityGroupId"]]},
        "Description": "SQL runner for the ransomware recovery drills (sample, non-production)",
    }
    try:
        lam.get_function(FunctionName=ctx.names.function)
        lam.update_function_code(FunctionName=ctx.names.function, ZipFile=zip_bytes)
        lam.get_waiter("function_updated_v2").wait(FunctionName=ctx.names.function)
        lam.update_function_configuration(FunctionName=ctx.names.function, **config)
    except lam.exceptions.ResourceNotFoundException:
        for attempt in range(10):  # a new IAM role can take a few seconds before Lambda can assume it
            try:
                lam.create_function(FunctionName=ctx.names.function, Code={"ZipFile": zip_bytes},
                                    Architectures=["arm64"], Tags=ctx.names.tag_map(), **config)
                break
            except lam.exceptions.InvalidParameterValueException as exc:
                if "role" not in str(exc).lower() or attempt == 9:
                    raise
                time.sleep(ROLE_PROPAGATION_WAIT_S)
    lam.get_waiter("function_active_v2").wait(FunctionName=ctx.names.function)
    lam.get_waiter("function_updated_v2").wait(FunctionName=ctx.names.function)
    print(f"Function {ctx.names.function} ready")


def smoke_test(ctx):
    """An invalid request must come back as a validation error, which proves the function runs."""
    _, error = ctx.lambda_sql().run("not-an-rds-host", 3306, ["SELECT 1"], allow_error=True)
    if not error or "host must be" not in error.get("message", ""):
        raise SystemExit(f"Unexpected smoke test response: {error}")
    print("Smoke test passed (the runner rejects non-RDS hosts)")


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--cfn-role-arn",
                        help="CloudFormation service role from infra/operator-prerequisites.yaml (output CfnRoleArn). "
                             "With it, the operator needs no IAM or EC2 write permissions.")
    parser.add_argument("--runner-permissions-boundary-arn",
                        help="permissions boundary for the runner role (output RunnerPermissionsBoundaryArn); "
                             "required with --cfn-role-arn")
    args = parser.parse_args()
    if bool(args.cfn_role_arn) != bool(args.runner_permissions_boundary_arn):
        parser.error("--cfn-role-arn and --runner-permissions-boundary-arn must be used together")
    ctx = Context(args)
    deploy_stack(ctx)
    deploy_function(ctx, build_zip())
    smoke_test(ctx)


if __name__ == "__main__":
    main()
