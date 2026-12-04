# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Command-line plumbing shared by the numbered scripts: arguments, account guard, stack outputs."""
import argparse
import json
import os
import sys

import boto3
from botocore.config import Config

from drills.settings import DEFAULT_STACK, Names
from drills.sql import LambdaSql

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# Long drills poll AWS for hours from the operator's workstation. The standard retry mode retries
# throttling and connection errors (for example a short DNS or Wi-Fi outage); allow more attempts than
# the default 3 so one network blip does not stop a multi-hour drill.
CLIENT_CONFIG = Config(retries={"mode": "standard", "max_attempts": 10}, connect_timeout=10)
# Restore and create calls can take more than the default 60-second read timeout to respond. A
# timed-out call is retried by botocore even though RDS already accepted it, so allow longer.
RDS_CONFIG = CLIENT_CONFIG.merge(Config(read_timeout=300))


class AccountMismatch(SystemExit):
    pass


def base_parser(description):
    p = argparse.ArgumentParser(description=description)
    p.add_argument("--expected-account", required=True,
                   help="12-digit AWS account ID the drill must run in. The script stops if the "
                        "credentials resolve to any other account.")
    p.add_argument("--region", required=True, help="AWS Region, for example us-east-1")
    p.add_argument("--profile", help="named AWS CLI profile (default: standard credential chain)")
    p.add_argument("--stack-name", default=DEFAULT_STACK, help=f"CloudFormation stack name (default {DEFAULT_STACK})")
    p.add_argument("--results-dir", default=os.path.join(REPO_ROOT, "results"),
                   help="where timelines are written (default ./results)")
    return p


def check_account(actual, expected):
    if actual != expected:
        raise AccountMismatch(f"Credentials belong to account {actual}, expected {expected}. Stopping without "
                              "making any change.")


class Context:
    def __init__(self, args):
        self.args = args
        self.names = Names(args.stack_name)
        self.session = boto3.Session(profile_name=args.profile, region_name=args.region)
        ident = self.session.client("sts", config=CLIENT_CONFIG).get_caller_identity()
        check_account(ident["Account"], args.expected_account)
        self.account = ident["Account"]
        self.region = args.region
        print(f"Account {self.account}  Region {self.region}  Caller {ident['Arn']}  Stack {self.names.stack}",
              file=sys.stderr)
        self.rds = self.session.client("rds", config=RDS_CONFIG)
        self._outputs = None

    def client(self, name):
        return self.session.client(name, config=CLIENT_CONFIG)

    def outputs(self):
        if self._outputs is None:
            cfn = self.client("cloudformation")
            stack = cfn.describe_stacks(StackName=self.names.stack)["Stacks"][0]
            self._outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
        return self._outputs

    def lambda_sql(self):
        return LambdaSql(self.client("lambda"), self.names.function, self.names.mariadb_secret)

    def ensure_mariadb_secret(self):
        """Create the self-managed master password secret if needed; return the password.

        RDS for MariaDB cannot create read replicas when the source manages its master password in
        Secrets Manager (ManageMasterUserPassword), so the MariaDB drills store their own secret.
        """
        sm = self.client("secretsmanager")
        try:
            value = sm.get_secret_value(SecretId=self.names.mariadb_secret)["SecretString"]
            return json.loads(value)["password"]
        except sm.exceptions.ResourceNotFoundException:
            pass
        except sm.exceptions.InvalidRequestException as exc:
            # 99_cleanup.py schedules the secret for deletion with a recovery window; a drill run
            # inside that window restores it instead of failing.
            if "marked for deletion" not in str(exc):
                raise
            sm.restore_secret(SecretId=self.names.mariadb_secret)
            print(f"Restored secret {self.names.mariadb_secret} that was scheduled for deletion", file=sys.stderr)
            value = sm.get_secret_value(SecretId=self.names.mariadb_secret)["SecretString"]
            return json.loads(value)["password"]
        password = sm.get_random_password(PasswordLength=32, ExcludePunctuation=True)["RandomPassword"]
        sm.create_secret(Name=self.names.mariadb_secret,
                         Description="Master password for the ransomware recovery drill MariaDB instances",
                         SecretString=json.dumps({"username": "drilladmin", "password": password}),
                         Tags=self.names.tags())
        return password
