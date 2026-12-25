#!/usr/bin/env python3
"""Run once from the blue-zone scheduler at 02:00 Asia/Shanghai (Python 3.9+).

    python3 .github/kvclient/dispatch_nightly.py --check
    python3 .github/kvclient/dispatch_nightly.py --run

This file can be downloaded and run by itself. No scheduler is installed.
Use an injected GH_TOKEN / GITHUB_TOKEN, GitHub CLI, or an existing Git
credential for the fork owner. Limit the token to this fork, Actions write,
Contents read and Variables read. A check makes GET requests only. It cannot
prove POST access. Exit 0 means ready, already covered, or accepted by GitHub,
not successful publication. On an uncertain POST, inspect Actions before retrying.

During handover keep the GitHub cron enabled. After a verified external run, set
KVCLIENT_NIGHTLY_TRIGGER=external in the fork to skip subsequent cron runs.
Unset it to restore the fallback. Leave daily_date empty for manual rebuilds.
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
    for page in range(1, (25 if path == "/releases" else 10) + 1):
        query = urllib.parse.urlencode(dict(params, per_page=100, page=page))
        data = api(f"{path}?{query}")
        rows = data[key] if key else data
        if not isinstance(rows, list):
            raise CheckError("Invalid GitHub page")
        yield from rows
        if len(rows) < 100:
            if key and page == 1 and data.get("total_count", len(rows)) > len(rows):
                raise CheckError("Incomplete Actions inventory")
            return
    raise CheckError("GitHub inventory exceeded the safe preflight limit")


def run_info(run_id):
    if type(run_id) is not int or run_id < 1:
        raise CheckError("Missing or invalid Actions run ID")
    return {"run_id": run_id, "url": f"{WEB}/actions/runs/{run_id}"}


def covered(api, start, day):
    prefix = f"kvclient-nightly/a5-develop-{day}"
    public = {}
    for row in pages(api, "/releases"):
        if row["draft"] or not row["tag_name"].startswith(prefix):
            continue
        suffix = row["tag_name"][len(prefix) :]
        if suffix and not re.fullmatch(r"-[1-9][0-9]{0,2}", suffix):
            raise CheckError("Invalid release sequence")
        seq = int(suffix[1:] or 1)
        if (seq == 1 and suffix) or seq in public:
            raise CheckError("Noncanonical or duplicate A5 tag")
        public[seq] = row
    if public:
        release = public[max(public)]
        owners = re.findall(
            rf"(?m)^Run: {re.escape(WEB)}/actions/runs/([1-9][0-9]*)\r?$",
            release.get("body") or "",
        )
        assets = release["assets"]
        names = {a["name"] for a in assets}
        if (
            not release["prerelease"]
            or len(owners) != 1
            or len(assets) != 3
            or not {"wheel-result.json", "SHA256SUMS"} < names
            or not any(n.endswith("-cp312-cp312-linux_aarch64.whl") for n in names)
            or any(a["state"] != "uploaded" or a["size"] <= 0 for a in assets)
        ):
            raise CheckError(
                "Existing A5 release is incomplete or unrecognized; inspect it first"
            )
        rid = int(owners[0])
        run = api(f"/actions/runs/{rid}")
        if (
            run.get("id") != rid
            or run.get("path") != FILE
            or run.get("head_branch") != REF
            or run.get("event") not in ("schedule", "workflow_dispatch")
            or run.get("head_sha") != release.get("target_commitish")
            or not re.fullmatch("[0-9a-f]{40}", run.get("head_sha") or "")
            or run.get("repository", {}).get("full_name") != REPO
            or run.get("head_repository", {}).get("full_name") != REPO
        ):
            raise CheckError("Unexpected existing producer run")
        created = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
        if not created.tzinfo or created.astimezone(BEIJING).strftime("%Y%m%d") != day:
            raise CheckError("Existing producer day mismatch")
        if run["status"] in {
            "queued",
            "in_progress",
            "pending",
            "requested",
            "waiting",
        }:
            return {"status": "in_progress", **run_info(rid)}
        if run["status"] != "completed" or run["conclusion"] != "success":
            raise CheckError(
                "Public release did not pass the producer run; inspect before recovery"
            )
        # A duplicate-suppression receipt. Full delivery acceptance belongs to the nightly reader.
        return {
            "status": "already_published",
            "tag": release["tag_name"],
            **run_info(rid),
        }
    since = start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for row in pages(
        api, WORKFLOW + "/runs", "workflow_runs", branch=REF, created=">=" + since
    ):
        if row["status"] == "completed" or row["head_branch"] != REF:
            continue
        if row["event"] not in ("schedule", "workflow_dispatch"):
            continue
        if row["display_title"] in (
            "KV Client A5 FAKE / schedule / develop",
            "KV Client A5 FAKE / nightly / develop",
        ):
            return {"status": "in_progress", **run_info(row["id"])}
    return None


def now():
    return datetime.now(BEIJING)


def dispatch(api, *, run=False):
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
    # Keep this file runnable alone, including on hosts with no YAML parser.
    # The workflow tests also parse and check the actual inputs and run titles.
    active = [
        line.strip()
        for line in source.splitlines()
        if not line.lstrip().startswith(b"#")
    ]
    markers = [line for line in active if line.startswith(b"KVCLIENT_DISPATCH_API:")]
    known = markers == [b"KVCLIENT_DISPATCH_API: '1'"]
    legacy = not markers and any(b"kv_ns_size_tool" in line for line in active)
    if not (
        b"daily_date:" in active
        and any(b"vars.KVCLIENT_NIGHTLY_TRIGGER" in line for line in active)
        and (known or legacy)
    ):
        raise CheckError(
            "Deploy the updated workflow to develop before using this entry"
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
        chip="A5",
        business_date=day,
        github_cron_fallback=not mode,
        github_cron_chip=fallback_chip if not mode else None,
    )
    previous = covered(api, start, day)
    if previous:
        return {**info, **previous}
    if not run:
        return {**info, "status": "ready"}
    if now().date() != start.date() or api(f"/branches/{REF}")["commit"]["sha"] != sha:
        raise CheckError("Date or develop changed during preflight; check again")
    payload = {
        "ref": REF,
        "inputs": {"target": "nightly", "chip": "A5", "daily_date": day},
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
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--check", action="store_true", help="Read-only preflight (default)"
    )
    modes.add_argument(
        "--run", action="store_true", help="Request one A5 Nightly if needed"
    )
    args = parser.parse_args()
    try:
        result = dispatch(client(credential()), run=args.run)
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
