"""Classify changes and lock the exact SDK revision. No publication."""

import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kv_contract as contract  # noqa: E402

env = os.environ
event = env["GITHUB_EVENT_NAME"]
data = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text())
repo = env["GITHUB_REPOSITORY"]
upstream = "ModelEngine-Group/unified-cache-management"
root = "repos/" + repo
run = int(env["GITHUB_RUN_ID"])
attempt = int(env["GITHUB_RUN_ATTEMPT"])
dispatch = data.get("inputs") or {}
target = dispatch.get("target", "")
daily_date = dispatch.get("daily_date", "")
base = env["KVCLIENT_BASE_VERSION"]
default = "refs/heads/" + data["repository"]["default_branch"]


def require(ok, reason):
    if not ok:
        raise SystemExit(reason)


def api(path, pages=False):
    args = ["gh", "api", path]
    if pages:
        args += ["--paginate", "--slurp"]
    out = json.loads(subprocess.check_output(args))
    return [row for page in out for row in page] if pages else out


def output(key, value):
    with open(env["GITHUB_OUTPUT"], "a") as output_file:
        print(f"{key}={value}", file=output_file)


def skip(reason):
    print(reason)
    output("build", "false")
    raise SystemExit(0)


def require_write(*actors):
    for login in set(actors):
        require(re.fullmatch(r"[\w.-]+(?:\[bot\])?", login), "Invalid login")
        access = api(f"{root}/collaborators/{login}/permission")["permission"]
        require(access in ("write", "maintain", "admin"), "Write permission required")


def relevant(path):
    return path.startswith(
        (
            "kv_semantics/",
            "ucm/",
            "cmake/",
            ".github/release/",
            ".github/kvclient/",
            ".github/actions/",
            ".github/workflows/",
        )
    ) or path in {
        "CMakeLists.txt",
        "MANIFEST.in",
        "setup.py",
        "pyproject.toml",
        "version.ini",
        "requirements-build.txt",
        "ucm_patch.pth",
        "README.md",
        "LICENSE",
        "scripts/materialize_version.py",
    }


require(
    re.fullmatch(r"(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}", base), "Bad base version"
)
pr_data = {}
tag = date = sequence = None
chip = "A2"
if event == "schedule":
    chip = env.get("SCHEDULE_CHIP") or "A2"
elif event == "workflow_dispatch":
    chip = dispatch.get("chip") or "A2"
require(
    chip in ("A2", "A5"),
    "Select A2 or A5 via KVCLIENT_NIGHTLY_CHIP (schedule) or chip (manual)",
)
if daily_date:
    require(
        event == "workflow_dispatch"
        and target == "nightly"
        and chip == "A5"
        and re.fullmatch(r"[0-9]{8}", daily_date),
        "daily_date requires an A5 Nightly dispatch",
    )
    require(env.get("ENABLED") == "true", "Nightly publication is not enabled")
require(
    chip == "A2" or event == "schedule" or target in ("preview", "nightly"),
    "A5 only supports preview and nightly. PR checks use A2.",
)
if event == "pull_request" or event == "issue_comment" or target == "pr-head":
    kind = "pr"
    if event == "pull_request":
        pr = data["pull_request"]
        if pr["draft"]:
            skip("Draft PR: deferred until ready_for_review")
        number = int(data["number"])
        require(
            pr["base"]["ref"] == "develop" and pr["base"]["repo"]["full_name"] == repo,
            "Wrong PR target",
        )
        # If GitHub truncates the list or the PR has moved, conservatively build.
        if pr.get("changed_files", 3001) <= 3000:
            files = api(f"{root}/pulls/{number}/files?per_page=100", True)
            latest = api(f"{root}/pulls/{number}")
            same = all(pr[k]["sha"] == latest[k]["sha"] for k in ("head", "base"))
            if (
                same
                and len(files) == pr["changed_files"]
                and files
                and not any(
                    relevant(f["filename"]) or relevant(f.get("previous_filename", ""))
                    for f in files
                )
            ):
                skip("No native build inputs changed")
        mode, sha, src = "merge", env["GITHUB_SHA"], repo
        branch = f"refs/pull/{number}/merge"
        require(
            env["GITHUB_REF"] == branch and sha != pr["head"]["sha"],
            "Merge commit required",
        )
    else:
        require(
            env["GITHUB_REF"] == default,
            "PR rebuild must use the default branch workflow",
        )
        if event == "issue_comment":
            comment = data["comment"]
            require(
                comment["body"].strip()
                == "/kvclient-build wheel profile=ascend-arm64-cp312",
                "Expected /kvclient-build wheel profile=ascend-arm64-cp312",
            )
            number = data["issue"]["number"]
            actor = comment["user"]["login"]
        else:
            require(
                re.fullmatch(r"[1-9]\d*", dispatch["pr_number"]), "Expected a PR number"
            )
            number = int(dispatch["pr_number"])
            actor = env["GITHUB_ACTOR"]
        require_write(actor, env["GITHUB_ACTOR"], env["TRIGGERING_ACTOR"])
        pr = api(f"{root}/pulls/{number}")
        require(
            pr["state"] == "open"
            and not pr["draft"]
            and pr["base"]["ref"] == "develop"
            and pr["base"]["repo"]["full_name"] == repo,
            "Expected an open, ready develop PR",
        )
        mode, sha, src = "head", pr["head"]["sha"], pr["head"]["repo"]["full_name"]
        branch = pr["head"]["ref"]
    pr_data = dict(
        pr_number=number,
        pr_repository=repo,
        pr_mode=mode,
        base_sha=pr["base"]["sha"],
        head_repository=pr["head"]["repo"]["full_name"],
        head_sha=pr["head"]["sha"],
    )
    version = f"{base}.dev0+pr.{number}.{mode}.g{sha[:12]}"
    label = f"pr-{number}-{mode}"
