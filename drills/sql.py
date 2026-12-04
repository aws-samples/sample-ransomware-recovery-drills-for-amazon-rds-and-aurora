# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""SQL access for the drills.

- Aurora MySQL: RDS Data API (no network path to the cluster is needed).
- RDS for MariaDB: the in-VPC SQL runner Lambda function (the instances are private).
"""
import json
import time

TRANSIENT_DATA_API_MARKERS = ("HttpEndpointNotEnabled", "DatabaseResuming", "is resuming", "Communications link failure")


class SqlError(RuntimeError):
    def __init__(self, message, errno=None, index=None):
        super().__init__(message)
        self.errno = errno
        self.index = index


def _field_value(field):
    if field.get("isNull"):
        return None
    for key in ("stringValue", "longValue", "doubleValue", "booleanValue"):
        if key in field:
            return field[key]
    if "blobValue" in field:
        return field["blobValue"]
    return None


def records_to_rows(response):
    """Turn an ExecuteStatement response (with result metadata) into a list of dicts."""
    columns = [c.get("label") or c.get("name") for c in response.get("columnMetadata", [])]
    return [dict(zip(columns, (_field_value(f) for f in rec))) for rec in response.get("records", [])]


class DataApiSql:
    def __init__(self, client, cluster_arn, secret_arn, retries=30, sleep=time.sleep):
        self.client = client
        self.cluster_arn = cluster_arn
        self.secret_arn = secret_arn
        self.retries = retries
        self.sleep = sleep

    def query(self, sql):
        last = None
        for _ in range(self.retries):
            try:
                resp = self.client.execute_statement(resourceArn=self.cluster_arn, secretArn=self.secret_arn,
                                                     sql=sql, includeResultMetadata=True)
                return records_to_rows(resp)
            except Exception as exc:  # botocore raises service-specific classes; match on text
                last = exc
                if any(m in str(exc) or m in type(exc).__name__ for m in TRANSIENT_DATA_API_MARKERS):
                    self.sleep(10)
                    continue
                raise SqlError(str(exc)) from exc
        raise SqlError(f"Data API retries exhausted: {last}")


class LambdaSql:
    def __init__(self, client, function_name, secret_id, retries=20, sleep=time.sleep):
        self.client = client
        self.function_name = function_name
        self.secret_id = secret_id
        self.retries = retries
        self.sleep = sleep

    def run(self, host, port, statements, allow_error=False):
        """Run statements in one connection. Returns (results, error)."""
        payload = {"host": host, "port": port, "secret_id": self.secret_id, "statements": list(statements)}
        for attempt in range(self.retries):
            resp = self.client.invoke(FunctionName=self.function_name, Payload=json.dumps(payload).encode())
            body = json.loads(resp["Payload"].read() or b"{}")
            if resp.get("FunctionError"):
                raise SqlError(f"SQL runner failed: {body.get('errorMessage', body)}")
            error = body.get("error")
            # A database that is restarting refuses connections for a short time; retry those.
            if error and error.get("index") is None and error.get("message") == "connection failed" \
                    and attempt < self.retries - 1:
                self.sleep(15)
                continue
            if error and not allow_error:
                raise SqlError(error.get("message", "SQL error"), error.get("errno"), error.get("index"))
            return body.get("results", []), error
        raise SqlError("SQL runner retries exhausted")

    def query(self, host, port, sql):
        results, _ = self.run(host, port, [sql])
        return results[0] if results else []
