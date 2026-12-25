"""Reserve a number for this actual build attempt under the Nightly concurrency group."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kv_contract as contract  # noqa: E402

env = os.environ
spec = json.loads(env["SPEC"])
planned_attempt = spec["run_attempt"]
attempt = int(env["GITHUB_RUN_ATTEMPT"])
spec["run_attempt"] = attempt
kind = spec["build_type"]
name = env["ARTIFACT_NAME"]
if kind == "preview":
    spec["version"] = re.sub(r"\.a\d+$", f".a{attempt}", spec["version"])
if kind == "nightly":
    root = "repos/" + env["GITHUB_REPOSITORY"]
    day = spec["business_date"]
    chip = spec["chip"].lower()
    n = int(env["OCCUPIED"]) + 1
    # Per-chip Nightly concurrency serializes allocation through publication.
    # Count uploaded reservations even if no tag or visible release exists.
    pages = json.loads(
        subprocess.check_output(
            [
                "gh",
                "api",
                "--paginate",
                "--slurp",
                root + "/actions/artifacts?per_page=100",
            ]
        )
    )
    trusted = {}
    existing_products = set()
    for page in pages:
        for a in page["artifacts"]:
            slot = contract.artifact_slot(a["name"], day, chip)
            if not slot:
                continue
            sequence, producer = slot
            owner = a["workflow_run"]
            rid = owner["id"]
            if rid != producer or owner["head_branch"] != env["DEFAULT_BRANCH"]:
                continue
            if rid not in trusted:
                r = json.loads(
                    subprocess.check_output(["gh", "api", f"{root}/actions/runs/{rid}"])
                )
                trusted[rid] = (
                    r["event"] in ("schedule", "workflow_dispatch")
                    and r["path"] == spec["workflow_file"]
                    and r["head_branch"] == env["DEFAULT_BRANCH"]
                    and r["head_repository"]["full_name"] == env["GITHUB_REPOSITORY"]
                )
            if trusted[rid]:
                n = max(n, sequence + 1)
                if rid == spec["run_id"] and a["name"].startswith("kvclient-nightly-"):
                    existing_products.add(
                        contract.public_id(spec["chip"], day, sequence)[0]
                    )
    # Build-only retries reuse the old plan. A failed build can reserve a
    # new slot. A published product must instead use read-only verification.
    if attempt > planned_attempt and existing_products:
        inventory = json.loads(
            subprocess.check_output(
                [
                    "gh",
                    "api",
                    "--paginate",
                    "--slurp",
                    root + "/releases?per_page=100",
                ]
            )
        )
        tags = contract.public_tags(
            [r for page in inventory for r in page], spec["chip"], day
        )
        if existing_products & tags:
            raise SystemExit(
                "Already published by this run. Re-run publish or all jobs to verify."
            )
    if not 1 <= n <= 999:
        raise SystemExit("Daily sequence exhausted")
    spec["sequence"] = n
    spec["tag"], spec["version"] = contract.public_id(spec["chip"], day, n)
    name = name.replace("kvclient-nightly-", f"kvclient-nightly-{day}-{n}-")
    Path("reservation.json").write_text(json.dumps(spec, indent=2) + "\n")
contract.check_spec(spec, "build")
value = json.dumps(spec, separators=(",", ":"))
with open(env["GITHUB_ENV"], "a") as target:
    print("SPEC=" + value, file=target)
with open(env["GITHUB_OUTPUT"], "a") as target:
    print("built_attempt=" + str(attempt), file=target)
    print("slot=" + str(spec.get("sequence") or 0), file=target)
    print("spec=" + value, file=target)
    print("name=" + name + f"-try-{attempt}", file=target)
print("BUILD_IDENTITY", value)
