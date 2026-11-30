#!/usr/bin/env python3
"""Report which grype ignore rules still match anything.

Usage: grype-ignore-audit.py <rules.json> <grype-report.json>...
       grype-ignore-audit.py --self-test
  rules.json: the `ignore` list of policies/grype.yaml as JSON (yq -o=json '.ignore').
  reports:    grype JSON output scanned WITHOUT ignores (each named <image>.json).

Prints a markdown table, one row per rule, live rules first. A rule is "dead"
when it matches nothing in any report and can be deleted. Only the rule fields
this repo uses are matched: vulnerability, package.{name,type,version,location}.
"""
import json
import sys
from fnmatch import fnmatch
from pathlib import Path

SEVERITY = ["Negligible", "Unknown", "Low", "Medium", "High", "Critical"]


def matches(rule, m):
    vuln = rule.get("vulnerability")
    if vuln:
        ids = {m["vulnerability"]["id"]} | {r["id"] for r in m.get("relatedVulnerabilities", [])}
        if vuln not in ids:
            return False
    pkg, art = rule.get("package", {}), m["artifact"]
    for key in ("name", "type", "version"):
        if key in pkg and pkg[key] != art.get(key):
            return False
    if "location" in pkg and not any(fnmatch(loc["path"], pkg["location"]) for loc in art.get("locations", [])):
        return False
    return True


def audit(rules, reports):
    """reports: {image: grype_report}. Returns [(index, rule, images, max_severity)]."""
    rows = []
    for i, rule in enumerate(rules):
        hits, sev = set(), None
        for image, report in reports.items():
            for m in report.get("matches", []):
                if matches(rule, m):
                    hits.add(image)
                    s = m["vulnerability"].get("severity", "Unknown")
                    if sev is None or SEVERITY.index(s) > SEVERITY.index(sev):
                        sev = s
        rows.append((i, rule, sorted(hits), sev))
    return rows


def self_test():
    m = {"vulnerability": {"id": "GHSA-x", "severity": "High"},
         "relatedVulnerabilities": [{"id": "CVE-1"}],
         "artifact": {"name": "curl", "type": "rpm", "version": "8-1.el10",
                      "locations": [{"path": "/usr/bin/curl"}]}}
    assert matches({"vulnerability": "CVE-1", "package": {"name": "curl"}}, m)
    assert matches({"package": {"type": "rpm", "location": "/usr/**"}}, m)
    assert not matches({"vulnerability": "CVE-1", "package": {"name": "libcurl"}}, m)
    assert not matches({"vulnerability": "CVE-2", "package": {"type": "rpm"}}, m)
    assert not matches({"vulnerability": "CVE-1", "package": {"version": "8-1.el10_3"}}, m)
    rows = audit([{"vulnerability": "CVE-1"}, {"vulnerability": "CVE-9"}], {"img": {"matches": [m]}})
    assert rows[0][2:] == (["img"], "High") and rows[1][2:] == ([], None)


def main(argv):
    if argv[1:] == ["--self-test"]:
        self_test()
        print("ok")
        return
    rules = json.loads(Path(argv[1]).read_text())
    reports = {Path(p).stem: json.loads(Path(p).read_text()) for p in argv[2:]}
    rows = audit(rules, reports)
    dead = sum(1 for r in rows if not r[2])
    print(f"## grype ignore audit: {len(rows) - dead} live, {dead} dead of {len(rows)} rules\n")
    print(f"Scanned without ignores: {', '.join(sorted(reports))}\n")
    print("| # | vulnerability | package | review | max severity | matched images |")
    print("|---|---|---|---|---|---|")
    for i, rule, hits, sev in sorted(rows, key=lambda r: (not r[2], r[0])):
        pkg = ", ".join(f"{k}={v}" for k, v in rule.get("package", {}).items())
        review = rule.get("reason", "").rpartition("Review ")[2].rstrip(".") or "-"
        print(f"| {i} | {rule.get('vulnerability', '-')} | {pkg} | {review} | {sev or '-'} | "
              f"{' '.join(hits) or '**dead**'} |")


if __name__ == "__main__":
    main(sys.argv)
