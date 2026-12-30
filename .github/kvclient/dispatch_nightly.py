#!/usr/bin/env python3
"""Check one chip or request the joint Beijing-day Nightly (Python 3.9+).

    python3 .github/kvclient/dispatch_nightly.py --status --chip A2 --date 20261229
    python3 .github/kvclient/dispatch_nightly.py --check --chip A2
    python3 .github/kvclient/dispatch_nightly.py --run --chip A2
    python3 .github/kvclient/dispatch_nightly.py --run  # A5, as before

--status is GET-only and needs Actions and Contents read. It reports the latest
build separately from the public candidate. An incomplete result never authorizes
a dispatch. Only --status accepts a historical date. --run always supplies today's
Beijing date and refuses to retry failed or uncertain work automatically.
Use a synchronized host clock and pass --date when a batch has a fixed date.
ready means no matching run or release. Only already_published is eligible for
the consumer's own verification. An earlier latest_published can coexist with
a failed latest_build. Save the receipt while the Actions artifacts still exist.
run_attempt identifies the actual build, published_attempt the verified publish.
A manifest receipt binds the digest to Actions. Legacy receipts require extra
care comparing the downloaded manifest, Release and original Run identity.

This standalone file installs no scheduler. One invocation covers all ten targets on v3.
Use an injected GH_TOKEN / GITHUB_TOKEN, GitHub CLI, or an existing Git
credential for the fork owner. Limit the token to this fork, Actions write,
Contents read and Variables read. A check makes GET requests only. It cannot
prove POST access. Exit 0 means ready, already covered, or accepted by GitHub,
not successful publication. On an uncertain POST, inspect Actions before retrying.

GitHub schedules the full matrix at 02:00 Asia/Shanghai. Schedules may
be delayed. Set KVCLIENT_NIGHTLY_TRIGGER to external only after verifying
the external job. Unset it to restore GitHub scheduling. Leave daily_date empty
in the GitHub UI only for an intentional, separately numbered rebuild.
"""

import argparse
import base64
import http.client
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

REPO = "xiaotangyuan528/unified-cache-management"
REF = "develop"
FILE = ".github/workflows/kvclient-wheel.yml"
WORKFLOW = "/actions/workflows/kvclient-wheel.yml"
API = f"https://api.github.com/repos/{REPO}"
WEB = f"https://github.com/{REPO}"
BEIJING = timezone(timedelta(hours=8))
BASE_VERSION = "0.1.0"
BATCH = "10-wheel"
BATCH_TAG = "kvclient-nightly/daily-develop-"
# One inventory used by the matrix, publisher and standalone daily dispatcher.
# backend, platform passed to setup.py, Python ABI, manylinux floor
PROFILES = {
    "A2": ("cann-a2", "ascend", "cp312", "2_34"),
    "A3": ("cann-a3", "ascend-a3", "cp312", "2_34"),
    "A5": ("cann-a5", "ascend-a5", "cp312", "2_34"),
    "CU130": ("cuda-cu130", "cuda", "cp312", "2_28"),
    "CU132": ("cuda-cu132", "cuda", "cp314", "2_28"),
}
ARCHES = {"arm64": "aarch64", "amd64": "x86_64"}


def targets(version):
    """All ten public file identities, independent of the order of completion."""
    result = {}
    for chip, (backend, runtime, abi, floor) in PROFILES.items():
        for architecture, machine in ARCHES.items():
            key = f"{chip.lower()}-{architecture}-{abi}"
            platform = f"manylinux_{floor}_{machine}"
            distribution = f"uc-manager-kvclient-fake-{backend}"
            result[key] = dict(
                target=key,
                chip=chip,
                architecture=architecture,
                runtime=runtime,
                distribution=distribution,
                python_abi=abi,
                platform=platform,
                filename=f"{distribution.replace('-', '_')}-{version}-{abi}-{abi}-{platform}.whl",
            )
    return result


def batch_run(row):
    return row.get("display_title") == title(row["event"], BATCH)


RECOVERY = (
    "Retry the original publish job or dispatch a manual rebuild with daily_date empty."
)
IN_FLIGHT = {"queued", "in_progress", "pending", "requested", "waiting"}


class CheckError(Exception):
    """Only fixed, non-sensitive messages may reach the caller."""


