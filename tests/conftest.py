# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import os

# The Lambda handler creates a Secrets Manager client at import time; give it a Region and make sure
# no real credentials are ever used by the tests.
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ["AWS_ACCESS_KEY_ID"] = "testing"
os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"  # nosec B105 - placeholder for offline tests
os.environ.pop("AWS_PROFILE", None)
