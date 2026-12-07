"""Navigate the private research UI with Chromium and save screenshots of persisted discoveries."""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

from check_discovery_preview import check_discoveries, linked
from playwright.sync_api import Page, expect, sync_playwright

Row = dict[str, Any]


def navigate(page: Page, output: Path, export: Row, receipt: Row) -> Row:
    (goal,) = export["goals"]
    records = goal["records"]
    by_ref = {r["version_ref"]: r for r in records}
    screenshots: dict[str, str] = {}
    steps = []

    def shot(name: str) -> None:
        file = output / (name + ".png")
        # Capture the research view from its heading through its last visible record.
        bounds = page.locator(".studio h1").evaluate(
            """h => {const top=h.getBoundingClientRect().top + scrollY;
            const studio=h.closest('.studio').getBoundingClientRect();
            return {x:studio.left+scrollX, y:top, width:studio.width,
                    height:studio.bottom+scrollY-top};}"""
        )
        image = page.screenshot(path=file, full_page=True, clip=bounds)
        screenshots[file.name] = hashlib.sha256(image).hexdigest()

    def field(key: str, value: str) -> None:
        key_cell = page.get_by_role("rowheader", name=key, exact=True)
        expect(key_cell.locator("..").get_by_role("cell")).to_have_text(value)

    def selected(record: Row) -> None:
        field("Record id", record["record_id"])
        field("Version ref", record["version_ref"])
        field("Sha256", record["sha256"])
        expect(page.locator(".studio h3")).to_contain_text(f"Revision {record['revision']}")
        for src in record["source_refs"]:
            table = page.get_by_role("table", name="Source versions")
            row = table.get_by_role("row").filter(
                has=page.get_by_role("cell", name=src["id"], exact=True)
            )
            for k in ("version", "sha256", "visibility"):
                expect(row.get_by_role("cell", name=src[k], exact=True)).to_be_visible()
        steps.append(record["version_ref"])

    def visit(record: Row) -> None:
        entry = page.locator("ul.relations li").filter(
            has=page.get_by_text(record["version_ref"], exact=True)
        )
        entry.get_by_role("button").click()
        selected(record)

    def back() -> None:
        page.get_by_role("button", name="Back", exact=True).click()

    page.locator("button[data-group=timeline], button[data-group=goals]").first.click()
    page.locator("button[data-view=research_foundation]").click()
    page.get_by_role("button", name=goal["item"]["title"], exact=True).click()
    index = page.get_by_role("heading", name="Research records", exact=True)
    expect(index).to_be_visible()
    more = page.get_by_role("button", name="Load more", exact=True)
    while more.count():
        before = page.locator("ul.relations li").count()
        more.click()
        page.wait_for_function(
            """n => !!document.querySelector('h3') &&
            (document.querySelectorAll('ul.relations li').length > n ||
            !Array.from(document.querySelectorAll('button')).some(b => b.innerText === 'Load more'))""",
            arg=before,
        )
    expect(page.locator("ul.relations li")).to_have_count(len(records))
    shot("research-index")
    statuses = {"candidate": "Candidate generated", "waiting": "Waiting", "rejected": "Rejected"}
    for ref in receipt["contexts"].values():
        context = by_ref[ref]
        visit(context)
        data = context["payload"]["discovery"]
        field("Discovery status", statuses[data["status"]])
        field("Mode", "Offline · synthetic")
        field("Actual cost", "Unknown" if data["actual_cost"] is None else str(data["actual_cost"]))
        if data["barrier"]:
            for key in ("category", "reason", "restart_condition"):
                field(key.replace("_", " ").capitalize(), data["barrier"][key])
        shot("context-" + ref)
        (unit_link,) = [link for link in context["links"] if link["role"] == "research_unit"]
        unit = by_ref[unit_link["version_ref"]]
        page.get_by_role("button", name=re.compile(re.escape(unit["version_ref"]) + "$")).click()
        selected(unit)
        field("Question", unit["payload"]["question"])
        back()
        selected(context)
        for hyp in records:
            if hyp["kind"] != "mechanism_hypothesis" or not linked(hyp, "context_manifest", ref):
                continue
            visit(hyp)
            payload = hyp["payload"]
            for key in ("mechanism", "prediction", "falsifier"):
                field(key.capitalize(), payload[key])
            forecast_cell = (
                page.get_by_role("rowheader", name="Forecast", exact=True)
                .locator("..")
                .get_by_role("cell")
            )
            if json.loads(forecast_cell.inner_text()) != payload["forecast"]:
                raise ValueError("Displayed query forecasts differ from the pinned version")
            rivals = page.get_by_role("table", name="Competing explanations")
            for alt in payload["alternatives"]:
                expect(
                    rivals.get_by_role("row")
                    .filter(has_text=alt["explanation"])
                    .filter(has_text=alt["prediction"])
                ).to_have_count(1)
            shot("hypothesis-" + hyp["version_ref"])
            for other in records:
                if (
                    other["kind"] == hyp["kind"]
                    and other["record_id"] == hyp["record_id"]
                    and other["version_ref"] != hyp["version_ref"]
                ):
                    visit(other)
                    field("Prediction", other["payload"]["prediction"])
                    back()
                    selected(hyp)
            for review in records:
                if review["kind"] != "hypothesis_review" or not linked(
                    review, "mechanism_hypothesis", hyp["version_ref"]
                ):
                    continue
                visit(review)
                for key in ("reviewer", "generator", "disposition", "reason", "rebuttal"):
                    field(key.capitalize(), review["payload"][key])
                shot("review-" + review["version_ref"])
                back()
                selected(hyp)
            back()
            selected(context)
        back()
        expect(index).to_be_visible()
    return {"goal": goal["item"]["goal_ref"], "steps": steps, "screenshots": screenshots}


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
    export, receipt = (json.loads(p.read_bytes()) for p in (args.export, args.receipt))
    check_discoveries(export, receipt)
    args.out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=str(args.chromium))
        page = browser.new_page(locale="en-US", viewport={"width": 1450, "height": 1080})
        page.goto(f"http://127.0.0.1:{args.port}/studio")
        login = page.locator("input[name=access]")
        login.fill(code)
        login.press("Enter")
        expect(page.locator(".studio .byline")).to_contain_text(export["project_id"])
        report = navigate(page, args.out, export, receipt)
        page.locator(".byline button").click()
        expect(login).to_be_visible()
        page.reload()
        expect(login).to_be_visible()
        login.fill("invalid-synthetic-browser-code")
        login.press("Enter")
        expect(page.locator("form + [role=alert]")).to_be_visible()
        expect(page.locator(".studio")).to_have_count(0)
        report.update(
            project_id=export["project_id"], browser=browser.version, invalid_code_denied=True
        )
        browser.close()
    (args.out / "browser.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
