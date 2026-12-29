"""Exercise the actual workflow's planning, numbering and publish checks offline."""

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml
from test_dispatch_nightly import d, public_fixture

FILE = ".github/workflows/kvclient-wheel.yml"
SOURCE = (Path(__file__).resolve().parents[2] / FILE).read_text(encoding="utf8")
WORKFLOW = yaml.load(SOURCE, Loader=yaml.BaseLoader)
JOBS = WORKFLOW["jobs"]
HELPER = (
    Path(__file__).with_name("dispatch_nightly.py").read_text(encoding="utf8").encode()
)
REPO = "xiaotangyuan528/unified-cache-management"
UPSTREAM = "ModelEngine-Group/unified-cache-management"
SHA, SDK = "a" * 40, "b" * 40
HELPER_KEY = f"contents/.github/kvclient/dispatch_nightly.py?ref={SHA}"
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
            HELPER_KEY: {"content": base64.b64encode(HELPER).decode()},
            "actions/runs/42": self.run,
            "actions/artifacts?per_page=100": [{"artifacts": []}],
            "tags?per_page=100": [[]],
            "releases?per_page=100": [[]],
            f"repos/{UPSTREAM}/branches/develop": {"commit": {"sha": SDK}},
        }
        self.schedule("A5", "47 17 * * *", "A2")

    def schedule(self, primary, cron, chip):
        self.data.pop("inputs", None)
        self.env["GITHUB_EVENT_NAME"] = "schedule"
        self.data["schedule"] = cron
        self.env.update(PRIMARY_CHIP=primary, NIGHTLY_CHIP=chip)
        self.run["display_title"] = f"KV Client {chip} FAKE / schedule / develop"

    def dispatch(self, chip, day=DAY, target="nightly"):
        self.data.pop("schedule", None)
        self.env["ONCE_DAILY"] = "true" if day else "false"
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
            redirect_stdout(io.StringIO()) as logs,
        ):
            try:
                exec(compile(body, f"{FILE}:{job}", "exec"), {})
            except SystemExit as exc:
                if exc.code != 0:
                    raise
        self.log = logs.getvalue()
        return dict(
            line.split("=", 1) for line in Path("outputs").read_text().splitlines()
        )

    def public(self, chip, n):
        release, owner, ref = public_fixture(chip, n, DAY, SHA)
        self.rows[f"actions/runs/{n}"] = owner
        self.rows["git/ref/tags/" + release["tag_name"]] = ref
        return release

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
        self.assertEqual(WORKFLOW["env"]["KVCLIENT_GUARD_SHA256"], digest(HELPER))
        self.assertEqual(WORKFLOW["env"]["KVCLIENT_BASE_VERSION"], d.BASE_VERSION)
        self.assertEqual(d.BASE_VERSION, "0.1.0")
        for name in ("inventory", "plan"):
            self.assertIn(
                "vars.KVCLIENT_NIGHTLY_TRIGGER != 'external'", JOBS[name]["if"]
            )
        self.assertIn("vars.KVCLIENT_NIGHTLY_PUBLISH == 'true'", JOBS["publish"]["if"])
        self.assertNotIn("run_attempt", JOBS["publish"]["if"])
        self.assertEqual(JOBS["retry-guard"]["permissions"], {})
        self.assertIn("needs.publish.result == 'skipped'", JOBS["retry-guard"]["if"])
        self.assertEqual(JOBS["build"]["permissions"]["contents"], "read")

    def test_only_the_verified_wheel_can_reach_pip(self):
        script, = (step["run"] for step in JOBS["build"]["steps"]
                   if "CHECK_WHEEL" in step.get("run", ""))
        before, after = script.split("\nCHECK_WHEEL\n")
        self.assertNotIn("-m pip install", before)
        self.assertIn('"${wheels[0]}"', after.split("-m pip install", 1)[1].splitlines()[0])
        code = before.split('"${wheels[0]}" <<\'CHECK_WHEEL\'\n', 1)[1]
        wheel = Path("candidate.whl")
        wheel.write_bytes(b"original")
        Path("wheel-result.json").write_text(
            json.dumps({"filename": wheel.name, "sha256": digest(wheel.read_bytes())})
        )
        with patch.object(sys, "argv", ["-", str(wheel)]):
            exec(code, {})
            wheel.write_bytes(b"modified")
            with self.assertRaisesRegex(SystemExit, "SHA256 mismatch"):
                exec(code, {})
        with patch.object(sys, "argv", ["-", "different.whl"]):
            with self.assertRaisesRegex(SystemExit, "filename"):
                exec(code, {})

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
            self.inventory([self.public(chip, n) for n in (10, 2, 1)])
            self.assertEqual(self.step("plan"), {"build": "false"})
            self.dispatch(chip, "")
            self.assertEqual(self.build(self.step("plan"))["tag"], tag + "-11")
            self.dispatch(chip, "20261227")
            with self.assertRaisesRegex(SystemExit, "business date"):
                self.step("plan")
            self.dispatch(chip, "20261228", target="preview")
            with self.assertRaisesRegex(SystemExit, "daily_date"):
                self.step("plan")

    def test_highest_public_run_gates_each_cron_and_dated_dispatch(self):
        for chip, other in (("A5", "A2"), ("A2", "A5")):
            latest = self.public(chip, 10)
            self.inventory([self.public(chip, 2), latest])
            run = self.rows["actions/runs/10"]
            for mode in ("primary", "other", "dated"):
                if mode == "dated":
                    self.dispatch(chip)
                elif mode == "primary":
                    self.schedule(chip, "0 18 * * *", chip)
                else:
                    self.schedule(other, "47 17 * * *", chip)
                with self.subTest(chip=chip, mode=mode):
                    self.assertEqual(self.step("plan"), {"build": "false"})
                    self.assertIn("already_published", self.log)
                    with patch.dict(run, status="in_progress", conclusion=None):
                        self.assertEqual(self.step("plan"), {"build": "false"})
                        self.assertIn("in_progress", self.log)
                    with patch.dict(run, conclusion="failure"):
                        with self.assertRaisesRegex(SystemExit, "original publish"):
                            self.step("plan")
                    with patch.dict(latest["assets"][0], digest="bad"):
                        with self.assertRaisesRegex(SystemExit, "original publish"):
                            self.step("plan")
            with patch.dict(run, conclusion="failure"):
                self.dispatch(other)
                self.assertEqual(self.build(self.step("plan"))["sequence"], 1)
                self.dispatch(chip, "")
                self.assertEqual(self.build(self.step("plan"))["sequence"], 11)

    def test_business_day_belongs_to_run_creation(self):
        for chip in ("A2", "A5"):
            self.dispatch(chip, "20261227")
            self.run["created_at"] = "2026-12-27T15:59:59Z"
            first = self.step("plan")
            self.assertEqual(self.build(first, "2")["business_date"], "20261227")
            self.run["created_at"] = "2026-12-27T16:00:00Z"
            with self.assertRaisesRegex(SystemExit, "business date"):
                self.step("plan")
            self.dispatch(chip)
            self.assertEqual(self.build(self.step("plan"))["business_date"], DAY)

    def test_duplicate_check_requires_the_reviewed_helper(self):
        self.inventory([self.public("A2", 2)])
        bad = base64.b64encode(b"raise AssertionError('untrusted')").decode()
        with (
            patch.dict(self.rows[HELPER_KEY], content=bad),
            self.assertRaisesRegex(SystemExit, "helper digest"),
        ):
            self.step("plan")
        with self.assertRaisesRegex(SystemExit, "Untrusted workflow"):
            self.step("plan", WORKFLOW_SHA=SDK)
        self.rows["releases?per_page=100"] = [[]]
        with self.assertRaisesRegex(SystemExit, "changed during preflight"):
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

    def publish_fixture(self, chip="A2"):
        self.schedule(chip, "0 18 * * *", chip)
        self.inventory([])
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
            REQUESTED_CHIP=chip,
            ARTIFACT="43",
            DIGEST=digest(archive.getvalue()),
            MANIFEST=digest(manifest),
        )
        self.rows["actions/artifacts/43"] = dict(
            id=43,
            name=f"kvclient-nightly-{DAY}-1-{SDK}-{chip.lower()}-arm64-cp312-42-try-1-m{digest(manifest)}",
            workflow_run=dict(id=42, head_sha=SHA),
            expired=False,
        )
        self.rows["actions/artifacts/43/zip"] = archive.getvalue()
        note = (
            "A5 functional target: generic ascend, UCM PIN on, KV Client PIN off. "
            "Build/load checks used CANN 9.1.0 / 910B.\n"
            if chip == "A5"
            else ""
        )
        body = (
            f"Source: https://github.com/{UPSTREAM}/commit/{SDK}\n"
            f"Workflow: {SHA}\nRun: https://github.com/{REPO}/actions/runs/42\n"
            f"{note}"
            "ARM64 installation & loading passed. Device validation not performed.\n"
            f"Artifact: 43\nManifest SHA256: {digest(manifest)}\nWheel SHA256: {h}"
        )
        tag = spec["tag"]
        own = dict(
            id=44,
            tag_name=tag,
            draft=False,
            body=body,
            prerelease=True,
            target_commitish=SHA,
            html_url="release",
        )
        self.rows["releases?per_page=100"] = [[own]]
        self.rows["releases/44"] = own
        self.rows["git/ref/tags/" + tag] = dict(
            ref="refs/tags/" + tag, object=dict(sha=SHA, type="commit")
        )
        self.rows["releases/44/assets?per_page=100"] = [
            [
                dict(
                    id=i,
                    name=name,
                    state="uploaded",
                    size=len(blob),
                    digest="sha256:" + digest(blob),
                    browser_download_url=f"https://github.com/{REPO}/releases/download/{tag}/"
                    + name.replace("+", "%2B"),
                )
                for i, (name, blob) in enumerate(blobs.items(), 1)
            ]
        ]
        return args, own, blobs

    def test_mixed_reservations_and_sealed_products_survive_retries(self):
        plan = self.step("plan")
        self.rows["actions/runs/41"] = dict(
            event="schedule",
            path=FILE,
            head_branch=d.REF,
            head_repository={"full_name": REPO},
        )
        artifacts = self.rows["actions/artifacts?per_page=100"][0]["artifacts"]
        for n, kind, source, marker in (
            (3, "reservation-", SDK[:12], ""),
            (5, "evidence-", SDK, ""),
            (7, "", SDK, "-m" + "c" * 64),
        ):
            name = f"{kind}kvclient-nightly-{DAY}-{n}-{source}-a2-arm64-cp312-41-try-1{marker}"
            artifacts.append(
                dict(name=name, workflow_run=dict(id=41, head_branch=d.REF))
            )
            output = self.step(
                "build",
                SPEC=plan["spec"],
                ARTIFACT_NAME=plan["name"],
                OCCUPIED=plan.get("occupied", ""),
                GITHUB_RUN_ATTEMPT="2",
            )
            self.assertEqual(json.loads(output["spec"])["sequence"], n + 1)
            self.assertEqual(
                output["name"],
                f"kvclient-nightly-{DAY}-{n+1}-{SDK}-a2-arm64-cp312-42-try-2",
            )
            self.assertEqual(
                output["reservation"],
                f"kvclient-nightly-{DAY}-{n+1}-{SDK[:12]}-a2-arm64-cp312-42-try-2",
            )
        reservation = next(
            s
            for s in JOBS["build"]["steps"]
            if s.get("with", {}).get("path") == "reservation.json"
        )
        self.assertEqual(
            reservation["with"]["name"],
            "reservation-${{ steps.identity.outputs.reservation }}",
        )
        upload = next(s for s in JOBS["build"]["steps"] if s.get("id") == "upload")
        name = upload["with"]["name"]
        self.assertIn(
            ".build_type == 'nightly' && format('-m{0}', steps.seal.outputs.manifest) || ''",
            name,
        )
        self.assertEqual(upload["with"]["retention-days"], "7")

    def test_publish_checks_artifact_before_downloading_or_writing(self):
        for chip in ("A2", "A5"):
            args, _, _ = self.publish_fixture(chip)
            record = self.rows["actions/artifacts/43"]
            del self.rows["actions/artifacts/43/zip"]
            name = record["name"]
            for values in (
                dict(id=44),
                dict(expired=True),
                dict(name=name.replace(SDK, SDK[:12])),
                dict(name=name.replace("-try-1", "-try-2")),
                dict(name=name.replace(args["MANIFEST"], "d" * 64)),
                dict(name=name.replace("-m" + args["MANIFEST"], "")),
                dict(workflow_run=dict(id=99, head_sha=SHA)),
            ):
                with (
                    patch.dict(record, values),
                    self.assertRaisesRegex(SystemExit, "Wrong or expired artifact"),
                ):
                    self.step("publish", **args)

    def test_publish_rechecks_newest_public_owner_without_writing(self):
        for chip in ("A2", "A5"):
            args, own, _ = self.publish_fixture(chip)
            latest = self.public(chip, 10)
            self.rows["releases?per_page=100"] = [[latest, self.public(chip, 2)]]
            run = self.rows["actions/runs/10"]

            def check():
                return self.step("publish", **args)

            self.assertEqual(
                check(), {"duplicate": "true", "coverage": "already_published"}
            )
            with patch.dict(run, status="queued", conclusion=None):
                self.assertEqual(check()["coverage"], "in_progress")
            for obj, change in (
                (run, dict(conclusion="failure")),
                (latest["assets"][0], dict(size=65537)),
                (latest["assets"][1], dict(id=1)),
                (latest, dict(tag_name=own["tag_name"] + "-bad")),
                (self.rows[HELPER_KEY], dict(content="AA==")),
            ):
                with patch.dict(obj, change), self.assertRaises(SystemExit):
                    check()
            with self.assertRaisesRegex(SystemExit, "Untrusted workflow"):
                self.step("publish", GITHUB_REF="refs/heads/other", **args)
            with patch.dict(self.rows):
                self.rows["releases?per_page=100"] = [[self.public(chip, 42)]]
                with self.assertRaisesRegex(SystemExit, "ambiguous"):
                    check()

    def test_publish_retry_rechecks_own_assets_after_newer_manual_build(self):
        for chip in ("A2", "A5"):
            args, own, blobs = self.publish_fixture(chip)
            self.rows["releases?per_page=100"] = [[self.public(chip, 2), own]]
            with self.assertRaisesRegex(SystemExit, "Target mismatch"):
                other = "A2" if chip == "A5" else "A5"
                self.step("publish", **args, NIGHTLY_CHIP=other)
            with self.assertRaisesRegex(SystemExit, "not enabled"):
                self.step("publish", **args, ENABLED="false")
            with (
                patch.dict(own, body="edited"),
                self.assertRaisesRegex(SystemExit, "identity conflict"),
            ):
                self.step("publish", **args)
            urls = self.step("publish", **args)["urls"]
            self.assertEqual(set(json.loads(urls)), set(blobs))
            with patch.object(self, "gh", side_effect=self.reader(blobs)) as calls:
                self.step("publish", 1, URLS=urls, TAG=own["tag_name"], PATH="offline")
                self.assertEqual(calls.call_count, 3)

    def test_draft_tag_conflict_prevents_upload_and_publication(self):
        args, own, _ = self.publish_fixture()
        own["draft"] = True
        ref = "git/matching-refs/tags/" + own["tag_name"]
        self.rows[ref] = [self.rows["git/ref/tags/" + own["tag_name"]]]
        assets = self.rows["releases/44/assets?per_page=100"][0]
        missing = assets.pop()
        # Any attempted HTTP upload or non-GET gh request fails the test.
        with self.assertRaisesRegex(SystemExit, "before draft upload"):
            self.step("publish", **args)
        assets.append(missing)
        get = self.gh
        seen = []

        def collide(cmd, **kwargs):
            if any(a.endswith(ref) for a in cmd):
                seen.append(ref)
                if len(seen) == 1:
                    return b"[]"
            return get(cmd, **kwargs)

        with (
            patch.object(self, "gh", side_effect=collide),
            self.assertRaisesRegex(SystemExit, "Incomplete draft or tag conflict"),
        ):
            self.step("publish", **args)
        self.assertEqual(len(seen), 2)

    def test_publish_rejects_oversize_before_any_release_write(self):
        args, _, blobs = self.publish_fixture()
        self.rows["releases?per_page=100"] = [[]]
        for name, blob in blobs.items():
            limit = 128 * 1024**2 if name.endswith(".whl") else 65536
            oversized = type("Oversized", (bytes,), {"__len__": lambda _: limit + 1})
            with (
                self.subTest(asset=name),
                patch.dict(blobs, {name: oversized(blob)}),
                patch.object(zipfile.ZipFile, "read", side_effect=blobs.__getitem__),
                self.assertRaisesRegex(SystemExit, "asset size"),
            ):
                self.step("publish", **args)

    def reader(self, blobs):
        def read(cmd, env):
            self.assertEqual(env, {"PATH": "offline"})
            self.assertEqual(cmd[0], "curl")
            self.assertNotIn("--retry", cmd)
            for flag in ("--proto", "--proto-redir"):
                self.assertEqual(cmd[cmd.index(flag) + 1], "=https")
            return blobs[cmd[-1].split("/")[-1].replace("%2B", "+")]

        return read

    def test_readback_retries_discard_partial_bytes(self):
        args, own, blobs = self.publish_fixture("A5")
        urls = self.step("publish", **args)["urls"]
        params = dict(URLS=urls, TAG=own["tag_name"], PATH="offline")
        read = self.reader(blobs)
        failed = subprocess.CalledProcessError(18, "curl", output=b"partial")
        tried = []

        def interrupt(cmd, env):
            tried.append(cmd[-1])
            if len(tried) == 1:
                raise failed
            return read(cmd, env)

        with (
            patch("time.sleep") as sleep,
            patch.object(self, "gh", side_effect=interrupt),
        ):
            self.step("publish", 1, **params)
            self.assertEqual(len(tried), 4)
            self.assertEqual(tried[0], tried[1])
            self.assertIn("%2B", tried[0])
            sleep.assert_called_once_with(1)
        with (
            patch("time.sleep"),
            patch.object(self, "gh", side_effect=failed) as get,
            self.assertRaisesRegex(SystemExit, "Anonymous download failed"),
        ):
            self.step("publish", 1, **params)
        self.assertEqual(get.call_count, 4)
        with (
            patch.dict(blobs, {"SHA256SUMS": b"corrupt"}),
            patch.object(self, "gh", side_effect=read),
            self.assertRaisesRegex(SystemExit, "differs"),
        ):
            self.step("publish", 1, **params)


if __name__ == "__main__":
    unittest.main()
