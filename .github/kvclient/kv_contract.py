"""Validate the public contract independently of build outputs.

The target snapshot is the reviewed read-only consumer configuration. A policy
change requires reviewing its digest and running the frozen consumer tests.
No live checkout or network access to the consumer repository is necessary.
"""

import hashlib
import json
import os
import re
import stat
import urllib.parse
import zipfile
from datetime import datetime
from email.parser import BytesParser
from pathlib import Path

NAME = "uc-manager-kvclient-fake"
FORK = "xiaotangyuan528/unified-cache-management"
UPSTREAM = "ModelEngine-Group/unified-cache-management"
FLOW = ".github/workflows/kvclient-wheel.yml"
SHA = r"[0-9a-f]{40}"


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def checked_json(data):
    def unique(items):
        result = {}
        for k, v in items:
            require(k not in result, "Duplicate JSON field")
            result[k] = v
        return result

    return json.loads(data, object_pairs_hook=unique)


def canonical(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def check_fields(value, expected):
    for k, target in expected.items():
        require(
            k in value and canonical(value[k]) == canonical(target),
            "Delivery contract mismatch: " + k,
        )


def profile():
    path = Path(__file__).with_name("nightly-v2.json")
    data = path.read_bytes()
    # Stable on Windows as well as the Linux runner. No OS-specific path lookup.
    checksum = hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()
    require(
        checksum == os.environ["KVCLIENT_CONTRACT_SHA256"], "Unapproved target contract"
    )
    cfg = checked_json(data)
    check_fields(
        cfg,
        dict(
            workflow_file=FLOW,
            workflow_branch="develop",
            tag_prefix="kvclient-nightly",
            distribution=NAME,
            base_version=os.environ["KVCLIENT_BASE_VERSION"],
        ),
    )
    require(set(cfg["targets"]) == {"a2", "a5"}, "Unknown or missing target")
    image = os.environ["CANN_IMAGE"]
    require(
        re.fullmatch(r"quay\.io/ascend/manylinux@sha256:[a-f0-9]{64}", image),
        "Unexpected CANN builder",
    )
    for chip, record in cfg["targets"].items():
        digest = image.split("@")[1]
        expected = dict(
            chip=chip.upper(),
            builder_digest=digest,
            runtime_digest=digest,
            cann="9.1.0",
        )
        if chip == "a5":
            expected.update(
                variant="a5", ucm_register_pin=True, kv_client_register_pin=False
            )
        require(
            canonical(expected) == canonical(record), "Unapproved runtime or PIN policy"
        )
    return cfg


def target_fields(chip):
    return {
        key: value
        for key, value in profile()["targets"][chip.lower()].items()
        if key != "variant"
    }


def wheel_filename(version):
    return f"{NAME.replace('-', '_')}-{version}-cp312-cp312-linux_aarch64.whl"


def public_id(chip, day, n):
    require(type(n) is int and 1 <= n <= 999, "Bad sequence")
    require(type(day) is str and re.fullmatch("[0-9]{8}", day), "Bad business day")
    datetime.strptime(day, "%Y%m%d")
    cfg = profile()
    variant = cfg["targets"][chip.lower()].get("variant", "")
    stream = (variant + "-" if variant else "") + cfg["workflow_branch"]
    tag = f"{cfg['tag_prefix']}/{stream}-{day}" + (f"-{n}" if n > 1 else "")
    version = f"{cfg['base_version']}.dev{day}{n:03d}+{cfg['workflow_branch']}" + (
        "." + variant if variant else ""
    )
    return tag, version


def check_spec(spec, phase, *, original=None, attempt=None, issued=None):
    """Check the plan, assigned product, or publication against immutable inputs."""
    env = os.environ
    cfg = profile()
    chip = spec["chip"]
    require(chip in ("A2", "A5"), "Bad chip")
    target = cfg["targets"][chip.lower()]
    run = int(env["GITHUB_RUN_ID"])
    require(
        run > 0 and re.fullmatch(SHA, env["WORKFLOW_SHA"]), "Invalid workflow identity"
    )
    require(
        isinstance(spec.get("source_sha"), str)
        and re.fullmatch(SHA, spec["source_sha"]),
        "Invalid source SHA",
    )
    require(
        type(spec.get("run_attempt")) is int
        and 0 < spec["run_attempt"] <= int(env["GITHUB_RUN_ATTEMPT"]),
        "Bad build attempt",
    )
    check_fields(
        spec,
        dict(
            schema_version=2,
            workflow_repository=env["GITHUB_REPOSITORY"],
            workflow_file=FLOW,
            workflow_sha=env["WORKFLOW_SHA"],
            run_id=run,
            distribution=NAME,
            platform="linux_aarch64",
            runtime="ascend",
            python_abi="cp312",
            providers={"compiled": ["FAKE"], "validated": []},
            backend="FAKE",
            **{k: v for k, v in target.items() if k != "variant"},
        ),
    )
    if chip == "A2":
        require(
            "kv_client_register_pin" not in spec and "ucm_register_pin" not in spec,
            "Unexpected A2 PIN override",
        )
    kind = spec["build_type"]
    require(kind in ("pr", "preview", "nightly"), "Unexpected product kind")
    if phase in ("publish", "restore"):
        require(kind == "nightly", "Nightly only")
    if phase in ("build", "seal"):
        require(
            spec["run_attempt"] == int(env["GITHUB_RUN_ATTEMPT"]),
            "Stale build identity",
        )
    if kind != "nightly":
        require(
            spec.get("tag") is None
            and spec.get("sequence") is None
            and spec.get("business_date") is None,
            "Non-release identity",
        )
        return
    check_fields(
        spec,
        dict(
            source_repository=UPSTREAM,
            source_branch=cfg["workflow_branch"],
            workflow_repository=FORK,
        ),
    )
    require(
        env["GITHUB_REF"] == "refs/heads/" + cfg["workflow_branch"],
        "Unexpected Nightly ref",
    )
    require(
        env["GITHUB_EVENT_NAME"] in ("schedule", "workflow_dispatch"),
        "Disallowed Nightly event",
    )
    day = spec["business_date"]
    if phase == "plan":
        public_id(chip, day, 1)
        check_fields(spec, dict(tag=None, sequence=None, version=None))
        return
    tag, version = public_id(chip, day, spec["sequence"])
    check_fields(spec, dict(tag=tag, version=version))
    if original is not None:
        # Only the immutable plan, build attempt, and reserved number can produce these fields.
        check_fields(original, dict(tag=None, sequence=None, version=None))
        expected = dict(
            original,
            tag=tag,
            version=version,
            sequence=spec["sequence"],
            run_attempt=attempt,
        )
        require(
            canonical(expected) == canonical(spec), "Output diverged from pinned plan"
        )
        require(
            spec["sequence"] == issued and type(issued) is int, "Build slot changed"
        )
    if phase in ("restore", "publish"):
        require(
            spec["workflow_sha"] == env["GITHUB_SHA"], "Unexpected publishing commit"
        )
        check_fields(spec, dict(chip=env["REQUESTED_CHIP"]))
        if phase == "restore":
            require(
                spec["run_attempt"] < int(env["GITHUB_RUN_ATTEMPT"]),
                "Not a prior build",
            )
        else:
            require(original is not None, "Missing trusted build plan")


def check_product(data, spec, wheel_hash, ucm):
    require(re.fullmatch("[0-9a-f]{64}", wheel_hash), "Invalid wheel digest")
    require(
        isinstance(ucm, str)
        and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+[a-zA-Z0-9.+_-]*", ucm),
        "Unrecognized UCM version",
    )
    filename = wheel_filename(spec["version"])
    expected = dict(spec, ucm_version=ucm, filename=filename, sha256=wheel_hash)
    require(
        canonical(data) == canonical(expected), "Manifest does not match built artifact"
    )
    return filename


def public_tags(rows, chip, day):
    """Match the reader on a fresh release list, including publish-only retries."""
    prefix = public_id(chip, day, 1)[0]
    seen = set()
    for row in rows:
        name = row["tag_name"]
        if row["draft"] or not name.startswith(prefix):
            continue
        suffix = name[len(prefix) :]
        require(
            (not suffix or re.fullmatch(r"-(?:[2-9]|[1-9][0-9]{1,2})", suffix))
            and name not in seen,
            "Noncanonical or duplicate public tag in the same delivery window",
        )
        seen.add(name)
    return seen


def artifact_slot(name, day, chip):
    """Return the occupied sequence and producer ID for a delivery or reservation."""
    match = re.fullmatch(
        r"(?:evidence-|reservation-)?kvclient-nightly-"
        + day
        + r"-(\d+)-[0-9a-f]{12}-"
        + chip.lower()
        + r"-arm64-cp312-(\d+)-try-\d+",
        name,
    )
    return (int(match[1]), int(match[2])) if match else None


def previous_release(rows, day, chip, run):
    """Locate an earlier publication by this run, not the first tag for the day.
    A marker only selects a candidate. The immutable Artifact and the release
    are independently checked before reporting a successful recovery.
    """
    tags = public_tags(rows, chip, day)
    matches = []
    for row in rows:
        name = row["tag_name"]
        if row["draft"] or not name.startswith("kvclient-nightly/"):
            continue
        owners = re.findall(
            rf"(?m)^Run: https://github\.com/{re.escape(FORK)}/actions/runs/([1-9][0-9]*)\r?$",
            row.get("body") or "",
        )
        if str(run) in owners:
            require(name in tags, "Retry cannot change the published chip or date")
            matches.append(row)
        if name in tags:
            require(len(owners) == 1, "Missing or ambiguous public run marker")
    require(len(matches) <= 1, "Multiple published versions for one run")
    return matches[0] if matches else None


def asset_limit(name):
    return 128 * 1024**2 if name.endswith(".whl") else 65536


def delivery_limits(filename, sizes):
    """Fail in the build before publishing an artifact the daily reader cannot fetch."""
    require(
        sizes.keys() == {filename, "wheel-result.json", "SHA256SUMS"},
        "Unexpected Nightly assets",
    )
    for path, size in sizes.items():
        require(
            type(size) is int and 0 < size <= asset_limit(path),
            "Daily asset size: " + path,
        )


def asset_url(url, tag, filename):
    """Validate the URL the daily consumer will use, including '+' and the tag slash."""
    require(
        isinstance(url, str) and not any(c.isspace() for c in url),
        "Unexpected GitHub asset URL",
    )
    parts = urllib.parse.urlsplit(url)
    require(
        parts.scheme == "https"
        and parts.netloc == "github.com"
        and not parts.query
        and not parts.fragment
        and urllib.parse.unquote(parts.path)
        == f"/{FORK}/releases/download/{tag}/{filename}",
        "Unexpected GitHub asset URL",
    )


def check_layout(wheel, spec):
    """Consumer-specific bounds. The install job also checks every RECORD row and loads the libraries."""
    root = NAME.replace("-", "_") + "-" + spec["version"] + ".dist-info/"
    with zipfile.ZipFile(wheel) as z:
        names = z.namelist()
        require(len(names) == len(set(names)), "Duplicate entry in Wheel")
        require(
            all(
                ":" not in name
                and not set(name.split("/")) & {"", ".", ".."}
                and "\\" not in name
                for name in names
            ),
            "Invalid package path",
        )
        require(
            sum(e.file_size for e in z.infolist()) <= 512 * 1024**2,
            "Extracted size exceeds daily limit",
        )
        require(
            {n.split("/")[0] + "/" for n in names if ".dist-info/" in n} == {root},
            "Mixed distribution metadata",
        )
        require(
            {"ucm/__init__.py", "ucm/shared/metrics/libmetrics.so"} <= set(names),
            "Required UCM runtime missing",
        )
        for key in ("RECORD", "METADATA", "WHEEL"):
            require(
                root + key in names and z.getinfo(root + key).file_size <= 4 * 1024**2,
                "Daily metadata size: " + key,
            )
        # A second header can have different casing. Match the reader's parsed fields,
        # not the first line or a case-sensitive substring.
        for key, headers in (
            ("METADATA", {"Name": NAME, "Version": spec["version"]}),
            ("WHEEL", {"Tag": "cp312-cp312-linux_aarch64", "Root-Is-Purelib": "false"}),
        ):
            message = BytesParser().parsebytes(z.read(root + key), headersonly=True)
            for field, value in headers.items():
                require(
                    message.get_all(field) == [value],
                    "Daily metadata mismatch: " + field,
                )
        for entry in z.infolist():
            require(not stat.S_ISLNK(entry.external_attr >> 16), "Wheel symlink")
            if entry.filename.startswith("ucm/"):
                continue
            with z.open(entry) as stream:
                require(
                    not entry.filename.endswith(".so") and stream.read(4) != b"\x7fELF",
                    "Native file outside ucm/",
                )
