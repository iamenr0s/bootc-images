#!/usr/bin/env python3
"""Turn failed vulnerability scans into pinned ignore rules, when no fix is installable.

Usage: autoheal.py collect <grype.json> <image> <distro> <version> <arch>
       autoheal.py apply <policy.yaml> <jobs.json> <findings-dir> <out-dir>
       autoheal.py --self-test
  collect: prints the High/Critical findings as JSON, each with the reason it can't
           be healed (`blocked`, null when it can). Queries the image with podman.
  apply:   jobs.json is the failed run's jobs (GitHub API). Appends rules to the policy
           and writes, only when there is something to say:
             pr.md               healed findings (the PR body)
             blocked.md          findings that need a human
             retry.md            failures that are not scan findings
             cves-<distro>-<version>.md  healed findings, in rescan.yml's issue format
"""
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SCAN_STEP = "Vulnerability scan"  # step name in build.yml


def podman(image, *cmd):
    r = subprocess.run(["podman", "run", "--rm", image, *cmd], capture_output=True, text=True, check=False)
    return r.returncode, r.stdout.split()


def repo_state(image, owners, run=podman):
    """Returns ({packages in the repos}, {packages with an update}), or None if a repo is down."""
    # skip_if_unavailable=0: a dead mirror must fail, not look like "no update"
    query = ["dnf", "-q", "--refresh", "--setopt=*.skip_if_unavailable=0", "repoquery", "--qf", "%{name}\n"]
    rc1, available = run(image, *query, *sorted(owners))
    rc2, updates = run(image, *query, "--upgrades")
    return None if rc1 or rc2 else (set(available), set(updates))


def collect(report, image, run=podman):
    findings = []
    for m in report["matches"]:
        vuln, art = m["vulnerability"], m["artifact"]
        if vuln["severity"] not in ("High", "Critical"):
            continue
        owner = art["name"]
        if art["type"] != "rpm":
            # every file of the finding must belong to one RPM
            paths = sorted({loc["path"] for loc in art.get("locations", [])})
            rc, owners = run(image, "rpm", "-qf", "--qf", "%{NAME}\n", *paths) if paths else (1, [])
            owner = owners[0] if rc == 0 and len(set(owners)) == 1 else None
        findings.append({"id": vuln["id"], "severity": vuln["severity"], "name": art["name"],
                         "version": art["version"], "type": art["type"], "owner": owner,
                         "fix": ", ".join(vuln.get("fix", {}).get("versions", []))})
    owners = {f["owner"] for f in findings if f["owner"]}
    state = repo_state(image, owners, run) if owners else None
    for f in findings:
        if not f["owner"]:
            f["blocked"] = "not owned by a single RPM"
        elif state is None:
            f["blocked"] = "distro repos could not be queried"
        elif f["owner"] not in state[0]:
            f["blocked"] = f"{f['owner']} is not in the distro repos"
        elif f["owner"] in state[1]:
            f["blocked"] = f"an update of {f['owner']} is installable"
        else:
            f["blocked"] = None
    return findings


def match_lines(f):
    # json.dumps: a JSON string is a valid double-quoted YAML scalar
    return (f"  - vulnerability: {json.dumps(f['id'])}\n"
            f"    package: {{ name: {json.dumps(f['name'])}, version: {json.dumps(f['version'])}, "
            f"type: {json.dumps(f['type'])} }}\n")


def describe(f):
    return f"- {f['id']} ({f['severity']}) in {f['name']} {f['version']}"  # same line as rescan.yml


def apply(policy, jobs, legs, today):
    """legs: {"<distro> <version>, <arch>": findings}. Returns (new policy, {out file: text})."""
    healed, blocked, retry, per_image = {}, [], [], {}
    for job in jobs:
        if job["conclusion"] not in ("failure", "timed_out") or job["name"] == "build-result":
            continue
        failed = [s["name"] for s in job.get("steps", []) if s["conclusion"] == "failure"]
        leg = job["name"].removeprefix("build (").removesuffix(")")
        if failed != [SCAN_STEP] or not legs.get(leg):
            retry.append(f"- {job['name']}: {', '.join(failed) or job['conclusion']}")
            continue
        for f in legs[leg]:
            if f["blocked"]:
                blocked.append(f"{describe(f)} ({leg}): {f['blocked']}; wanted {f['fix']}")
                continue
            healed.setdefault(match_lines(f), (f, []))[1].append(leg)
            image = leg.split(",")[0].replace(" ", "-")
            per_image.setdefault(f"cves-{image}.md", {})[describe(f)] = None

    new = {rule: v for rule, v in healed.items() if rule not in policy}
    if new:
        policy = policy.rstrip("\n") + f"\n\n  # autoheal {today}: no newer package in the distro repos.\n"
        for rule, (f, _) in new.items():
            reason = (f"No installable fix: {f['owner']} is the newest in the distro repos "
                      f"(scanner wants {f['fix']}). Verified {today} by autoheal.")
            policy += f"{rule}    reason: {json.dumps(reason)}\n"
    out = {"blocked.md": blocked, "retry.md": retry, **{k: list(v) for k, v in per_image.items()},
           "pr.md": [f"{describe(f)}; wanted {f['fix']} ({'; '.join(where)})" for f, where in new.values()]}
    return policy, {k: "\n".join(v) + "\n" for k, v in out.items() if v}


