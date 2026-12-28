#!/usr/bin/env python3
"""Check or request one chip's Beijing-day Nightly (Python 3.9+).

    python3 .github/kvclient/dispatch_nightly.py --check --chip A2
    python3 .github/kvclient/dispatch_nightly.py --run --chip A2
    python3 .github/kvclient/dispatch_nightly.py --run  # A5, as before

This standalone file installs no scheduler. Invoke separately for each chip.
Use an injected GH_TOKEN / GITHUB_TOKEN, GitHub CLI, or an existing Git
credential for the fork owner. Limit the token to this fork, Actions write,
Contents read and Variables read. A check makes GET requests only. It cannot
prove POST access. Exit 0 means ready, already covered, or accepted by GitHub,
not successful publication. On an uncertain POST, inspect Actions before retrying.

GitHub schedules the primary KVCLIENT_NIGHTLY_CHIP at 02:00 Asia/Shanghai and
the other chip at 01:47. Schedules may be delayed. Set KVCLIENT_NIGHTLY_TRIGGER
to external only after both external jobs are verified. It disables both crons.
Unset it to restore them. Each chip has one pending slot. A newer request can
replace a queued one. Check the receipt before retrying. Leave daily_date empty
in the GitHub UI only for an intentional, separately numbered rebuild.
"""

import argparse
import base64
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
IN_FLIGHT = {"queued", "in_progress", "pending", "requested", "waiting"}


class CheckError(Exception):
    """Only fixed, non-sensitive messages may reach the caller."""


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


def client(token):
    if not token or any(c.isspace() for c in token):
        raise CheckError("Invalid GitHub credential")
    opener = urllib.request.build_opener(NoRedirect())

    def request(path, payload=None, optional=False):
        if (path != "" and not path.startswith("/")) or (
            payload is not None and path != WORKFLOW + "/dispatches"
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
                "Authorization": "Bearer " + token,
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
        except (OSError, ValueError) as exc:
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
        not created.tzinfo
        or created.astimezone(BEIJING).strftime("%Y%m%d") != day
        or row.get("path") != FILE
        or row.get("head_branch") != REF
        or row.get("event") not in ("schedule", "workflow_dispatch")
        or row.get("display_title") != title(row["event"], chip)
        or not re.fullmatch("[0-9a-f]{40}", row.get("head_sha") or "")
        or (row.get("repository") or {}).get("full_name") != REPO
        or (row.get("head_repository") or {}).get("full_name") != REPO
    ):
        raise CheckError("Unexpected Nightly run source, target or business day")


def covered(api, start, day, chip="A5"):
    # The reader accepts only the greatest canonical number, regardless of API order.
    stream = "a5-develop" if chip == "A5" else "develop"
    prefix = f"kvclient-nightly/{stream}-{day}"
    public = {}
    for release in pages(api, "/releases"):
        if release["draft"] or not release["tag_name"].startswith(prefix):
            continue
        suffix = release["tag_name"][len(prefix) :]
        if suffix and not re.fullmatch(r"-(?:[2-9]|[1-9][0-9]{1,2})", suffix):
            raise CheckError("Invalid Nightly sequence")
        sequence = int(suffix[1:] or 1)
        if sequence in public:
            raise CheckError("Duplicate Nightly sequence")
        public[sequence] = release
    if public:
        sequence = max(public)
        release = public[sequence]
        owners = re.findall(
            rf"(?m)^Run: {re.escape(WEB)}/actions/runs/([1-9][0-9]*)\r?$",
            release.get("body") or "",
        )
        assets = release["assets"]
        names = {a["name"] for a in assets}
        variant = ".a5" if chip == "A5" else ""
        wheel = (
            rf"uc_manager_kvclient_fake-[0-9]+\.[0-9]+\.[0-9]+\.dev{day}{sequence:03d}"
            rf"\+develop{re.escape(variant)}-cp312-cp312-linux_aarch64\.whl"
        )
        if (
            not release["prerelease"]
            or len(owners) != 1
            or len(assets) != 3
            or not {"wheel-result.json", "SHA256SUMS"} < names
            or not any(re.fullmatch(wheel, n) for n in names)
            or any(a["state"] != "uploaded" or a["size"] <= 0 for a in assets)
        ):
            raise CheckError(
                f"Existing {chip} release is incomplete or unrecognized; inspect it first"
            )
        rid = int(owners[0])
        row = api(f"/actions/runs/{rid}")
        check_owner(row, day, chip)
        if row.get("id") != rid or row["head_sha"] != release.get("target_commitish"):
            raise CheckError("Unexpected Nightly release owner")
        if row["status"] in IN_FLIGHT:
            return {"status": "in_progress", **run_info(rid)}
        if row["status"] != "completed" or row["conclusion"] != "success":
            raise CheckError("Public release failed validation. Retry its publish job.")
        # Duplicate suppression only. The reader independently validates the bytes.
        return {
            "status": "already_published",
            "tag": release["tag_name"],
            **run_info(rid),
        }
    since = start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    until = (start + timedelta(days=1, seconds=-1)).astimezone(timezone.utc)
    for row in pages(
        api,
        WORKFLOW + "/runs",
        "workflow_runs",
        branch=REF,
        created=f"{since}..{until:%Y-%m-%dT%H:%M:%SZ}",
    ):
        if row["status"] == "completed" or row["head_branch"] != REF:
            continue
        if row["event"] not in ("schedule", "workflow_dispatch"):
            continue
        if row["display_title"] == title(row["event"], chip):
            check_owner(row, day, chip)
            if row["status"] not in IN_FLIGHT:
                raise CheckError("Unknown Nightly run status")
            return {"status": "in_progress", **run_info(row["id"])}
    return None


def now():
    return datetime.now(BEIJING)


def dispatch(api, *, run=False, chip="A5"):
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
    dual = markers == [b"KVCLIENT_DISPATCH_API: '2'"]
    legacy = (not markers and any(b"kv_ns_size_tool" in s for s in active)) or (
        markers == [b"KVCLIENT_DISPATCH_API: '1'"]
    )
    if not (
        b"daily_date:" in active
        and any(b"vars.KVCLIENT_NIGHTLY_TRIGGER" in s for s in active)
        and (dual or (chip == "A5" and legacy))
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
        api("/actions/variables/KVCLIENT_NIGHTLY_CHIP", optional=True).get("value")
        or "A2"
    )
    if fallback_chip not in ("A2", "A5"):
        raise CheckError("KVCLIENT_NIGHTLY_CHIP must be A2 or A5")
    start = now().replace(hour=0, minute=0, second=0, microsecond=0)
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
        github_cron_chip=fallback_chip if not mode else None,
        github_cron_other_chip=(
            ("A5" if fallback_chip == "A2" else "A2") if dual and not mode else None
        ),
    )
    previous = covered(api, start, day, chip)
    if previous:
        return {**info, **previous}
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
    except (CheckError, KeyError, TypeError, OSError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, CheckError) else "unverified response"
        raise CheckError(
            f"Dispatch not confirmed ({reason}). Inspect {WEB}/actions before retrying"
        ) from None
    return {**info, **accepted, "status": "dispatched"}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--chip", choices=("A2", "A5"), default="A5")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--check", action="store_true", help="Read-only preflight (default)"
    )
    modes.add_argument(
        "--run", action="store_true", help="Request one Nightly for this chip if needed"
    )
    args = parser.parse_args()
    try:
        result = dispatch(client(credential()), run=args.run, chip=args.chip)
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
