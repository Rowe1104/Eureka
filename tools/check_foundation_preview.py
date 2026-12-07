"""Compare a synthetic Preview's authorized foundation pages with a private persistence export."""

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Iterator
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

Row = dict[str, Any]


def rows_by(rows: list[Row], key: str) -> dict[str, Row]:
    result = {row[key]: row for row in rows}
    if len(result) != len(rows):
        raise ValueError(f"Duplicate {key}")
    return result


def pages(read: Callable[[Row], Row], project: str, **fields: str) -> Iterator[Row]:
    query = {"view": "research_foundation", **fields}
    seen: set[str] = set()
    while True:
        page = read(query)
        if page["project_id"] != project or ("ref" in fields and page["goal_ref"] != fields["ref"]):
            raise ValueError("Project or goal changed while paging")
        yield page
        cursor = page["next_cursor"]
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise ValueError("Invalid or repeated foundation cursor")
        seen.add(cursor)
        query = {**query, "cursor": cursor}


def wire(row: Row) -> str:
    # Edge order and source membership order have no meaning. Preserve order inside payloads.
    row = dict(row)
    if "links" in row:
        row["links"] = sorted(row["links"], key=lambda link: (link["role"], link["version_ref"]))
    if "source_refs" in row:
        row["source_refs"] = sorted(row["source_refs"], key=lambda source: source["id"])
    return json.dumps(row, sort_keys=True, allow_nan=False)


def compare(expected: list[Row], actual: list[Row], key: str) -> None:
    before, after = rows_by(expected, key), rows_by(actual, key)
    if before.keys() != after.keys():
        raise ValueError(f"Missing or unexpected {key} in the projection")
    for ref, row in before.items():
        if wire(row) != wire(after[ref]):
            raise ValueError(f"Persisted fields differ for {key} {ref}")


def check_entry(entry: Row, project: str) -> None:
    if not (
        entry["project_id"] == project
        and entry["can_read_goals"] is True
        and entry.get("data_type") == "synthetic"
        and "preview" not in entry
    ):
        raise ValueError("Expected an authorized synthetic research project without build details")


def reconcile(read: Callable[[Row], Row], export: Row) -> Row:
    project, candidate = export["project_id"], export["tested_candidate_sha"]
    check_entry(read({"view": "entry"}), project)
    goals = export["goals"]
    if not goals or not any(goal["records"] for goal in goals):
        raise ValueError("Expected at least one seeded research version")
    items = [row for page in pages(read, project) for row in page["items"]]
    compare([goal["item"] for goal in goals], items, "goal_ref")
    version_count = receipt_count = 0
    for goal in goals:
        item = goal["item"]
        records: list[Row] = []
        receipts: list[Row] = []
        for page in pages(read, project, ref=item["goal_ref"]):
            if page["title"] != item["title"]:
                raise ValueError("Goal detail title differs from persistence")
            records.extend(page["records"])
            receipts.extend(page["receipts"])
        compare(goal["records"], records, "version_ref")
        compare(goal["receipts"], receipts, "receipt_ref")
        version_count += len(records)
        receipt_count += len(receipts)
    check_entry(read({"view": "entry"}), project)
    return {
        "tested_candidate_sha": candidate,
        "project_id": project,
        "goals": len(goals),
        "versions": version_count,
        "receipts": receipt_count,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--expected", type=Path, required=True)
    parser.add_argument("--work-package", choices=("WP-01", "WP-03"), default="WP-01")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("Expected an unprivileged loopback port")
    token = sys.stdin.readline().strip()
    if not token:
        parser.error("Pipe the synthetic Preview browser code to stdin")

    def read(query: Row) -> Row:
        conn = HTTPConnection("127.0.0.1", args.port, timeout=15)
        try:
            conn.request(
                "POST",
                "/workspace",
                json.dumps(query),
                {
                    "Authorization": "Bearer " + token,
                    "Origin": f"http://127.0.0.1:{args.port}",
                    "Content-Type": "application/json",
                },
            )
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError(f"Private workspace returned HTTP {response.status}")
            return json.loads(response.read())
        finally:
            conn.close()

    export = json.loads(args.expected.read_bytes())

    def status() -> Row:
        result: Row = json.loads(
            subprocess.check_output(
                [
                    sys.executable,
                    str(Path(__file__).with_name("private_preview.py")),
                    "status",
                    "--pr",
                    str(args.pr),
                ]
            )
        )
        if not (
            result["tested_candidate_sha"] == export["tested_candidate_sha"]
            and result["project"] == export["project_id"]
            and result["url"] == f"http://127.0.0.1:{args.port}/studio"
            and result["work_package"] == args.work_package
            and result["freshness"] == "current"
            and result["data_type"] == "synthetic"
        ):
            raise ValueError("Operator status differs from the selected research export")
        return result

    initial = status()
    report = reconcile(read, export)
    if status() != initial:
        raise ValueError("Preview changed during reconciliation")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