def self_test():
    def match(name, kind="rpm", severity="High", path="/x"):
        return {"vulnerability": {"id": "CVE-1", "severity": severity, "fix": {"versions": ["2"]}},
                "artifact": {"name": name, "version": "1:1-1.el10", "type": kind, "locations": [{"path": path}]}}

    def fake(_image, *cmd, down=False):
        if cmd[0] == "rpm":
            return (0, ["python3-lib"]) if cmd[-1] == "/owned" else (1, ["error:"])
        return int(down), ["stale"] if "--upgrades" in cmd else ["ok", "stale", "python3-lib"]

    report = {"matches": [match("ok"), match("stale"), match("gone"), match("ok", severity="Medium"),
                          match("lib", "python", path="/owned"), match("lib", "python", path="/loose")]}
    blocked = [f["blocked"] for f in collect(report, "img", fake)]
    assert blocked == [None, "an update of stale is installable", "gone is not in the distro repos",
                       None, "not owned by a single RPM"], blocked
    down = collect({"matches": [match("ok")]}, "img", lambda *a: fake(*a, down=True))
    assert down[0]["blocked"] == "distro repos could not be queried"

    def job(name, *failed):
        return {"name": name, "conclusion": "failure" if failed else "success",
                "steps": [{"name": s, "conclusion": "failure"} for s in failed]}

    ok, stale = collect(report, "img", fake)[:2]
    jobs = [job("build (centos 10, amd64)", SCAN_STEP), job("build (centos 10, arm64)", SCAN_STEP),
            job("build (fedora 44, amd64)", "Build"), job("build (fedora 43, amd64)", SCAN_STEP),
            job("build (rockylinux 10, amd64)"), job("build-result", "Run test")]
    legs = {"centos 10, amd64": [ok, stale], "centos 10, arm64": [ok], "fedora 43, amd64": [],
            "rockylinux 10, amd64": [dict(ok, id="CVE-OLD-ATTEMPT")]}
    policy, out = apply("ignore:\n", jobs, legs, "2026-01-01")
    assert policy.count('vulnerability: "CVE-1"') == 1 and "OLD-ATTEMPT" not in policy
    assert 'version: "1:1-1.el10"' in policy
    assert out["retry.md"].splitlines() == ["- build (fedora 44, amd64): Build",
                                            f"- build (fedora 43, amd64): {SCAN_STEP}"]
    assert out["blocked.md"].count("\n") == 1 and "stale" in out["blocked.md"]
    assert out["cves-centos-10.md"] == "- CVE-1 (High) in ok 1:1-1.el10\n"
    again, out = apply(policy, jobs, legs, "2026-01-02")
    assert again == policy and "pr.md" not in out


def main(argv):
    if argv[1:] == ["--self-test"]:
        self_test()
        print("ok")
    elif len(argv) == 7 and argv[1] == "collect":
        report, image, distro, version, arch = argv[2:]
        json.dump({"leg": f"{distro} {version}, {arch}",
                   "findings": collect(json.loads(Path(report).read_text()), image)}, sys.stdout, indent=1)
    elif len(argv) == 6 and argv[1] == "apply":
        policy, jobs, findings, outdir = map(Path, argv[2:])
        files = [json.loads(p.read_text()) for p in sorted(findings.rglob("*.json"))]
        text, out = apply(policy.read_text(), json.loads(jobs.read_text()),
                          {f["leg"]: f["findings"] for f in files},
                          datetime.now(timezone.utc).date().isoformat())
        policy.write_text(text)
        for name, body in out.items():
            (outdir / name).write_text(body)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