class DispatchUnconfirmed(CheckError):
    """A POST was attempted. Reconcile by GET; never replay it on transport error."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def credential():
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        if os.environ.get(name):
            return os.environ[name].strip()
    owner = REPO.split("/")[0]
    for cmd, data in (
        (["gh", "auth", "token", "--hostname", "github.com"], ""),
        (
            ["git", "-c", "credential.interactive=false", "credential", "fill"],
            f"protocol=https\nhost=github.com\nusername={owner}\n\n",
        ),
    ):
        try:
            reply = subprocess.run(
                cmd,
                input=data,
                capture_output=True,
                cwd=os.path.dirname(os.path.abspath(sys.executable)),
                env=dict(
                    os.environ,
                    GIT_TERMINAL_PROMPT="0",
                    GIT_ASKPASS="",
                    GCM_INTERACTIVE="never",
                    GH_PROMPT_DISABLED="1",
                ),
                timeout=20,
                text=True,
                encoding="utf-8",
            )
        except (OSError, subprocess.SubprocessError, UnicodeError):
            continue
        if reply.returncode or not reply.stdout.strip():
            continue
        if cmd[0] == "gh":
            return reply.stdout.strip()
        fields = dict(x.split("=", 1) for x in reply.stdout.splitlines() if "=" in x)
        if fields.get("username", "").lower() == owner and fields.get("password"):
            return fields["password"]
    raise CheckError("No non-interactive GitHub credential available")


def client(token, *, read_only=False):
    if (not token and not read_only) or (token and any(c.isspace() for c in token)):
        raise CheckError("Invalid GitHub credential")
    opener = urllib.request.build_opener(NoRedirect())

    def request(path, payload=None, optional=False):
        if (path != "" and not path.startswith("/")) or (
            payload is not None and (read_only or path != WORKFLOW + "/dispatches")
        ):
            raise CheckError("Unexpected GitHub endpoint")
        req = urllib.request.Request(
            API + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={
                "User-Agent": "kvclient-nightly-dispatch",
                "X-GitHub-Api-Version": "2026-03-10",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                **({"Authorization": "Bearer " + token} if token else {}),
            },
        )
        try:
            with opener.open(req, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if optional and exc.code == 404 and payload is None:
                return {}
            raise CheckError(
                f"GitHub HTTP {exc.code} for {path.split('?')[0]}"
            ) from None
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise CheckError(
                f"GitHub response unavailable ({type(exc).__name__})"
            ) from None

    return request


def pages(api, path, key=None, **params):
    count = 0
    for page in range(1, (25 if path == "/releases" else 10) + 1):
        query = urllib.parse.urlencode(dict(params, per_page=100, page=page))
        data = api(f"{path}?{query}")
        rows = data[key] if key else data
        if not isinstance(rows, list):
            raise CheckError("Invalid GitHub page")
        count += len(rows)
        yield from rows
        if len(rows) < 100:
            if key and data.get("total_count", count) > count:
                raise CheckError("Incomplete Actions inventory")
            return
    raise CheckError("GitHub inventory exceeded the safe preflight limit")


def run_info(run_id):
    if type(run_id) is not int or run_id < 1:
        raise CheckError("Missing or invalid Actions run ID")
    return {"run_id": run_id, "url": f"{WEB}/actions/runs/{run_id}"}


def title(event, chip):
    kind = "schedule" if event == "schedule" else "nightly"
    return f"KV Client {chip} FAKE / {kind} / {REF}"


def check_owner(row, day, chip):
    try:
        created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
    except (AttributeError, KeyError, ValueError):
        raise CheckError("Invalid Nightly run creation time") from None
    if (
        type(row.get("id")) is not int
        or row["id"] <= 0
        or type(row.get("run_attempt")) is not int
        or row["run_attempt"] <= 0
        or not created.tzinfo
        or created.astimezone(BEIJING).strftime("%Y%m%d") != day
        or row.get("path") != FILE
        or row.get("head_branch") != REF
        or row.get("event") not in ("schedule", "workflow_dispatch")
        or (
            row.get("display_title") != title(row["event"], chip) and not batch_run(row)
        )
        or not re.fullmatch("[0-9a-f]{40}", row.get("head_sha") or "")
        or (row.get("repository") or {}).get("full_name") != REPO
        or (row.get("head_repository") or {}).get("full_name") != REPO
    ):
        raise CheckError("Unexpected Nightly run source, target or business day")


def check_assets(assets, tag, filenames):
    """Check only the public index. The daily consumer verifies the downloaded bytes."""
    limits = (
        {"release-manifest.json": 65536}
        if tag.startswith(BATCH_TAG)
        else {"wheel-result.json": 65536, "SHA256SUMS": 65536}
    )
    limits.update({name: 128 * 1024**2 for name in filenames})
    if not isinstance(assets, list) or len(assets) != len(limits):
        raise CheckError(f"Expected {len(limits)} public assets")
    seen = set()
    for asset in assets:
        name = asset["name"]
        aid, size = asset["id"], asset["size"]
        if (
            name not in limits
            or asset["state"] != "uploaded"
            or type(aid) is not int
            or aid <= 0
            or aid in seen
            or type(size) is not int
            or not 0 < size <= limits[name]
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", asset["digest"])
        ):
            raise CheckError("Unexpected public asset identity, size or SHA-256")
        seen.add(aid)
        del limits[name]
        url = asset["browser_download_url"]
        parts = urllib.parse.urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.netloc != "github.com"
            or parts.query
            or parts.fragment
            or re.search(r"[\x00-\x20\x7f]", url)
            or urllib.parse.unquote(parts.path)
            != f"/{REPO}/releases/download/{tag}/{name}"
        ):
            raise CheckError("Unexpected public asset URL")


def _release_record(release, run, version, sequence, chip, filenames):
    """Match the public index to release fields. The Actions record is checked separately."""
    lines = release["body"].splitlines()

    def field(key, pattern):
        values = [line for line in lines if line.startswith(key + ":")]
        match = len(values) == 1 and re.fullmatch(key + ": " + pattern, values[0])
        if not match:
            raise CheckError(f"Missing or conflicting release field: {key}")
        return match[1]

    source = field(
        "Source",
        r"https://github\.com/ModelEngine-Group/unified-cache-management/commit/([0-9a-f]{40})",
    )
    manifest = field("Manifest SHA256", "([0-9a-f]{64})")
    digests = {a["name"]: a["digest"][7:] for a in release["assets"]}
    joint = batch_run(run)
    index = "release-manifest.json" if joint else "wheel-result.json"
    if digests[index] != manifest:
        raise CheckError("Published asset and release digest disagree")
    extra = {}
    if joint:
        extra["release_sha256"] = manifest
        name = filenames[chip.lower() + "-arm64-cp312"]
        return dict(
            **run_info(run["id"]),
            tag=release["tag_name"],
            release_id=release["id"],
            sequence=sequence,
            version=version,
            workflow_sha=run["head_sha"],
            source_sha=source,
            wheel_sha256=digests[name],
            **extra,
        )
    wheel = field("Wheel SHA256", "([0-9a-f]{64})")
    if digests[filenames[chip]] != wheel:
        raise CheckError("Published asset and release digest disagree")
    return dict(
        **run_info(run["id"]),
        tag=release["tag_name"],
        release_id=release["id"],
        artifact_id=int(field("Artifact", "([1-9][0-9]*)")),
        sequence=sequence,
        version=version,
        workflow_sha=run["head_sha"],
        source_sha=source,
        manifest_sha256=manifest,
        wheel_sha256=wheel,
    )


def _version(day, chip, sequence):
    return f"{BASE_VERSION}.dev{day}{sequence:03d}+develop" + (
        ".a5" if chip == "A5" else ""
    )


def check_release(api, release, day, chip, sequence, *, details=False):
    tag = release["tag_name"]
    if (
        type(release["id"]) is not int
        or release["id"] <= 0
        or release["draft"] is not False
        or release["prerelease"] is not True
    ):
        raise CheckError("Expected a public prerelease")
    joint = tag.startswith(BATCH_TAG)
    version = _version(day, "A2" if joint else chip, sequence)
    filenames = (
        {k: spec["filename"] for k, spec in targets(version).items()}
        if joint
        else {chip: f"uc_manager_kvclient_fake-{version}-cp312-cp312-linux_aarch64.whl"}
    )
    check_assets(release["assets"], tag, filenames.values())

    # The body locates the run. Verify its identity against both immutable SHAs.
    lines = release["body"].splitlines()
    owners = [line for line in lines if line.startswith("Run:")]
    if len(owners) != 1:
        raise CheckError("Expected one original run link")
    match = re.fullmatch(
        rf"Run: {re.escape(WEB)}/actions/runs/([1-9][0-9]*)", owners[0]
    )
    if not match:
        raise CheckError("Unexpected Nightly run link")
    rid = int(match[1])
    row = api(f"/actions/runs/{rid}")
    check_owner(row, day, chip)
    sha = row["head_sha"]
    ref = api("/git/ref/tags/" + tag)
    if (
        joint != batch_run(row)
        or row["id"] != rid
        or release["target_commitish"] != sha
        or [s for s in lines if s.startswith("Workflow:")] != [f"Workflow: {sha}"]
        or ref["ref"] != "refs/tags/" + tag
        or ref["object"]["type"] != "commit"
        or ref["object"]["sha"] != sha
    ):
        raise CheckError("Release, tag and original workflow do not match")
    receipt = _release_record(release, row, version, sequence, chip, filenames)
    if details:
        return receipt, row
    if row["status"] in IN_FLIGHT:
        return {"status": "in_progress", **run_info(rid)}
    if row["status"] != "completed" or row["conclusion"] != "success":
        raise CheckError(f"Public Nightly run {rid} failed validation")
    if joint and _phase(_jobs(api, row), row) != "published":
        raise CheckError("Joint Nightly owner did not publish and read back its assets")
    return {"status": "already_published", "tag": tag, **run_info(rid)}


def public_status(api, releases, day, chip, *, details=False, joint_request=False):
    """Use the same highest canonical sequence in preflight, plan and publication."""
    stream = "a5-develop" if chip == "A5" else "develop"
    legacy = f"kvclient-nightly/{stream}-{day}"
    old_tags = (f"kvclient-nightly/develop-{day}", f"kvclient-nightly/a5-develop-{day}")
    has_legacy = has_joint = False
    public = {}
    for release in releases:
        if release["draft"] is True:
            continue
        tag = release["tag_name"]
        has_legacy |= tag.startswith(old_tags)
        has_joint |= tag.startswith(BATCH_TAG + day)
        if has_legacy and has_joint:
            raise CheckError("Mixed single-chip and joint publications on one day")
        prefix = BATCH_TAG + day if tag.startswith(BATCH_TAG) else legacy
        if not tag.startswith(prefix):
            continue
        suffix = tag[len(prefix) :]
        if suffix and not re.fullmatch(r"-(?:[2-9]|[1-9][0-9]{1,2})", suffix):
            raise CheckError("Invalid Nightly sequence. Inspect the conflicting tag.")
        sequence = int(suffix[1:] or 1)
        if sequence in public:
            raise CheckError("Duplicate Nightly sequence. Inspect the conflicting tag.")
        public[sequence] = release
    if not public:
        if joint_request and has_legacy:
            raise CheckError(
                "Single-chip Nightly already published. Start joint delivery on a new day."
            )
        return None
    highest = max(public)
    try:
        return check_release(api, public[highest], day, chip, highest, details=details)
    except (CheckError, KeyError, AttributeError, TypeError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, CheckError) else "Invalid release metadata"
        raise CheckError(f"{chip} {day} #{highest}: {reason}. {RECOVERY}") from None


def workflow_duplicate(api, releases, day, chip, run):
    """A duplicate never substitutes for this workflow's own readback."""
    try:
        result = public_status(api, releases, day, chip)
    except CheckError as exc:
        raise SystemExit(str(exc)) from None
    if not result or result["run_id"] == run:
        raise SystemExit("Missing or ambiguous Nightly owner. " + RECOVERY)
    print("NIGHTLY_COVERAGE", result["status"], result["url"])
    return result["status"]


