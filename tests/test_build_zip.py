# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Offline checks on how 01_deploy.py packages the SQL runner."""
import hashlib
import importlib.util
import io
import os
import re
import zipfile

import pytest

from drills import settings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("deploy", os.path.join(ROOT, "01_deploy.py"))
deploy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deploy)

PEM = b"-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"


def fake_wheel(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, body in members.items():
            z.writestr(name, body)
    return buf.getvalue()


def test_wheel_version_matches_runner_requirements():
    req = open(os.path.join(ROOT, "lambda_sql_runner", "requirements.txt"), encoding="utf-8").read()
    version = re.search(r"PyMySQL==([\d.]+)", req).group(1)
    assert settings.PYMYSQL_WHEEL_URL.endswith(f"/pymysql-{version}-py3-none-any.whl")
    assert settings.PYMYSQL_WHEEL_URL.startswith("https://files.pythonhosted.org/")
    assert re.fullmatch(r"[0-9a-f]{64}", settings.PYMYSQL_WHEEL_SHA256)


def test_wheel_with_wrong_hash_is_rejected():
    data = fake_wheel({"pymysql/__init__.py": "x = 1\n"})
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        deploy.verified_wheel(data, "0" * 64)


@pytest.mark.parametrize("name", ["../evil.py", "/etc/evil.py", "pymysql/../../evil.py"])
def test_wheel_with_unsafe_path_is_rejected(name):
    data = fake_wheel({name: "x = 1\n"})
    with pytest.raises(ValueError, match="unsafe path"):
        deploy.verified_wheel(data, hashlib.sha256(data).hexdigest())


def test_non_https_download_is_refused():
    with pytest.raises(ValueError, match="non-HTTPS"):
        deploy.download("http://example.com/x")


def test_package_contains_handler_pymysql_and_ca_bundle(monkeypatch):
    wheel = fake_wheel({"pymysql/__init__.py": "x = 1\n", "PyMySQL-1.2.4.dist-info/METADATA": "Name: PyMySQL\n"})
    monkeypatch.setattr(deploy, "PYMYSQL_WHEEL_SHA256", hashlib.sha256(wheel).hexdigest())
    monkeypatch.setattr(deploy, "download", lambda url: wheel if url == deploy.PYMYSQL_WHEEL_URL else PEM)
    names = set(zipfile.ZipFile(io.BytesIO(deploy.build_zip())).namelist())
    assert {"handler.py", "rds-global-bundle.pem", "pymysql/__init__.py"} <= names


def test_deploy_script_runs_no_external_commands():
    text = open(os.path.join(ROOT, "01_deploy.py"), encoding="utf-8").read()
    assert "import subprocess" not in text and "os.system" not in text