else:
    src, branch = upstream, "develop"
    require(not dispatch.get("pr_number"), "Unexpected PR number")
    if event == "push":
        # Pin only this branch smoke test. New previews and nightly runs resolve develop live.
        sha = "1e3097aa2f336dd981ebce64b999337cc889b1ce"
        delta = api(f"{root}/compare/{sha}..." + env["GITHUB_SHA"])
        # Only the complete package code may differ from the pinned clean base.
        # New PRs are independent of this legacy, artifact-only push path.
        expected = {".github/workflows/kvclient-wheel.yml"} | {
            ".github/kvclient/" + name
            for name in [
                "build.sh",
                "dispatch_nightly.py",
                "identity.py",
                "kv_contract.py",
                "nightly-v2.json",
                "package_wheel.py",
                "plan.py",
                "publish.py",
                "readback.py",
                "runner.sh",
                "seal.py",
                "test_dispatch_nightly.py",
                "test_split.py",
                "verify_install.py",
            ]
        }
        files = delta["files"]
        require(
            delta["merge_base_commit"]["sha"] == sha
            and len(files) == len(expected)
            and all(f["status"] == "added" for f in files)
            and {f["filename"] for f in files} == expected,
            "Unexpected fork delta",
        )
        # The isolated branch may request an artifact-only A5 trial of current develop.
        if (
            (data.get("head_commit") or {})
            .get("message", "")
            .lower()
            .startswith("a5 preview:")
        ):
            chip = "A5"
            sha = api(f"repos/{upstream}/branches/develop")["commit"]["sha"]
    else:
        require(
            event == "schedule" or target in ("preview", "nightly"), "Unknown event"
        )
        sha = api(f"repos/{upstream}/branches/develop")["commit"]["sha"]
    if event == "schedule" or target == "nightly":
        require(env["GITHUB_REF"] == default, "Nightly requires the default branch")
        kind = "nightly"
        created = api(f"{root}/actions/runs/{run}")["created_at"]
        date = (
            dt.datetime.fromisoformat(created.replace("Z", "+00:00"))
            .astimezone(ZoneInfo("Asia/Shanghai"))
            .strftime("%Y%m%d")
        )
        require(
            repo == "xiaotangyuan528/unified-cache-management" and env.get("SLOTS"),
            "Missing trusted nightly inventory",
        )
        # Do not give a version to the plan. The actual build attempt owns its number.
        slot = ("a5-" if chip == "A5" else "") + date
        prior = json.loads(env["PUBLISHED"]).get(slot)
        require(prior is not False, "Conflicting public Nightly tags for " + slot)
        if event == "schedule" or daily_date:
            require(
                not daily_date or daily_date == date,
                "Beijing business date changed before dispatch",
            )
            if prior:
                skip("Already published for this chip and date: " + prior)
        output("occupied", str(json.loads(env["SLOTS"]).get(slot, 0)))
        label, version = "nightly", None
    else:
        label = kind = "preview"
        suffix = ".a5" if chip == "A5" else ""
        version = f"{base}.dev0+preview{suffix}.g{sha[:12]}.r{run}.a{attempt}"

require(re.fullmatch("[0-9a-f]{40}", sha), "Invalid source SHA")
require(re.fullmatch("[0-9a-f]{40}", env["WORKFLOW_SHA"]), "Invalid workflow SHA")
target_fields = contract.target_fields(chip)
spec = dict(
    schema_version=2,
    distribution="uc-manager-kvclient-fake",
    version=version,
    build_type=kind,
    tag=tag,
    business_date=date,
    sequence=sequence,
    source_repository=src,
    source_branch=branch,
    source_sha=sha,
    workflow_repository=repo,
    workflow_file=".github/workflows/kvclient-wheel.yml",
    workflow_sha=env["WORKFLOW_SHA"],
    run_id=run,
    run_attempt=attempt,
    runtime="ascend",
    platform="linux_aarch64",
    python_abi="cp312",
    **target_fields,
    backend="FAKE",
    providers={"compiled": ["FAKE"], "validated": []},
    **pr_data,
)
contract.check_spec(spec, "plan")
output("chip", chip)
output("spec", json.dumps(spec, separators=(",", ":")))
output("name", f"kvclient-{label}-{sha[:12]}-{chip.lower()}-arm64-cp312-{run}")
output("build", "true")
print(kind, sha, version, tag)
