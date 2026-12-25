"""Verify the original artifact and publish a complete, non-Latest prerelease."""

import hashlib
import http.client
import io
import json
import os
import re
import subprocess
import sys
import urllib.parse
import zipfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kv_contract as contract  # noqa: E402

env = os.environ
restore = env.get("RECHECK_ONLY") == "1"
repo = env["GITHUB_REPOSITORY"]
root = "repos/" + repo
sha = env["WORKFLOW_SHA"]
run = int(env["GITHUB_RUN_ID"])


def require(ok, reason):
    if not ok:
        raise SystemExit(reason)


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def api(path, method="GET", payload=None, *, pages=False, raw=False, collection=None):
    if restore:
        require(
            method == "GET" and payload is None, "Only GET is permitted on recovery"
        )
    args = ["gh", "api", "-X", method, path]
    if pages:
        args += ["--paginate", "--slurp"]
    if payload is not None:
        args += ["--input", "-", "-H", "Content-Type: application/json"]
        payload = json.dumps(payload).encode()
    body = subprocess.check_output(args, input=payload)
    if raw:
        return body
    value = json.loads(body)
    if collection:
        value = [page[collection] for page in value]
    return [row for page in value for row in page] if pages else value


def previous(visible, day):
    require(int(env["GITHUB_RUN_ATTEMPT"]) > 1, "Unexpected restore request")
    item = contract.previous_release(visible, day, env["REQUESTED_CHIP"], run)
    if not item:
        # A public description is editable. Do not let a changed Run line
        # turn failed readback into a successful "already published" skip.
        chip = env["REQUESTED_CHIP"]
        public = contract.public_tags(visible, chip, day)
        if public:
            artifacts = api(
                f"{root}/actions/runs/{run}/artifacts?per_page=100",
                pages=True,
                collection="artifacts",
            )
            for a in artifacts:
                slot = contract.artifact_slot(a["name"], day, chip)
                if slot and slot[1] == run:
                    require(
                        contract.public_id(chip, day, slot[0])[0] not in public,
                        "Public release conflicts with this run's reservation",
                    )
        print("No public release owned by this run")
        raise SystemExit(0)
    ids = re.findall(r"(?m)^Artifact: ([1-9][0-9]*)\r?$", item["body"])
    require(
        len(ids) == 1 and item["target_commitish"] == sha, "Ambiguous public artifact"
    )
    return int(ids[0])


# A publish-only retry keeps the original plan and job outputs. A full rerun
# must re-establish them from the immutable GitHub artifact, never today's HEAD.
if not restore:
    spec = contract.checked_json(env["SPEC"])
    contract.check_spec(
        spec,
        "publish",
        original=contract.checked_json(env["INITIAL_PLAN"]),
        attempt=int(env["BUILT_ATTEMPT"]),
        issued=int(env["SLOT"]),
    )
    aid = int(env["ARTIFACT"])
require(
    repo == contract.FORK and env["GITHUB_REF"] == "refs/heads/develop",
    "Unexpected publishing ref",
)
run_info = api(f"{root}/actions/runs/{run}")
created = datetime.fromisoformat(run_info["created_at"].replace("Z", "+00:00"))
require(created.tzinfo, "Run business day mismatch")
day = created.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
require(
    run_info["id"] == run
    and run_info["path"] == contract.FLOW
    and run_info["head_sha"] == sha
    and run_info["event"] == env["GITHUB_EVENT_NAME"]
    and run_info["head_branch"] == "develop"
    and run_info["repository"]["full_name"]
    == run_info["head_repository"]["full_name"]
    == repo,
    "GitHub run identity mismatch",
)
if restore:
    visible = api(root + "/releases?per_page=100", pages=True)
    aid = previous(visible, day)
artifact = f"{root}/actions/artifacts/{aid}"
info = api(artifact)
require(
    info["workflow_run"]["id"] == run
    and info["workflow_run"]["head_sha"] == sha
    and not info["expired"],
    "Wrong or expired artifact",
)
archive = api(artifact + "/zip", raw=True)
pinned = info["digest"] if restore else env["DIGEST"]
require(digest(archive) == pinned.removeprefix("sha256:"), "Artifact digest mismatch")
with zipfile.ZipFile(io.BytesIO(archive)) as z:
    names = z.namelist()
    require(len(names) == 3 and len(set(names)) == 3, "Expected exactly three assets")
    (wheel,) = [name for name in names if name.endswith(".whl")]
    contract.delivery_limits(wheel, {i.filename: i.file_size for i in z.infolist()})
    blobs = {name: z.read(name) for name in names}

row = contract.checked_json(blobs["wheel-result.json"])
if restore:
    spec = {
        k: v for k, v in row.items() if k not in {"filename", "sha256", "ucm_version"}
    }
    contract.check_spec(spec, "restore")
require(day == spec["business_date"], "Run business day mismatch")
require(
    int(run_info["run_attempt"]) >= spec["run_attempt"], "GitHub run identity mismatch"
)
n, chip = spec["sequence"], spec["chip"]
tag, version = contract.public_id(chip, day, n)
expected_name = (
    f"kvclient-nightly-{day}-{n}-{spec['source_sha'][:12]}-"
    f"{chip.lower()}-arm64-cp312-{run}-try-{spec['run_attempt']}"
)
require(info["name"] == expected_name, "Unexpected source, chip or build attempt")
require(wheel == contract.wheel_filename(version), "Unexpected Wheel name")
names = [wheel, "wheel-result.json", "SHA256SUMS"]
h = digest(blobs[wheel])
contract.check_product(row, spec, h, row.get("ucm_version"))
manifest = digest(blobs["wheel-result.json"])
require(
    (restore or manifest == env["MANIFEST"])
    and blobs["SHA256SUMS"] == f"{h}  {wheel}\n".encode(),
    "Manifest or checksum mismatch",
)
title = f"KV Client FAKE · {chip} arm64 cp312 · {version}"
note = (
    "A5 functional target: generic ascend, UCM PIN on, KV Client PIN off. Build/load checks used CANN 9.1.0 / 910B.\n"
    if chip == "A5"
    else ""
)
marker = (
    f"Source: https://github.com/{spec['source_repository']}/commit/{spec['source_sha']}\n"
    f"Workflow: {sha}\nRun: https://github.com/{repo}/actions/runs/{run}\n"
    f"{note}"
    "ARM64 installation & loading passed. Device validation not performed.\n"
    f"Artifact: {aid}\nManifest SHA256: {manifest}\nWheel SHA256: {h}"
)


