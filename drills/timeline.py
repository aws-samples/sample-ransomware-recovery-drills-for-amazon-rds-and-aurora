# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Timestamped record of every drill step, written as JSON Lines and a Markdown table."""
import datetime as dt
import json
import os


def utcnow():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def iso(t):
    """ISO 8601 UTC with a trailing Z, the format the RDS APIs accept."""
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Timeline:
    def __init__(self, drill, out_root, clock=utcnow, echo=print):
        self.drill = drill
        self.clock = clock
        self.echo = echo
        self.started = clock()
        self.dir = os.path.join(out_root, f"{drill}-{self.started:%Y%m%dT%H%M%SZ}")
        os.makedirs(self.dir, exist_ok=True)
        self.entries = []
        self.checks = []

    def step(self, message, **data):
        now = self.clock()
        entry = {"time": iso(now), "elapsed_s": int((now - self.started).total_seconds()),
                 "message": message, "data": data}
        self.entries.append(entry)
        extra = f"  {json.dumps(data, ensure_ascii=False, default=str)}" if data else ""
        self.echo(f"[{entry['time']}] {message}{extra}")
        with open(os.path.join(self.dir, "timeline.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        return now

    def check(self, name, passed, detail=""):
        self.checks.append({"name": name, "passed": bool(passed), "detail": detail})
        self.step(f"CHECK {'PASS' if passed else 'FAIL'}: {name}", detail=detail)
        return passed

    def render_markdown(self):
        lines = [f"# {self.drill}", "", f"Started {iso(self.started)}", "",
                 "| Time (UTC) | +s | Step | Data |", "|---|---|---|---|"]
        for e in self.entries:
            data = json.dumps(e["data"], ensure_ascii=False, default=str) if e["data"] else ""
            lines.append(f"| {e['time']} | {e['elapsed_s']} | {e['message']} | {data.replace('|', '/')} |")
        if self.checks:
            lines += ["", "## Checks", "", "| Check | Result | Detail |", "|---|---|---|"]
            for c in self.checks:
                lines.append(f"| {c['name']} | {'PASS' if c['passed'] else 'FAIL'} | {c['detail']} |")
        return "\n".join(lines) + "\n"

    def save(self):
        path = os.path.join(self.dir, "timeline.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(self.render_markdown())
        return path

    def all_passed(self):
        return all(c["passed"] for c in self.checks)
