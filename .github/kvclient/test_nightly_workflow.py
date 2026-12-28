"""Exercise the actual workflow's planning, numbering and publish checks offline."""

import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml

FILE = ".github/workflows/kvclient-wheel.yml"
SOURCE = (Path(__file__).resolve().parents[2] / FILE).read_text(encoding="utf8")
WORKFLOW = yaml.load(SOURCE, Loader=yaml.BaseLoader)
JOBS = WORKFLOW["jobs"]
REPO = "xiaotangyuan528/unified-cache-management"
UPSTREAM = "ModelEngine-Group/unified-cache-management"
SHA, SDK = "a" * 40, "b" * 40
DAY = "20261228"
A2 = f"kvclient-nightly/develop-{DAY}"
A5 = f"kvclient-nightly/a5-develop-{DAY}"


def digest(data):
    return hashlib.sha256(data).hexdigest()


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.data = {"repository": {"default_branch": "develop"}}
        self.env = dict(
            WORKFLOW["env"],
            GITHUB_EVENT_NAME="schedule",
            GITHUB_EVENT_PATH="event",
            GITHUB_REPOSITORY=REPO,
            GITHUB_SHA=SHA,
            WORKFLOW_SHA=SHA,
            GITHUB_REF="refs/heads/develop",
            GITHUB_RUN_ID="42",
            GITHUB_RUN_ATTEMPT="1",
            GITHUB_OUTPUT="outputs",
            GITHUB_ENV="env",
            PRIMARY_CHIP="A5",
            NIGHTLY_TRIGGER="",
            ENABLED="true",
            DEFAULT_BRANCH="develop",
            ONCE_DAILY="true",
            SLOTS="{}",
            PUBLISHED="{}",
        )
        self.run = dict(created_at="2026-12-27T17:47:00Z")
        self.rows = {
            "actions/runs/42": self.run,
            "actions/artifacts?per_page=100": [{"artifacts": []}],
            "tags?per_page=100": [[]],
            "releases?per_page=100": [[]],
            f"repos/{UPSTREAM}/branches/develop": {"commit": {"sha": SDK}},
        }
        self.schedule("A5", "47 17 * * *", "A2")

    def schedule(self, primary, cron, chip):
        self.data["schedule"] = cron
        self.env.update(PRIMARY_CHIP=primary, NIGHTLY_CHIP=chip)
        self.run["display_title"] = f"KV Client {chip} FAKE / schedule / develop"

    def dispatch(self, chip, day=DAY, target="nightly"):
        self.data.pop("schedule", None)
        self.data["inputs"] = dict(target=target, chip=chip, daily_date=day)
        self.env.update(GITHUB_EVENT_NAME="workflow_dispatch", NIGHTLY_CHIP=chip)
        self.run["display_title"] = f"KV Client {chip} FAKE / {target} / develop"

    def gh(self, args, **kwargs):
        self.assertEqual(args[:2], ["gh", "api"])
        if "-X" in args:
            self.assertEqual(args[args.index("-X") + 1], "GET")
        (path,) = [s for s in args if s.startswith("repos/")]
        row = self.rows[path.removeprefix(f"repos/{REPO}/")]
        return row if isinstance(row, bytes) else json.dumps(row).encode()

    def step(self, job, index=0, **extra):
        body = JOBS[job]["steps"][index]["run"]
        Path("event").write_text(json.dumps(self.data))
        Path("outputs").write_text("")
        with (
            patch.dict(os.environ, {**self.env, **extra}, clear=True),
            patch.object(subprocess, "check_output", side_effect=self.gh),
            patch(
                "http.client.HTTPSConnection",
                side_effect=AssertionError("Unexpected upload"),
            ),
            redirect_stdout(io.StringIO()),
        ):
            try:
                exec(compile(body, f"{FILE}:{job}", "exec"), {})
            except SystemExit as exc:
                if exc.code != 0:
                    raise
        return dict(
            line.split("=", 1) for line in Path("outputs").read_text().splitlines()
        )

    def inventory(self, releases, tags=()):
        self.rows["releases?per_page=100"] = [releases]
        self.rows["tags?per_page=100"] = [[dict(name=tag) for tag in tags]]
        values = self.step("inventory")
        self.env.update(SLOTS=values["slots"], PUBLISHED=values["published"])

    def build(self, plan, attempt="1"):
        return json.loads(
            self.step(
                "build",
                SPEC=plan["spec"],
                ARTIFACT_NAME=plan["name"],
                OCCUPIED=plan.get("occupied", ""),
                GITHUB_RUN_ATTEMPT=attempt,
            )["spec"]
        )

    def test_schedule_and_permissions(self):
        self.assertEqual(
            WORKFLOW["on"]["schedule"],
            [{"cron": "0 18 * * *"}, {"cron": "47 17 * * *"}],
        )
        inputs = WORKFLOW["on"]["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["chip"]["options"], ["A2", "A5"])
        self.assertEqual(inputs["daily_date"]["default"], "")
        for marker in ("daily_date:", "KVCLIENT_NIGHTLY_TRIGGER", "kv_ns_size_tool"):
            self.assertIn(marker, SOURCE)  # Installed 1dc3d576 A5 client
        lock = WORKFLOW["concurrency"]
        self.assertEqual(lock["cancel-in-progress"], "false")
        self.assertIn("format('nightly-{0}',", lock["group"])
        self.assertIn("github.run_id", lock["group"])
        expression = WORKFLOW["env"]["NIGHTLY_CHIP"][3:-2].strip()
        self.assertIn(expression, lock["group"])
        self.assertIn(expression.removesuffix(" 'A2'"), WORKFLOW["run-name"])
        self.assertIn("cron-disabled", WORKFLOW["run-name"])
        for name in ("inventory", "plan"):
            self.assertIn(
                "vars.KVCLIENT_NIGHTLY_TRIGGER != 'external'", JOBS[name]["if"]
            )
        self.assertIn("vars.KVCLIENT_NIGHTLY_PUBLISH == 'true'", JOBS["publish"]["if"])
        self.assertNotIn("run_attempt", JOBS["publish"]["if"])
        self.assertEqual(JOBS["retry-guard"]["permissions"], {})
        self.assertIn("needs.publish.result == 'skipped'", JOBS["retry-guard"]["if"])
        self.assertEqual(JOBS["build"]["permissions"]["contents"], "read")

    def test_both_crons_and_numbering(self):
        self.inventory([dict(tag_name=A2 + "-2", draft=True)], [A5 + "-8"])
        for primary, secondary in (("A2", "A5"), ("A5", "A2")):
            for cron, chip in (("0 18 * * *", primary), ("47 17 * * *", secondary)):
                self.schedule(primary, cron, chip)
                spec = self.build(self.step("plan"))
                self.assertEqual(
                    (spec["chip"], spec["source_sha"], spec["workflow_sha"]),
                    (chip, SDK, SHA),
                )
                self.assertEqual(spec["business_date"], DAY)
                self.assertEqual(spec["tag"], A5 + "-9" if chip == "A5" else A2 + "-3")
                suffix = "009+develop.a5" if chip == "A5" else "003+develop"
                self.assertEqual(spec["version"], f"0.1.0.dev{DAY}{suffix}")
                if chip == "A5":
                    self.assertIs(spec["kv_client_register_pin"], False)
                    self.assertIs(spec["ucm_register_pin"], True)
                else:
                    self.assertNotIn("kv_client_register_pin", spec)

    def test_reject_routing_changes(self):
        for change in (
            dict(PRIMARY_CHIP="both"),
            dict(NIGHTLY_TRIGGER="external"),
            dict(NIGHTLY_TRIGGER="typo"),
            dict(NIGHTLY_CHIP="A5"),
        ):
            with self.assertRaises(SystemExit):
                self.step("plan", **change)
        self.data["schedule"] = "unrecognized"
        with self.assertRaises(SystemExit):
            self.step("plan")
        self.schedule("A2", "47 17 * * *", "A5")
        self.run["display_title"] = "KV Client A2 FAKE / schedule / develop"
        with self.assertRaisesRegex(SystemExit, "target changed"):
            self.step("plan", GITHUB_RUN_ATTEMPT="2")

    def test_daily_and_manual_are_separate(self):
        for chip, tag, other in (("A2", A2, A5), ("A5", A5, A2)):
            self.dispatch(chip)
            self.inventory([dict(tag_name=other + "-20", draft=False)])
            self.assertEqual(self.build(self.step("plan"))["tag"], tag)
            self.inventory(
                [dict(tag_name=tag + x, draft=False) for x in ("-10", "-2", "")]
            )
            self.assertEqual(self.step("plan"), {"build": "false"})
            self.dispatch(chip, "")
            self.assertEqual(self.build(self.step("plan"))["tag"], tag + "-11")
            self.dispatch(chip, "20261227")
            with self.assertRaisesRegex(SystemExit, "business date"):
                self.step("plan")
            self.dispatch(chip, "20261228", target="preview")
            with self.assertRaisesRegex(SystemExit, "daily_date"):
                self.step("plan")

    def test_failure_isolation_and_exhaustion(self):
        for suffix in ("-1", "-01", "-1000", "-bad"):
            self.inventory([dict(tag_name=A5 + suffix, draft=False)])
            self.dispatch("A5")
            with self.assertRaisesRegex(SystemExit, "Invalid or duplicate"):
                self.step("plan")
            self.dispatch("A2")
            self.assertEqual(self.build(self.step("plan"))["tag"], A2)
        self.inventory([], [A5 + "-999"])
        self.dispatch("A5")
        with self.assertRaisesRegex(SystemExit, "exhausted"):
            self.build(self.step("plan"))

    def test_build_retry_refreshes_slots_and_rejects_public_reruns(self):
        plan = self.step("plan")
        self.rows["actions/runs/41"] = dict(
            event="schedule",
            path=FILE,
            head_branch="develop",
            head_repository={"full_name": REPO},
        )
        self.rows["actions/artifacts?per_page=100"][0]["artifacts"] = [
            dict(
                name=f"reservation-kvclient-nightly-{DAY}-{n}-{SDK[:12]}-{chip}-arm64-cp312-41-try-1",
                workflow_run=dict(id=41, head_branch="develop"),
            )
            for n, chip in ((3, "a2"), (7, "a5"))
        ]
        self.assertEqual(self.build(plan, "2")["sequence"], 4)
        self.rows["tags?per_page=100"] = [[dict(name=A2 + "-5")]]
        spec = self.build(plan, "2")
        self.assertEqual((spec["run_attempt"], spec["sequence"]), (2, 6))
        self.rows["releases?per_page=100"] = [
            [dict(tag_name=A2 + "-6", draft=False, body="edited")]
        ]
        with self.assertRaisesRegex(SystemExit, "original publish"):
            self.build(plan, "3")
        with self.assertRaisesRegex(SystemExit, "original publish"):
            self.step("plan", GITHUB_RUN_ATTEMPT="3")

    def test_preview_and_pr_have_no_public_identity(self):
        self.dispatch("A5", "", target="preview")
        self.assertIsNone(self.build(self.step("plan"))["tag"])
        self.data.pop("inputs")
        self.data.update(
            number=7,
            pull_request=dict(
                draft=False,
                base=dict(ref="develop", sha=SHA, repo=dict(full_name=REPO)),
                head=dict(ref="feature", sha=SDK, repo=dict(full_name=REPO)),
            ),
        )
        self.env.update(
            GITHUB_EVENT_NAME="pull_request", GITHUB_REF="refs/pull/7/merge"
        )
        spec = self.build(self.step("plan"))
        self.assertEqual(
            (spec["build_type"], spec["pr_mode"], spec["chip"], spec["tag"]),
            ("pr", "merge", "A2", None),
        )
        self.data["pull_request"]["draft"] = True
        self.assertEqual(self.step("plan"), {"build": "false"})

    def test_publish_retry_rechecks_own_assets_after_newer_manual_build(self):
        spec = self.build(self.step("plan"))
        wheel = (
            f"uc_manager_kvclient_fake-{spec['version']}-cp312-cp312-linux_aarch64.whl"
        )
        h = digest(b"wheel")
        manifest = json.dumps(
            dict(spec, filename=wheel, sha256=h, ucm_version="0.11.0")
        ).encode()
        blobs = {
            wheel: b"wheel",
            "wheel-result.json": manifest,
            "SHA256SUMS": f"{h}  {wheel}\n".encode(),
        }
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            for name, blob in blobs.items():
                z.writestr(name, blob)
        args = dict(
            GITHUB_RUN_ATTEMPT="2",
            SPEC=json.dumps(spec),
            REQUESTED_CHIP="A2",
            ARTIFACT="43",
            DIGEST=digest(archive.getvalue()),
            MANIFEST=digest(manifest),
        )
        self.rows["actions/artifacts/43"] = dict(
            workflow_run=dict(id=42, head_sha=SHA), expired=False
        )
        self.rows["actions/artifacts/43/zip"] = archive.getvalue()
        later = dict(tag_name=A2 + "-2", draft=False)
        self.rows["releases?per_page=100"] = [[later]]
        self.assertEqual(self.step("publish", **args), {"duplicate": "true"})
        with self.assertRaisesRegex(SystemExit, "Target mismatch"):
            self.step("publish", **args, NIGHTLY_CHIP="A5")
        with self.assertRaisesRegex(SystemExit, "not enabled"):
            self.step("publish", **args, ENABLED="false")
        body = (
            f"Source: https://github.com/{UPSTREAM}/commit/{SDK}\n"
            f"Workflow: {SHA}\nRun: https://github.com/{REPO}/actions/runs/42\n"
            "ARM64 installation & loading passed. Device validation not performed.\n"
            f"Artifact: 43\nManifest SHA256: {digest(manifest)}\nWheel SHA256: {h}"
        )
        own = dict(
            id=44,
            tag_name=A2,
            draft=False,
            body=body,
            prerelease=True,
            target_commitish=SHA,
            html_url="release",
        )
        self.rows["releases?per_page=100"] = [[later, own]]
        self.rows["releases/44"] = own
        self.rows["git/ref/tags/" + A2] = dict(object=dict(sha=SHA))
        self.rows["releases/44/assets?per_page=100"] = [
            [
                dict(
                    name=name,
                    state="uploaded",
                    size=len(blob),
                    digest="sha256:" + digest(blob),
                    browser_download_url=f"https://github.com/{REPO}/releases/download/{A2}/"
                    + name.replace("+", "%2B"),
                )
                for name, blob in blobs.items()
            ]
        ]
        urls = self.step("publish", **args)["urls"]
        self.assertEqual(set(json.loads(urls)), set(blobs))
        with (
            patch.dict(own, body="edited"),
            self.assertRaisesRegex(SystemExit, "identity conflict"),
        ):
            self.step("publish", **args)

        def read(cmd, env):
            self.assertEqual(env, {"PATH": "offline"})
            self.assertEqual(cmd[0], "curl")
            return blobs[cmd[-1].split("/")[-1].replace("%2B", "+")]

        with patch.object(self, "gh", side_effect=read) as downloads:
            self.step("publish", 1, URLS=urls, TAG=A2, PATH="offline")
            self.assertEqual(downloads.call_count, 3)
            with (
                patch.dict(blobs, {wheel: b"corrupt"}),
                self.assertRaisesRegex(SystemExit, "differs"),
            ):
                self.step("publish", 1, URLS=urls, TAG=A2, PATH="offline")


if __name__ == "__main__":
    unittest.main()