_ARTIFACT = re.compile(
    r"(?P<kind>reservation-|evidence-)?kvclient-nightly-(?P<day>[0-9]{8})-"
    r"(?P<seq>[1-9][0-9]{0,2})-(?P<source>[0-9a-f]{12}|[0-9a-f]{40})-"
    r"(?P<target>(?:a2|a3|a5|cu130|cu132)-(?:arm64|amd64)-cp31[24])-(?P<id>[1-9][0-9]*)-try-(?P<attempt>[1-9][0-9]*)"
    r"(?:-m(?P<manifest>[0-9a-f]{64}))?"
)


def _attempts(items, row, day, target=None):
    """Index every attempt, including attempts that retained only diagnostics."""
    rid = row["id"]
    histories = {key: {} for key in (targets("") if target is None else [target])}
    ids = set()
    for item in items:
        m = _ARTIFACT.fullmatch(item["name"])
        owner = item["workflow_run"]
        if (
            not m
            or m["target"] not in histories
            or m["day"] != day
            or int(m["id"]) != rid
            or owner["id"] != rid
            or owner["head_branch"] != REF
            or owner["head_sha"] != row["head_sha"]
            or item["expired"] is not False
            or type(item["id"]) is not int
            or item["id"] < 1
            or item["id"] in ids
        ):
            raise CheckError("Unexpected, duplicate or expired Nightly artifact")
        ids.add(item["id"])
        records = histories[m["target"]]
        attempt, seq, source = int(m["attempt"]), int(m["seq"]), m["source"]
        kind = m["kind"] or "product"
        record = records.setdefault(attempt, {"sequence": seq, "prefix": source[:12]})
        if (
            attempt > row["run_attempt"]
            or seq != record["sequence"]
            or source[:12] != record["prefix"]
            or kind in record
            or bool(m["manifest"]) != (kind == "product" and len(source) == 40)
        ):
            raise CheckError("Conflicting Nightly build identity")
        # Reservations keep the old prefix. Evidence and product must agree in full.
        if kind != "reservation-" or len(source) == 40:
            if record.setdefault("source", source) != source:
                raise CheckError("Conflicting build source SHAs")
        record[kind] = item["id"]
        if kind == "product":
            record["manifest"] = m["manifest"]
        elif kind == "reservation-":
            record["reserved_at"] = item.get("created_at")
    for records in histories.values():
        seqs = [records[i]["sequence"] for i in sorted(records)]
        if target is None:
            # Rerunning failed matrix jobs keeps the plan and its common sequence.
            if seqs != sorted(seqs):
                raise CheckError("Decreasing Nightly build numbers")
        elif seqs != sorted(set(seqs)):
            raise CheckError("Non-increasing Nightly build numbers")
    return histories


