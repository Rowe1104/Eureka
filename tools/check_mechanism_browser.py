"""Check real Studio experiment detail against the selected Preview's private export."""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

from playwright.sync_api import Locator, Page, expect, sync_playwright

Row = dict[str, Any]


def check_run(export: Row, command: Row) -> None:
    (goal,) = export["goals"]
    if any(export[k] != command[k] for k in ("project_id", "tested_candidate_sha")):
        raise ValueError("Command receipt belongs to a different Preview")
    if goal["item"]["goal_ref"] != command["goal_ref"]:
        raise ValueError("Command receipt belongs to a different research goal")
    versions = {r["version_ref"]: r["kind"] for r in goal["records"]}
    for key, kind in (
        ("context_ref", "context_manifest"),
        ("hypothesis_ref", "mechanism_hypothesis"),
        ("plan_ref", "experiment_plan"),
        ("manifest_ref", "research_manifest"),
        ("finding_ref", "research_finding"),
    ):
        if versions.get(command[key]) != kind:
            raise ValueError(f"Missing command version {key} in persistence")
    (finding,) = [r for r in goal["records"] if r["version_ref"] == command["finding_ref"]]
    if (
        finding["publication_state"] != "private"
        or {"role": "research_manifest", "version_ref": command["manifest_ref"]}
        not in finding["links"]
    ):
        raise ValueError("Finding lacks the private publication state or exact Manifest link")
    cohorts = {}
    for receipt in goal["receipts"]:
        if receipt["manifest_version_ref"] != command["manifest_ref"]:
            continue
        result = receipt["payload"].get("counter_result")
        if result:
            cohort = result["cohort"]
            if cohort in cohorts:
                raise ValueError("Duplicate persisted result for a command cohort")
            cohorts[cohort] = {k: v for k, v in result.items() if k != "observations"}
    if not cohorts or cohorts != command["cohorts"]:
        raise ValueError("Command result summaries differ from the persisted cohorts")


def check_cell(cell: Locator, value: object) -> None:
    if value is None:
        expect(cell).to_have_text("Not provided")
    elif value == []:
        expect(cell).to_have_text("None")
    elif isinstance(value, (dict, list)):
        expect(cell).to_be_visible()
        if json.loads(cell.inner_text()) != value:
            raise ValueError("Displayed cell differs from the persisted value")
    else:
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        expect(cell).to_have_text(str(value).lower() if isinstance(value, bool) else str(value))


def check_fields(table: Locator, fields: Row) -> None:
    for key, value in fields.items():
        name = key.replace("_", " ").capitalize()
        row = table.get_by_role("rowheader", name=name, exact=True).locator("..")
        check_cell(row.get_by_role("cell"), value)


def check_grid(table: Locator, rows: list[Row], keys: tuple[str, ...]) -> None:
    displayed = table.get_by_role("row")
    expect(displayed).to_have_count(len(rows) + 1)
    for expected, row in zip(rows, displayed.all()[1:], strict=True):
        for key, cell in zip(keys, row.get_by_role("cell").all(), strict=True):
            check_cell(cell, expected[key])