def tag_exists():
    refs = api(root + "/git/matching-refs/tags/" + tag)
    return any(r["ref"] == "refs/tags/" + tag for r in refs)


if not restore:
    visible = api(root + "/releases?per_page=100", pages=True)
# A publish-only retry can reuse an old plan. Do not publish a second automatic tag.
# A retry of an already public tag is read-only. It must still verify
# its own downloads even when a newer manual tag appeared in between.
public = contract.public_tags(visible, chip, day)
own_public = tag in public
if not restore and spec["run_attempt"] > 1 and not own_public and public:
    require(
        not contract.previous_release(visible, day, chip, run),
        "Different slot already published by this run",
    )
if restore:
    require(own_public, "Original version is no longer public")
elif env["ONCE_DAILY"] == "true" and not own_public and public:
    print("Another Nightly is already public for this chip and date:", sorted(public))
    with open(env["GITHUB_OUTPUT"], "a") as output:
        print("duplicate=true", file=output)
    raise SystemExit(0)
releases = [r for r in visible if r["tag_name"] == tag]
if releases:
    (release,) = releases
    require(
        release["prerelease"]
        and release["body"].replace("\r\n", "\n") == marker
        and release["target_commitish"] == sha,
        "Release identity conflict",
    )
else:
    require(not restore and not tag_exists(), "Unowned tag")
    release = api(
        root + "/releases",
        "POST",
        dict(
            tag_name=tag,
            name=title,
            body=marker,
            draft=True,
            prerelease=True,
            target_commitish=sha,
            make_latest="false",
        ),
    )
require(type(release["id"]) is int and release["id"] > 0, "Invalid release ID")
path = f"{root}/releases/{release['id']}"


def upload(name):
    require(not restore, "Recovery must not upload any data")
    # The asset endpoint requires a fixed byte length. Never follow a redirect with GH_TOKEN.
    data = blobs[name]
    endpoint = f"/{path}/assets?name=" + urllib.parse.quote(name, safe="")
    headers = {
        "Authorization": "Bearer " + env["GH_TOKEN"],
        "User-Agent": "kvclient-wheel",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/octet-stream",
        "Content-Length": str(len(data)),
    }
    conn = http.client.HTTPSConnection("uploads.github.com", timeout=120)
    try:
        conn.request("POST", endpoint, body=data, headers=headers)
        response = conn.getresponse()
        require(
            response.status == 201, f"Upload failed for {name}: HTTP {response.status}"
        )
        item = json.load(response)
    finally:
        conn.close()
    require(
        item["name"] == name
        and item["state"] == "uploaded"
        and item["size"] == len(data)
        and item["digest"] == "sha256:" + digest(data),
        f"Upload verification failed for {name}",
    )


def inspect():
    current = api(path)
    require(
        current.get("id") == release["id"]
        and current["tag_name"] == tag
        and current["target_commitish"] == sha
        and current["body"].replace("\r\n", "\n") == marker
        and current["prerelease"] is True
        and type(current["draft"]) is bool,
        "Release changed",
    )
    assets = api(path + "/assets?per_page=100", pages=True)
    seen = set()
    ids = set()
    urls = {}
    for item in assets:
        name = item["name"]
        require(
            name in blobs
            and name not in seen
            and type(item.get("id")) is int
            and item["id"] > 0
            and item["id"] not in ids
            and item["state"] == "uploaded"
            and type(item["size"]) is int
            and item["size"] == len(blobs[name])
            and item["digest"] == "sha256:" + digest(blobs[name]),
            "Unexpected, incomplete or conflicting asset",
        )
        ids.add(item["id"])
        seen.add(name)
        if not current["draft"]:
            url = item["browser_download_url"]
            contract.asset_url(url, tag, name)
            urls[name] = [url, digest(blobs[name])]
    return current, set(names) - seen, urls


current, missing, urls = inspect()
require(not own_public or not current["draft"], "Release unexpectedly became a draft")
if current["draft"]:
    for name in names:
        if name in missing:
            upload(name)
    current, missing, _ = inspect()
    require(
        current["draft"] and not missing and not tag_exists(),
        "Incomplete draft or tag conflict",
    )
    api(path, "PATCH", dict(draft=False, prerelease=True, make_latest="false"))
    current, missing, urls = inspect()
ref = api(root + "/git/ref/tags/" + tag)
require(
    not missing
    and not current["draft"]
    and ref.get("ref") == "refs/tags/" + tag
    and ref["object"]["type"] == "commit"
    and ref["object"]["sha"] == sha,
    "Published state does not match workflow SHA",
)
require(len(urls) == len(names), "Missing download URLs")
with open(env["GITHUB_OUTPUT"], "a") as output:
    print("tag=" + tag, file=output)
    print("urls=" + json.dumps(urls, separators=(",", ":")), file=output)
print(current["html_url"])