def matrix_products(histories, sequence, source):
    """Publisher and reader must select the same last attempt for every target."""
    evidence = {}
    for target, attempts in histories.items():
        attempt = max(attempts, default=0)
        record = attempts.get(attempt, {})
        if (
            not record.get("product")
            or not record.get("manifest")
            or record["sequence"] != sequence
            or record["source"] != source
        ):
            raise CheckError(
                f"Missing or mismatched Nightly product: {target} (attempt {attempt})"
            )
        evidence[target] = dict(
            artifact_id=record["product"],
            run_attempt=attempt,
            manifest_sha256=record["manifest"],
        )
    return evidence


def _jobs(api, row):
    path = f"/actions/runs/{row['id']}/attempts/{row['run_attempt']}/jobs"
    jobs = {}
    for job in pages(api, path, "jobs"):
        if (
            job["name"] in jobs
            or job.get("run_id", row["id"]) != row["id"]
            or job.get("run_attempt", row["run_attempt"]) != row["run_attempt"]
            or job.get("head_sha", row["head_sha"]) != row["head_sha"]
            or job.get("head_branch", row["head_branch"]) != row["head_branch"]
        ):
            raise CheckError("Duplicate or mismatched Nightly job")
        jobs[job["name"]] = job
    return jobs


def _phase(jobs, row):
    """Validate the actual publish and readback steps, including on a first run."""
    builds = [
        j["conclusion"]
        for k, j in jobs.items()
        if re.fullmatch(r"build(?: \([a-zA-Z0-9_-]*\))?", k)
    ]
    publish = jobs.get("publish", {})
    readback = [
        s["conclusion"]
        for s in publish.get("steps", [])
        if s["name"].startswith(
            ("Read all three published assets", "Read all published assets")
        )
    ]
    if row["conclusion"] == "success":
        if (
            jobs.get("plan", {}).get("conclusion") == "success"
            and builds
            and all(b == "skipped" for b in builds)
            and publish.get("conclusion") == "skipped"
        ):
            return "duplicate"
        if publish.get("conclusion") == "success" and readback == ["success"]:
            return "published"
        raise CheckError("Successful run lacks verified publication")
    for name in ("inventory", "plan", "build", "publish", "retry-guard"):
        if name == "build" and any(b not in ("success", "skipped") for b in builds):
            return "build"
        job = jobs.get(name)
        if job and job["conclusion"] not in ("success", "skipped"):
            if name == "publish" and any(
                v not in ("skipped", "success") for v in readback
            ):
                return "readback"
            return name
    return "workflow"