def navigate(page: Page, output: Path, export: Row, command: Row) -> Row:
    (goal,) = export["goals"]
    records = {row["version_ref"]: row for row in goal["records"]}
    receipts = [
        r
        for r in goal["receipts"]
        if r["manifest_version_ref"] == command["manifest_ref"]
        and r["payload"].get("counter_result")
    ]
    if not receipts:
        raise ValueError("The selected synthetic project has no persisted counter results")
    screenshots = {}
    paths = []

    def shot(name: str) -> None:
        target = output / f"{name}.png"
        image = page.screenshot(path=target, full_page=True)
        screenshots[target.name] = hashlib.sha256(image).hexdigest()

    def exact_version(record: Row) -> None:
        identity = page.locator(".studio table.fields").first
        check_fields(identity, {"version_ref": record["version_ref"], "sha256": record["sha256"]})
        expect(page.locator(".studio h3")).to_contain_text(f"Revision {record['revision']}")
        if record["source_refs"]:
            check_grid(
                page.get_by_role("table", name="Source versions", exact=True),
                record["source_refs"],
                ("id", "version", "sha256", "visibility"),
            )

    def follow(version_ref: str) -> None:
        relation = page.get_by_role("button", name=re.compile(re.escape(version_ref) + "$"))
        if relation.count():
            relation.first.click()
        else:
            page.locator("ul.relations li").filter(
                has=page.get_by_text(version_ref, exact=True)
            ).get_by_role("button").click()
        exact_version(records[version_ref])

    def load_all() -> None:
        more = page.get_by_role("button", name="Load more", exact=True)
        while more.count():
            before = page.locator("ul.relations li").count()
            more.click()
            page.wait_for_function(
                """n => document.querySelectorAll('ul.relations li').length > n ||
                !Array.from(document.querySelectorAll('button')).some(b => b.innerText === 'Load more')""",
                arg=before,
            )

    page.locator("button[data-group=timeline], button[data-group=goals]").first.click()
    page.locator("button[data-view=research_foundation]").click()
    page.get_by_role("button", name=goal["item"]["title"], exact=True).click()
    index = page.get_by_role("heading", name="Research records", exact=True)
    expect(index).to_be_visible()
    load_all()
    expect(page.locator("ul.relations li")).to_have_count(len(records))
    for receipt in receipts:
        manifest = records[receipt["manifest_version_ref"]]
        (plan_ref,) = [
            link["version_ref"] for link in manifest["links"] if link["role"] == "experiment_plan"
        ]
        plan = records[plan_ref]
        follow(plan_ref)
        panel = plan["payload"]["counter_panel"].copy()
        assignments = panel.pop("assignments")
        check_fields(page.get_by_role("table", name="Frozen counter panel", exact=True), panel)
        page.get_by_text("Frozen assignments and predictions", exact=False).click()
        check_grid(
            page.get_by_role("table", name="Assignments and predictions", exact=True),
            assignments,
            ("unit", "cohort", "length", "order", "primary_prediction", "competing_predictions"),
        )
        arms = page.get_by_role("table", name="Experiment arms", exact=True)
        check_grid(arms, plan["payload"]["arms"], ("name", "allocation", "intervention"))
        shot(f"plan-{plan_ref}")
        follow(panel["hypothesis_ref"])
        hypothesis = records[panel["hypothesis_ref"]]["payload"].copy()
        alternatives = hypothesis.pop("alternatives")
        check_fields(page.get_by_role("table", name="Mechanism hypothesis", exact=True), hypothesis)
        check_grid(
            page.get_by_role("table", name="Competing explanations", exact=True),
            alternatives,
            ("explanation", "prediction"),
        )
        shot(f"hypothesis-{panel['hypothesis_ref']}")
        page.get_by_role("button", name="Back", exact=True).click()
        exact_version(plan)
        follow(panel["review_ref"])
        review = records[panel["review_ref"]]
        check_fields(
            page.get_by_role("table", name="Hypothesis review", exact=True), review["payload"]
        )
        shot(f"review-{review['version_ref']}")
        page.get_by_role("button", name="Back", exact=True).click()
        exact_version(plan)
        follow(manifest["version_ref"])
        check_fields(
            page.get_by_role("table", name="Frozen research manifest", exact=True),
            manifest["payload"],
        )
        run = page.get_by_role("region", name=f"Receipt {receipt['receipt_ref']}", exact=True)
        check_fields(
            run.get_by_role("table").first, {k: v for k, v in receipt.items() if k != "payload"}
        )
        payload = receipt["payload"].copy()
        result = payload.pop("counter_result").copy()
        observations = result.pop("observations")
        check_fields(run.get_by_role("table", name="Execution", exact=True), payload)
        check_fields(
            run.get_by_role("table", name="Counter results and independent judgment", exact=True),
            result,
        )
        if observations:
            run.get_by_text("Raw observations", exact=False).click()
            check_grid(
                run.get_by_role("table", name="Observed arm values", exact=True),
                observations,
                ("unit", "arm", "value", "ticks"),
            )
        else:
            expect(run.get_by_text("No observations were recorded.", exact=True)).to_be_visible()
        shot(f"receipt-{receipt['receipt_ref']}")
        finding_ref = command["finding_ref"]
        follow(finding_ref)
        check_fields(
            page.get_by_role("table", name="Research finding", exact=True),
            records[finding_ref]["payload"],
        )
        shot(f"finding-{finding_ref}")
        paths.append(
            {
                "plan": plan_ref,
                "manifest": manifest["version_ref"],
                "receipt": receipt["receipt_ref"],
                "finding": finding_ref,
            }
        )
        for _ in range(3):
            page.get_by_role("button", name="Back", exact=True).click()
        expect(index).to_be_visible()
    return {"paths": paths, "screenshots": screenshots}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--export", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--chromium", type=Path, required=True)
    args = parser.parse_args()
    code = sys.stdin.readline().strip()
    if not code or not 1024 <= args.port <= 65535:
        parser.error("Pipe the synthetic browser code and supply a loopback port")
    export = json.loads(args.export.read_bytes())
    command = json.loads(args.receipt.read_bytes())
    check_run(export, command)
    args.out.mkdir(parents=True, exist_ok=False)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(args.chromium))
        context = browser.new_context(locale="en-US", viewport={"width": 1450, "height": 1080})
        page = context.new_page()
        page.goto(f"http://127.0.0.1:{args.port}/studio")
        login = page.locator("input[name=access]")
        login.fill(code)
        login.press("Enter")
        expect(page.locator(".studio .byline")).to_contain_text(export["project_id"])
        expect(page.locator(".studio .byline")).to_contain_text("Synthetic data")
        report = navigate(page, args.out, export, command)
        page.locator(".byline button").click()
        expect(login).to_be_visible()
        page.reload()
        expect(login).to_be_visible()
        login.fill("invalid-synthetic-browser-code")
        login.press("Enter")
        expect(page.locator("form + [role=alert]")).to_be_visible()
        expect(page.locator(".studio")).to_have_count(0)
        report.update(
            project_id=export["project_id"],
            tested_candidate_sha=export["tested_candidate_sha"],
            browser=browser.version,
            invalid_code_denied=True,
        )
    (args.out / "browser.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
