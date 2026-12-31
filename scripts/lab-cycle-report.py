#!/usr/bin/env python3
"""Aggregate one Netris lab cycle into a management-readable report.

Reads the JUnit XML each profile job uploaded, and writes:

  summary.md   appended to the GitHub step summary, so the run URL itself is
               the shareable link
  report.md    the same content as a standalone file
  report.csv   one row per test, for spreadsheet use
  report.json  machine-readable, for trending across cycles

Deliberately has no dependencies outside the standard library: the report job
runs on a plain ubuntu-latest runner with nothing installed.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

# Profile -> what it is for, in words a reader outside the team understands.
PROFILES = {
    "full": "Everything the all-services deployment can run",
    "vmaas": "Service disablement and the CSI install switch",
    "caas": "Paths that need provider networking switched off",
    "bmaas": "BMaaS networking, which needs no Kubernetes network manager",
}

STATUS_ORDER = ["passed", "failed", "error", "skipped"]


def parse_junit(path: Path) -> list[dict]:
    """Return one record per testcase in a JUnit XML file."""
    try:
        tree = ET.parse(path)
    except ET.ParseError as exc:
        print(f"::warning::could not parse {path}: {exc}")
        return []
    out = []
    for tc in tree.iter("testcase"):
        status, detail = "passed", ""
        for child in tc:
            if child.tag == "failure":
                status, detail = "failed", child.get("message") or ""
            elif child.tag == "error":
                status, detail = "error", child.get("message") or ""
            elif child.tag == "skipped":
                status, detail = "skipped", child.get("message") or ""
        module = tc.get("file") or tc.get("classname", "").replace(".", "/")
        out.append({
            "module": module,
            "test": tc.get("name", ""),
            "status": status,
            "seconds": round(float(tc.get("time") or 0)),
            "detail": " ".join(detail.split())[:300],
        })
    return out


def collect(results_dir: Path) -> dict[str, list[dict]]:
    """Map profile name -> its test records, from results-<profile>/ dirs."""
    found: dict[str, list[dict]] = {}
    for child in sorted(results_dir.iterdir()) if results_dir.is_dir() else []:
        if not child.is_dir() or not child.name.startswith("results-"):
            continue
        profile = child.name[len("results-"):]
        records: list[dict] = []
        for xml in sorted(child.rglob("*.xml")):
            records.extend(parse_junit(xml))
        found[profile] = records
    return found


def counts(records: list[dict]) -> Counter:
    return Counter(r["status"] for r in records)


def bar(c: Counter) -> str:
    total = sum(c.values())
    if not total:
        return "no results"
    return " / ".join(
        f"{c[s]} {s}" for s in STATUS_ORDER if c[s]
    ) + f"  (of {total})"


def render(found: dict[str, list[dict]], run_url: str, osac_ref: str) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    overall = Counter()
    for records in found.values():
        overall += counts(records)
    total = sum(overall.values())
    passed = overall["passed"]
    rate = f"{100 * passed / total:.0f}%" if total else "n/a"

    lines = [
        "# OSAC Netris lab — full cycle report",
        "",
        f"**Run:** {run_url}",
        f"**Finished:** {now}  **OSAC under test:** `{osac_ref}`",
        "",
        f"## Headline: {passed} of {total} tests passed ({rate})",
        "",
        "| Profile | What it covers | Result |",
        "|---|---|---|",
    ]
    for name, purpose in PROFILES.items():
        records = found.get(name)
        if records is None:
            lines.append(f"| `{name}` | {purpose} | not run |")
            continue
        lines.append(f"| `{name}` | {purpose} | {bar(counts(records))} |")

    missing = [p for p in PROFILES if p not in found]
    if missing:
        lines += [
            "",
            "> Profiles with no results in this cycle: "
            + ", ".join(f"`{p}`" for p in missing)
            + ". Either they were not selected, or their job failed before "
              "the tests ran — check the job logs in the run above.",
        ]

    # Failures and errors, grouped by module so one broken fixture reads as
    # one problem rather than as N defects.
    lines += ["", "## Failures and errors, grouped by module", ""]
    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for profile, records in found.items():
        for r in records:
            if r["status"] in ("failed", "error"):
                grouped[(profile, r["module"])].append(r)
    if not grouped:
        lines.append("None. Every executed test passed or was skipped.")
    else:
        lines += ["| Profile | Module | Count | First message |", "|---|---|---|---|"]
        for (profile, module), rs in sorted(grouped.items()):
            first = rs[0]["detail"][:150].replace("|", "\\|") or "—"
            lines.append(f"| `{profile}` | `{module}` | {len(rs)} | {first} |")

    # Skips: each one is a test the lab could not exercise, which is the
    # number that matters for coverage claims.
    lines += ["", "## Skipped, with the reason given", ""]
    skips: dict[str, list[dict]] = defaultdict(list)
    for profile, records in found.items():
        for r in records:
            if r["status"] == "skipped":
                skips[profile].append(r)
    if not any(skips.values()):
        lines.append("None.")
    else:
        lines += ["| Profile | Test | Reason |", "|---|---|---|"]
        for profile, rs in sorted(skips.items()):
            for r in sorted(rs, key=lambda x: x["test"]):
                reason = (r["detail"] or "—")[:150].replace("|", "\\|")
                lines.append(f"| `{profile}` | `{r['test']}` | {reason} |")

    lines += [
        "",
        "## How to read this",
        "",
        "Each profile is a different OSAC installation on the same hardware.",
        "A test appears under exactly one profile — the one whose configuration",
        "it needs. A failure count is not a defect count: several tests often",
        "share a single root cause, so triage happens before any bug is filed.",
        "",
        "Full per-test detail is in the `cycle-report` artifact attached to the",
        "run (`report.csv` and `report.json`).",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results-dir", required=True, type=Path)
    ap.add_argument("--out-dir", required=True, type=Path)
    ap.add_argument("--run-url", default="")
    ap.add_argument("--osac-ref", default="")
    args = ap.parse_args()

    found = collect(args.results_dir)
    args.out_dir.mkdir(parents=True, exist_ok=True)

    summary = render(found, args.run_url, args.osac_ref)
    (args.out_dir / "summary.md").write_text(summary)
    (args.out_dir / "report.md").write_text(summary)

    rows = [
        {"profile": p, **r}
        for p, records in sorted(found.items())
        for r in records
    ]
    with (args.out_dir / "report.csv").open("w", newline="") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["profile", "module", "test", "status",
                            "seconds", "detail"])
        writer.writeheader()
        writer.writerows(rows)

    (args.out_dir / "report.json").write_text(json.dumps({
        "generated": datetime.now(timezone.utc).isoformat(),
        "run_url": args.run_url,
        "osac_ref": args.osac_ref,
        "totals": dict(Counter(r["status"] for r in rows)),
        "per_profile": {
            p: dict(counts(records)) for p, records in sorted(found.items())
        },
        "tests": rows,
    }, indent=2))

    print(f"{len(rows)} tests across {len(found)} profiles")
    # A cycle with no results at all is a broken cycle, not a passing one.
    return 0 if rows else 1


if __name__ == "__main__":
    raise SystemExit(main())