def _batch_order(jobs, histories, attempt, number):
    """A job label can identify a retry, never reserve a number or supply a product."""
    labels = set()
    for name, job in jobs.items():
        if not name.startswith("build (") or job["conclusion"] == "skipped":
            continue
        match = re.fullmatch(r"build \(([a-z0-9-]+?)(?:-n([1-9][0-9]{0,2}))?\)", name)
        if not match or match[1] not in histories:
            raise CheckError("Unknown Nightly matrix job")
        if attempt > 1 and number is None and match[2]:
            # Without a fresh artifact, require the job's own run identity.
            if not {"run_id", "run_attempt", "head_sha"} <= job.keys():
                raise CheckError("Missing Nightly retry identity")
        labels.add(int(match[2]) if match[2] else None)
    if len(labels) > 1:
        raise CheckError("Conflicting Nightly job labels")
    label = next(iter(labels), None)
    if number is not None:
        if label is not None and label != number:
            raise CheckError("Job label conflicts with the reserved Nightly number")
        return number
    if attempt == 1:
        return None
    if label is None:
        raise CheckError("Cannot bind failed Nightly job to its previous plan")
    # Failed before uploading any reservations. Compare only with this run's
    # most recent evidenced plan, including partial retries of other targets.
    prior = max((i for h in histories.values() for i in h if i < attempt), default=0)
    if not prior:
        return None
    previous = [h[prior] for h in histories.values() if prior in h]
    reserved = previous[0]["sequence"]
    if (
        label < reserved
        or any(r["sequence"] != reserved for r in previous)
        or len({r["prefix"] for r in previous}) != 1
        or len({r["source"] for r in previous if "source" in r}) > 1
    ):
        raise CheckError("Cannot bind failed Nightly job to its previous plan")
    # A higher label belongs to a fresh plan. Until it reserves the number,
    # another run may legitimately publish it. Order this failure by time.
    return reserved if label == reserved else None


def _run_record(api, row, day, chip):
    rid, attempt = row["id"], row["run_attempt"]
    if row["status"] in IN_FLIGHT:
        status = "in_progress"
    elif row["status"] == "completed" and row["conclusion"] in (
        "success",
        "failure",
        "cancelled",
        "timed_out",
        "startup_failure",
        "action_required",
    ):
        status = {"success": "success", "cancelled": "cancelled"}.get(
            row["conclusion"], "failed"
        )
    else:
        raise CheckError("Unknown Nightly run status")
    items = list(pages(api, f"/actions/runs/{rid}/artifacts", "artifacts"))
    selected = chip.lower() + "-arm64-cp312"
    joint = batch_run(row)
    histories = _attempts(items, row, day, None if joint else selected)
    attempts = histories[selected]
    evidence = {}
    record = attempts.get(attempt)
    phase = "build" if record else "pending"
    if status == "success":
        if joint or not record:
            # A publish-only retry may reuse a product, a successful skip cannot.
            phase = _phase(_jobs(api, row), row)
            if phase == "duplicate" and not items:
                return None
            if phase != "published" or not attempts:
                raise CheckError("Cannot bind retry to its build")
            record = attempts[max(attempts)]
        if joint:
            evidence = matrix_products(
                histories, record["sequence"], record.get("source")
            )
        if "product" not in record:
            raise CheckError("Missing product for successful Nightly")
        phase = "published"
    elif status != "in_progress":
        jobs = _jobs(api, row)
        phase = _phase(jobs, row)
        if not record and attempts and phase in ("publish", "readback"):
            record = attempts[max(attempts)]
    elif record and "product" in record:
        phase = "publish"
    n = record["sequence"] if record else None
    rank = n
    if joint and status in ("failed", "cancelled"):
        # A partial retry may only have rebuilt a different platform. Never
        # use that platform's artifact as this site's, only its shared number.
        numbers = {h[attempt]["sequence"] for h in histories.values() if attempt in h}
        if len(numbers) > 1:
            raise CheckError("Conflicting joint Nightly build numbers")
        if numbers:
            n = numbers.pop()
        rank = _batch_order(jobs, histories, attempt, n) if phase == "build" else n
    source = record.get("source", record["prefix"]) if record else ""
    # Never order an old build by the later time of its publish-only retry.
    stamp = record.get("reserved_at") if record else None
    if joint and rank is not None:
        # Use the batch's first attempt, not a site's later rebuild or readback.
        assigned = [
            (i, r.get("reserved_at"))
            for h in histories.values()
            for i, r in h.items()
            if r["sequence"] == rank
        ]
        first = min(i for i, _ in assigned)
        stamp = row["created_at"]
        if first > 1:
            stamp = min((t for i, t in assigned if i == first and t), default=stamp)
    elif not stamp and (not record or attempt in attempts):
        stamp = row.get("run_started_at")
        if joint and attempt > 1 and status != "in_progress" and not stamp:
            raise CheckError("Missing start time for unnumbered Nightly retry")
    when = datetime.fromisoformat((stamp or row["created_at"]).replace("Z", "+00:00"))
    if not when.tzinfo:
        raise CheckError("Build time requires a timezone")
    return (when, rank), dict(
        **run_info(rid),
        chip=chip,
        business_date=day,
        status=status,
        phase=phase,
        conclusion=row["conclusion"],
        workflow_sha=row["head_sha"],
        sequence=n,
        version=_version(day, "A2" if batch_run(row) else chip, n) if n else None,
        **({"products": evidence} if evidence else {}),
        source_sha=source if len(source) == 40 else None,
        source_prefix=source[:12] or None,
        attempt=attempt,
        run_attempt=max(attempts) if record else None,
        artifact_id=record.get("product") if record else None,
        manifest_sha256=record.get("manifest") if record else None,
    )


def _bind_public(build, receipt):
    if "release_sha256" in receipt:
        if not build.get("products") or not build.get("manifest_sha256"):
            raise CheckError("Incomplete matrix build evidence")
        receipt = dict(
            receipt,
            artifact_id=build["artifact_id"],
            manifest_sha256=build["manifest_sha256"],
        )
    if (
        not build["source_prefix"]
        or not receipt["source_sha"].startswith(build["source_prefix"])
        or (build["source_sha"] and build["source_sha"] != receipt["source_sha"])
        or (
            build["manifest_sha256"]
            and build["manifest_sha256"] != receipt["manifest_sha256"]
        )
        or any(
            build[k] != receipt[k]
            for k in ("run_id", "artifact_id", "sequence", "version", "workflow_sha")
        )
    ):
        raise CheckError("Public release does not match the Actions build")
    level = "manifest" if build["manifest_sha256"] else "legacy"
    return dict(
        build, **receipt, published_attempt=build["attempt"], evidence_level=level
    )


def _snapshot(api, chip, day, *, joint_request=False):
    start = datetime.strptime(day, "%Y%m%d").replace(tzinfo=BEIJING)
    since = start.astimezone(timezone.utc)
    until = since + timedelta(days=1, seconds=-1)
    public = public_status(
        api,
        pages(api, "/releases"),
        day,
        chip,
        details=True,
        joint_request=joint_request,
    )
    receipt, owner = public or (None, None)
    published = None
    active, unnumbered = [], []
    numbered = {}
    joint_seen = False
    seen = set()
    for row in pages(
        api,
        WORKFLOW + "/runs",
        "workflow_runs",
        branch=REF,
        created=f"{since:%Y-%m-%dT%H:%M:%SZ}..{until:%Y-%m-%dT%H:%M:%SZ}",
    ):
        if row["event"] not in ("schedule", "workflow_dispatch"):
            continue
        if not batch_run(row) and row["display_title"] != title(row["event"], chip):
            if row["display_title"] == title(
                row["event"], "A2" if chip == "A5" else "A5"
            ):
                if joint_request and row["status"] in IN_FLIGHT and not owner:
                    raise CheckError(
                        "A single-chip Nightly is still running. Check again before joint delivery."
                    )
                continue
            if row["display_title"] in {
                f"KV Client {c} FAKE / {mode} / {REF}"
                for c in ("A2", "A5", "all")
                for mode in ("cron-disabled", "preview", "pr-head")
            }:
                continue
            raise CheckError("Unrecognized Nightly target")
        check_owner(row, day, chip)
        if row["id"] in seen:
            raise CheckError("Actions inventory changed while reading")
        seen.add(row["id"])
        is_owner = owner and owner["id"] == row["id"]
        if is_owner and any(
            owner[k] != row[k]
            for k in ("head_sha", "run_attempt", "status", "conclusion")
        ):
            raise CheckError("Original Nightly changed during query")
        record = _run_record(api, row, day, chip)
        if record is None:
            if not receipt or is_owner:
                raise CheckError("No original publication for skipped run")
            continue
        (stamp, rank), build = record
        joint_seen |= batch_run(row)
        if is_owner:
            if build["status"] == "success":
                published = _bind_public(build, receipt)
                build = published.copy()
            else:
                build["public_tag"] = receipt["tag"]
        candidate = ((stamp, row["id"]), build)
        if build["status"] == "in_progress":
            active.append(candidate)
        if rank is None:
            unnumbered.append(candidate)
        elif rank in numbered:
            raise CheckError("Two Nightly runs claimed the same build number")
        else:
            numbered[rank] = candidate
    if owner and owner["id"] not in seen:
        raise CheckError("Original run missing from Actions history")
    if not numbered and not unnumbered:
        return "ready", None, None

    # Sequence outranks API order and retry timestamps. Pre-allocation failures
    # have no sequence. A newer one must not be hidden by an earlier success.
    if active:
        return "in_progress", max(active)[1], published
    if not numbered:
        build = max(unnumbered)[1]
    else:
        (stamp, _), build = numbered[max(numbered)]
        if unnumbered:
            # An old retry must not hide a fresh plan failure after this batch.
            # Preserve the original time/ID ordering for single-chip histories.
            when, failure = max(unnumbered)
            if joint_seen:
                blocks = when[0] >= stamp
            else:
                blocks = when > max(numbered.values())[0]
            if blocks:
                build = failure
    if build["status"] == "success":
        if not published or build["run_id"] != published["run_id"]:
            raise CheckError("Latest product has no matching verified publication")
        return "already_published", build, published
    return build["status"], build, published


def nightly_status(api, *, chip, day, joint_request=False):
    """GET-only snapshot. A failed build is a known result, an incomplete scan is not."""
    result = dict(
        chip=chip,
        business_date=day,
        complete=False,
        status="unknown",
        latest_build=None,
        latest_published=None,
        reason=None,
    )
    if (
        chip not in ("A2", "A5")
        or not isinstance(day, str)
        or not re.fullmatch("[0-9]{8}", day)
    ):
        return dict(result, reason="Expected A2/A5 and Beijing YYYYMMDD")
    try:
        state, build, public = _snapshot(api, chip, day, joint_request=joint_request)
    except CheckError as exc:
        return dict(result, reason=str(exc))
    except (TimeoutError, http.client.HTTPException) as exc:
        return dict(
            result, reason=f"GitHub response unavailable ({type(exc).__name__})"
        )
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return dict(result, reason="Malformed Nightly inventory or date")
    result.update(
        complete=True, status=state, latest_build=build, latest_published=public
    )
    if state in ("failed", "cancelled"):
        result["reason"] = f"{build['phase']}: {build['conclusion']}"
    return result


def now():
    return datetime.now(BEIJING)


def dispatch(api, *, run=False, chip="A5", day=None):
    if chip not in ("A2", "A5"):
        raise CheckError("Select A2 or A5")
    repo = api("")
    if repo["full_name"] != REPO or not repo["fork"] or repo["default_branch"] != REF:
        raise CheckError("Unexpected repository or default branch")
    wf = api(WORKFLOW)
    if wf["path"] != FILE or wf["state"] != "active":
        raise CheckError("KV Client workflow is not active")
    sha = api(f"/branches/{REF}")["commit"]["sha"]
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise CheckError("Invalid develop SHA")
    source = base64.b64decode(api(f"/contents/{FILE}?ref={sha}")["content"])
    active = [s.strip() for s in source.splitlines() if not s.lstrip().startswith(b"#")]
    markers = [s for s in active if s.startswith(b"KVCLIENT_DISPATCH_API:")]
    joint = markers == [b"KVCLIENT_DISPATCH_API: '3'"]
    dual = markers == [b"KVCLIENT_DISPATCH_API: '2'"]
    legacy = (not markers and any(b"kv_ns_size_tool" in s for s in active)) or (
        markers == [b"KVCLIENT_DISPATCH_API: '1'"]
    )
    if not (
        b"daily_date:" in active
        and any(b"vars.KVCLIENT_NIGHTLY_TRIGGER" in s for s in active)
        and (joint or dual or (chip == "A5" and legacy))
    ):
        raise CheckError(
            f"Deploy the workflow supporting {chip} daily dispatch to develop first"
        )
    if api("/actions/variables/KVCLIENT_NIGHTLY_PUBLISH")["value"] != "true":
        raise CheckError("KVCLIENT_NIGHTLY_PUBLISH must be true")
    mode = api("/actions/variables/KVCLIENT_NIGHTLY_TRIGGER", optional=True).get(
        "value", ""
    )
    if mode not in ("", "external"):
        raise CheckError("KVCLIENT_NIGHTLY_TRIGGER must be unset or external")
    fallback_chip = (
        BATCH
        if joint
        else (
            api("/actions/variables/KVCLIENT_NIGHTLY_CHIP", optional=True).get("value")
            or "A2"
        )
    )
    if not joint and fallback_chip not in ("A2", "A5"):
        raise CheckError("KVCLIENT_NIGHTLY_CHIP must be A2 or A5")
    start = now()
    if day is not None and day != start.strftime("%Y%m%d"):
        raise CheckError("Dispatched Nightly requires today's Beijing date")
    day = start.strftime("%Y%m%d")
    info = dict(
        repository=REPO,
        ref=REF,
        workflow=FILE,
        checked_sha=sha,
        target="nightly",
        chip=chip,
        business_date=day,
        github_cron_fallback=not mode,
        build_targets=list(targets("")) if joint else [chip],
        github_cron_chip=fallback_chip if not mode else None,
        github_cron_other_chip=(
            ("A5" if fallback_chip == "A2" else "A2") if dual and not mode else None
        ),
    )
    snapshot = nightly_status(api, chip=chip, day=day, joint_request=joint)
    if not snapshot["complete"]:
        raise CheckError(snapshot["reason"] + " " + RECOVERY)
    if snapshot["status"] != "ready":
        latest = snapshot["latest_build"]
        result = dict(info, **run_info(latest["run_id"]), status=snapshot["status"])
        if snapshot["status"] == "already_published":
            result["tag"] = snapshot["latest_published"]["tag"]
        elif snapshot["reason"]:
            if latest.get("public_tag"):
                raise CheckError(
                    f"Public Nightly run {latest['run_id']} failed validation. "
                    + RECOVERY
                )
            result["reason"] = snapshot["reason"]
        return result
    if not run:
        return {**info, "status": "ready"}
    if api(f"/branches/{REF}")["commit"]["sha"] != sha or now().date() != start.date():
        raise CheckError("Date or develop changed during preflight; check again")
    payload = {
        "ref": REF,
        "inputs": {"target": "nightly", "chip": chip, "daily_date": day},
    }
    # The 2026-03-10 API returns the actual run ID. Never retry a POST or guess the latest run.
    try:
        reply = api(WORKFLOW + "/dispatches", payload)
        accepted = run_info(reply["workflow_run_id"])
        if reply["html_url"] != accepted["url"]:
            raise CheckError("Unexpected run URL")
    except (
        CheckError,
        KeyError,
        TypeError,
        OSError,
        http.client.HTTPException,
        ValueError,
    ) as exc:
        reason = str(exc) if isinstance(exc, CheckError) else "unverified response"
        raise DispatchUnconfirmed(
            f"Dispatch not confirmed ({reason}). Inspect {WEB}/actions before retrying"
        ) from None
    return {**info, **accepted, "status": "dispatched"}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--chip", choices=("A2", "A5"), default="A5")
    parser.add_argument("--date", help="Beijing YYYYMMDD (history is read-only)")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--status",
        action="store_true",
        help="GET build and publication state; never trigger a run",
    )
    modes.add_argument(
        "--check", action="store_true", help="Read-only preflight (default)"
    )
    modes.add_argument(
        "--run", action="store_true", help="Request one Nightly for this chip if needed"
    )
    args = parser.parse_args()
    try:
        if args.status:
            token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
            result = nightly_status(
                client(token, read_only=True),
                chip=args.chip,
                day=args.date if args.date is not None else now().strftime("%Y%m%d"),
            )
        else:
            result = dispatch(
                client(credential()), run=args.run, chip=args.chip, day=args.date
            )
    except DispatchUnconfirmed as exc:
        print(
            json.dumps({"status": "unconfirmed", "reason": str(exc)}), file=sys.stderr
        )
        return 2
    except CheckError as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}), file=sys.stderr)
        return 2
    except Exception as exc:
        print(
            json.dumps({"status": "unconfirmed", "error": type(exc).__name__}),
            file=sys.stderr,
        )
        return 2
    print(json.dumps(result, sort_keys=True))
    return 2 if result["status"] in ("unknown", "failed", "cancelled") else 0


if __name__ == "__main__":
    sys.exit(main())
