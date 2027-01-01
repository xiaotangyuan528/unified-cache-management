"""Exercise the actual workflow's planning, numbering and publish checks offline."""

import base64
import hashlib
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
import zipfile
from contextlib import redirect_stdout
from itertools import permutations
from pathlib import Path
from unittest.mock import patch

import prepare_runtime as selector
import yaml
from test_dispatch_nightly import d, owner_run
from wheel_members import file_names

HERE = Path(__file__).resolve().parent
SELECTOR = HERE.parents[1] / selector.SELECTOR
SDK_CMAKE = SELECTOR.read_text().encode()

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
        os.chdir(Path(tmp.name).resolve())
        shutil.copytree(
            HERE,
            Path("control/.github/kvclient"),
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        self.writes = []
        self.assets, self.blobs = [], {}
        self.break_at = None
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
            GH_TOKEN="offline",
            NIGHTLY_TRIGGER="",
            ENABLED="true",
            DEFAULT_BRANCH="develop",
            ONCE_DAILY="true",
            SLOTS="{}",
            PUBLISHED="{}",
        )
        self.run = dict(created_at="2026-12-27T17:47:00Z")
        self.rows = {
            f"repos/{UPSTREAM}/contents/{selector.SELECTOR}?ref={SDK}": {
                "content": base64.b64encode(SDK_CMAKE).decode()
            },
            HELPER_KEY: {"content": base64.b64encode(HELPER).decode()},
            "actions/runs/42": self.run,
            "actions/artifacts?per_page=100": [{"artifacts": []}],
            "tags?per_page=100": [[]],
            "releases?per_page=100": [[]],
            f"repos/{UPSTREAM}/branches/develop": {"commit": {"sha": SDK}},
        }
        self.schedule()

    def schedule(self, cron="0 18 * * *"):
        self.data.pop("inputs", None)
        self.env["GITHUB_EVENT_NAME"] = "schedule"
        self.data["schedule"] = cron
        self.run["display_title"] = "KV Client 10-wheel FAKE / schedule / develop"

    def dispatch(self, chip, day=DAY, target="nightly"):
        self.data.pop("schedule", None)
        self.env["ONCE_DAILY"] = "true" if day else "false"
        self.data["inputs"] = dict(target=target, chip=chip, daily_date=day)
        self.env.update(GITHUB_EVENT_NAME="workflow_dispatch", NIGHTLY_CHIP=chip)
        self.run["display_title"] = f"KV Client 10-wheel FAKE / {target} / develop"

    def gh(self, args, **kwargs):
        self.assertEqual(args[:2], ["gh", "api"])
        (path,) = [s for s in args if s.startswith("repos/")]
        key = path.removeprefix(f"repos/{REPO}/")
        method = args[args.index("-X") + 1] if "-X" in args else "GET"
        if method != "GET":
            payload = json.loads(kwargs["input"])
            self.assertEqual(payload["make_latest"], "false")
            self.assertTrue(payload["prerelease"])
            self.writes.append((method, key))
            if method == "POST":
                self.assertEqual(key, "releases")
                self.assertTrue(payload["draft"])
                self.release = dict(
                    payload, id=77, html_url=d.WEB + "/releases/77", assets=self.assets
                )
                self.rows["releases/77"] = self.release
                self.rows["releases/77/assets?per_page=100"] = [self.assets]
                self.rows["releases?per_page=100"][0].append(self.release)
            else:
                self.assertEqual((method, key), ("PATCH", "releases/77"))
                self.assertEqual(len(self.assets), 11)
                self.assertIs(payload["draft"], False)
                self.release.update(payload)
                tag = self.release["tag_name"]
                self.rows["git/ref/tags/" + tag] = dict(
                    ref="refs/tags/" + tag, object=dict(type="commit", sha=SHA)
                )
            return json.dumps(self.release).encode()
        row = self.rows[key]
        return row if isinstance(row, bytes) else json.dumps(row).encode()

    def step(self, job, index=0, **extra):
        body = [s["run"] for s in JOBS[job]["steps"] if "run" in s][index]
        Path("event").write_text(json.dumps(self.data))
        Path("outputs").write_text("")
        with (
            patch.dict(os.environ, {**self.env, **extra}, clear=True),
            patch.object(subprocess, "check_output", side_effect=self.gh),
            patch(
                "http.client.HTTPSConnection",
                side_effect=self.connection,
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

    def connection(self, host, timeout):
        self.assertEqual(host, "uploads.github.com")
        state = self

        class Fake:
            def request(self, method, path, body, headers):
                url = urllib.parse.urlsplit(path)
                state.assertEqual(
                    (method, url.path),
                    ("POST", "/repos/" + REPO + "/releases/77/assets"),
                )
                state.assertEqual(headers["Content-Length"], str(len(body)))
                name = urllib.parse.parse_qs(url.query)["name"][0]
                state.assertNotIn(name, state.blobs)
                if name.endswith(".whl"):
                    state.assertIn("%2B", path)
                if state.break_at == len(state.assets):
                    raise TimeoutError("simulated timeout")
                self.asset = dict(
                    name=name,
                    id=900 + len(state.assets),
                    size=len(body),
                    digest="sha256:" + digest(body),
                    state="uploaded",
                    browser_download_url=d.WEB
                    + "/releases/download/"
                    + urllib.parse.quote(state.release["tag_name"], safe="")
                    + "/"
                    + urllib.parse.quote(name),
                )
                state.writes.append(("upload", name))
                state.assets.append(self.asset)
                state.blobs[name] = body

            def getresponse(self):
                response = io.BytesIO(json.dumps(self.asset).encode())
                response.status = 201
                return response

            def close(self):
                pass

        return Fake()

    def inventory(self, releases, tags=()):
        self.rows["releases?per_page=100"] = [releases]
        self.rows["tags?per_page=100"] = [[dict(name=tag) for tag in tags]]
        values = self.step("inventory")
        self.env.update(SLOTS=values["slots"], PUBLISHED=values["published"])

    def build(self, plan, attempt="1", index=0):
        target = json.loads(plan["matrix"])["include"][index]
        return self.step(
            "build",
            SPEC=json.dumps(target["spec"]),
            ARTIFACT_NAME=target["name"],
            GITHUB_RUN_ATTEMPT=attempt,
        )

    def test_schedule_and_permissions(self):
        self.assertEqual(WORKFLOW["on"]["schedule"], [{"cron": "0 18 * * *"}])
        self.assertEqual(WORKFLOW["concurrency"]["queue"], "max")
        self.assertEqual(WORKFLOW["concurrency"]["cancel-in-progress"], "false")
        self.assertIn("nightly-matrix", WORKFLOW["concurrency"]["group"])
        self.assertIn("!cancelled()", JOBS["build"]["if"])
        self.assertEqual(JOBS["build"]["strategy"]["fail-fast"], "false")
        self.assertEqual(WORKFLOW["env"]["KVCLIENT_GUARD_SHA256"], digest(HELPER))
        self.assertEqual(
            JOBS["build"]["name"],
            "build (${{ matrix.target }}${{ matrix.spec.build_type == 'nightly' && format('-n{0}', matrix.spec.sequence) || '' }})",
        )
        for job in ("build", "plan"):
            self.assertNotIn("write", JOBS[job]["permissions"].values())
        for job in ("inventory", "publish"):
            for token in (
                "github.event.repository.default_branch",
                "inputs.target == 'nightly'",
                "github.repository == ",
            ):
                self.assertIn(token, JOBS[job]["if"])
        self.assertIn("needs.build.result == 'success'", JOBS["publish"]["if"])
        self.assertIn("vars.KVCLIENT_NIGHTLY_PUBLISH == 'true'", JOBS["publish"]["if"])
        self.assertEqual(JOBS["retry-guard"]["permissions"], {})
        self.assertIn("needs.publish.result == 'skipped'", JOBS["retry-guard"]["if"])

    def test_auditwheel_directory_entries_do_not_hide_files(self):
        def inspect(extra):
            with zipfile.ZipFile("members.zip", "w") as z:
                z.writestr("ucm/lib.so", b"payload")
                z.writestr("pkg.dist-info/RECORD", b"metadata")
                for path, data in extra:
                    z.writestr(path, data)
            with zipfile.ZipFile("members.zip") as z:
                return file_names(z)

        expected = {"ucm/lib.so", "pkg.dist-info/RECORD"}
        self.assertEqual(inspect([]), expected)
        self.assertEqual(inspect([("ucm/", b""), ("pkg.dist-info/", b"")]), expected)
        self.assertNotEqual(inspect([("ucm/extra.so", b"extra")]), expected)
        link = zipfile.ZipInfo("ucm/link")
        link.external_attr = 0o120777 << 16
        for path, data in (
            ("ucm/", b"content"),
            ("unused/", b""),
            ("../x", b""),
            ("ucm", b"x"),
            (link, b"x"),
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                inspect([(path, data)])
        with self.assertWarns(UserWarning), self.assertRaises(ValueError):
            inspect([("ucm/lib.so", b"duplicate")])

    def test_runtime_mapping_is_exact_and_reversible(self):
        planned, updated, patch_bytes = selector.resolve(SDK_CMAKE)
        self.assertEqual(
            updated.replace(selector.AFTER.encode(), selector.BEFORE.encode()),
            SDK_CMAKE,
        )
        self.assertEqual(planned["patch_sha256"], digest(patch_bytes))
        self.assertIsNone(selector.resolve(updated)[0]["patch_sha256"])
        src = Path("sdk") / selector.SELECTOR
        src.parent.mkdir(parents=True)
        src.write_bytes(SDK_CMAKE)
        Path("audit").mkdir()
        with self.assertRaises(ValueError):
            selector.prepare(Path("sdk"), Path("audit"), {})
        self.assertEqual(src.read_bytes(), SDK_CMAKE)
        with redirect_stdout(io.StringIO()):
            selector.prepare(Path("sdk"), Path("audit"), planned)
        self.assertEqual(src.read_bytes(), updated)
        self.assertEqual(Path("audit/kv-runtime.patch").read_bytes(), patch_bytes)
        with self.assertRaises(ValueError):
            selector.resolve(SDK_CMAKE + b"\n# upstream drift")

    def test_only_the_verified_wheel_can_reach_pip(self):
        script = (HERE / "native.sh").read_text()
        before, after = script.split("\nCHECK_WHEEL\n")
        self.assertNotIn("-m pip install", before)
        self.assertIn(
            '"${wheels[0]}"', after.split("-m pip install", 1)[1].splitlines()[0]
        )
        code = before.split("\"${wheels[0]}\" <<'CHECK_WHEEL'\n", 1)[1]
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

    def test_single_matrix_for_all_entry_points(self):
        plan = self.step("plan")
        jobs = json.loads(plan["matrix"])["include"]
        self.assertEqual(len(jobs), 10)
        self.assertEqual(len({j["image"] for j in jobs}), 10)
        self.assertEqual(
            {j["target"] for j in jobs},
            {
                f"{chip}-{arch}-cp{314 if chip=='cu132' else 312}"
                for arch in ("amd64", "arm64")
                for chip in ("a2", "a3", "a5", "cu130", "cu132")
            },
        )
        self.assertEqual({j["spec"]["source_sha"] for j in jobs}, {SDK})
        self.assertEqual(
            {j["spec"]["version"] for j in jobs}, {"0.1.0.dev" + DAY + "001+develop"}
        )
        for job in jobs:
            spec = job["spec"]
            self.assertEqual(
                job["runner"].endswith("-arm"), spec["architecture"] == "arm64"
            )
            self.assertEqual(spec["providers"], dict(compiled=["FAKE"], validated=[]))
            if spec["chip"].startswith("A"):
                self.assertIs(spec["kv_client_register_pin"], False)
                self.assertIs(spec["ucm_register_pin"], True)
                self.assertEqual(
                    spec["runtime"],
                    {"A2": "ascend", "A3": "ascend-a3", "A5": "ascend-a5"}[
                        spec["chip"]
                    ],
                )
            else:
                self.assertEqual(spec["runtime"], "cuda")
                self.assertNotIn("ucm_register_pin", spec)
                self.assertNotIn("kv_client_register_pin", spec)
            self.assertRegex(job["image"], "@sha256:[0-9a-f]{64}$")
        for request in ("A2", "A5", "all"):
            self.dispatch(request)
            self.assertEqual(plan, self.step("plan"))
        self.assertEqual(self.writes, [])

    def test_reject_routing_changes(self):
        for override in [
            {"NIGHTLY_TRIGGER": "external"},
            {"GITHUB_REF": "refs/heads/other"},
            {"SLOTS": ""},
        ]:
            with self.assertRaises(SystemExit):
                self.step("plan", **override)
        self.schedule("47 17 * * *")
        with self.assertRaisesRegex(SystemExit, "Unexpected Nightly schedule"):
            self.step("plan")
        self.dispatch("A5")
        for override in [{"ENABLED": "false"}, {"GITHUB_REF": "refs/heads/other"}]:
            with self.assertRaises(SystemExit):
                self.step("plan", **override)
        self.run["display_title"] = "KV Client A5 FAKE / nightly / develop"
        with self.assertRaisesRegex(SystemExit, "target changed"):
            self.step("plan")
        for invalid in ("A3", "A4", "both"):
            self.dispatch(invalid)
            with self.assertRaisesRegex(SystemExit, "Select"):
                self.step("plan")

    def test_business_day_and_sequence(self):
        tag = d.BATCH_TAG + DAY
        self.inventory([dict(tag_name=tag + "-4", draft=True)], [tag + "-3"])
        self.assertEqual(json.loads(self.step("plan")["spec"])["tag"], tag + "-5")
        self.run["created_at"] = "2026-12-28T16:00:00Z"
        self.assertEqual(
            json.loads(self.step("plan")["spec"])["tag"], d.BATCH_TAG + "20261229"
        )
        self.dispatch("A2")
        with self.assertRaisesRegex(SystemExit, "business date changed"):
            self.step("plan")
        self.dispatch("A2", "")
        self.assertEqual(json.loads(self.step("plan")["spec"])["sequence"], 1)

    def test_occupied_unpublished_build_and_exhaustion(self):
        plan = self.step("plan")
        key = self.build(plan)["reservation"].replace("-42-try-", "-40-try-")
        self.rows["actions/runs/40"] = owner_run(40, d.BATCH, "schedule", DAY, SHA)
        self.rows["actions/artifacts?per_page=100"][0]["artifacts"].append(
            dict(
                name="reservation-" + key,
                workflow_run=dict(id=40, head_branch="develop"),
            )
        )
        self.assertEqual(json.loads(self.step("plan")["spec"])["sequence"], 2)
        self.rows["actions/runs/40"]["head_branch"] = "untrusted"
        self.assertEqual(json.loads(self.step("plan")["spec"])["sequence"], 1)
        self.inventory([], [d.BATCH_TAG + DAY + "-999"])
        with self.assertRaisesRegex(SystemExit, "exhausted"):
            self.step("plan")

    def test_legacy_or_invalid_tag_prohibits_mixed_releases(self):
        for bad in (A2, A5, d.BATCH_TAG + DAY + "-1", d.BATCH_TAG + DAY + "-02"):
            self.inventory([dict(tag_name=bad, draft=False)])
            with self.assertRaisesRegex(SystemExit, "Invalid, legacy"):
                self.step("plan")

    def test_preview_and_pr_have_no_public_identity(self):
        for chip, count in [("all", 10), ("A2", 1), ("A5", 1)]:
            self.dispatch(chip, "", target="preview")
            plan = self.step("plan", GITHUB_REF="refs/heads/trial")
            self.assertEqual(len(json.loads(plan["matrix"])["include"]), count)
            row = json.loads(self.build(plan, "2")["spec"])
            self.assertIsNone(row["tag"])
            self.assertIsNone(row["business_date"])
            self.assertTrue(row["version"].endswith(".a2"))
            self.assertEqual(row["build_type"], "preview")
        self.data.pop("inputs")
        pr = dict(
            draft=False,
            base=dict(ref="develop", sha=SHA, repo=dict(full_name=REPO)),
            head=dict(ref="feature", sha=SDK, repo=dict(full_name=REPO)),
        )
        self.data.update(number=7, pull_request=pr)
        self.env.update(
            GITHUB_EVENT_NAME="pull_request", GITHUB_REF="refs/pull/7/merge"
        )
        plan = self.step("plan")
        self.assertEqual(len(json.loads(plan["matrix"])["include"]), 1)
        row = json.loads(self.build(plan)["spec"])
        self.assertEqual(
            (row["chip"], row["pr_mode"], row["source_sha"], row["tag"]),
            ("A2", "merge", SHA, None),
        )
        self.assertNotIn("selector", row)
        pr["changed_files"] = 1
        self.rows["pulls/7"] = pr
        self.rows["pulls/7/files?per_page=100"] = [[dict(filename="docs/note.md")]]
        self.assertEqual(self.step("plan"), {"build": "false"})
        self.rows["pulls/7/files?per_page=100"] = [
            [dict(filename="kv_semantics/src/code.cc")]
        ]
        self.assertEqual(self.step("plan")["build"], "true")
        pr["draft"] = True
        self.assertEqual(self.step("plan"), {"build": "false"})

    def publish_fixture(self, retry_index=None):
        self.plan = self.step("plan")
        self.owner = owner_run(42, d.BATCH, "schedule", DAY, SHA)
        self.published_job = dict(
            name="publish",
            conclusion="success",
            steps=[
                dict(name=JOBS["publish"]["steps"][-1]["name"], conclusion="success")
            ],
        )
        self.rows["actions/runs/42/attempts/1/jobs?per_page=100&page=1"] = dict(
            total_count=1, jobs=[self.published_job]
        )
        self.tag = json.loads(self.plan["spec"])["tag"]
        self.products = []
        self.rows["actions/runs/42/artifacts?per_page=100"] = [
            {"artifacts": self.products}
        ]
        self.rows["git/matching-refs/tags/" + self.tag] = []
        Path("out").mkdir()
        Path("sdk").mkdir()
        Path("sdk/version.ini").write_bytes(b"UCM_VERSION=0.11.0\n")
        for i in range(10):
            attempt = 2 if i == retry_index else 1
            built = self.build(self.plan, str(attempt), i)
            spec = json.loads(built["spec"])
            name = d.targets(spec["version"])[spec["target"]]["filename"]
            binary = spec["target"].encode()
            row = dict(
                spec,
                ucm_version="0.11.0",
                filename=name,
                sha256=digest(binary),
                size=len(binary),
            )
            files = {
                name: binary,
                "SHA256SUMS": f"{digest(binary)}  {name}\n".encode(),
                "wheel-result.json": (
                    json.dumps(row, indent=2, sort_keys=True) + "\n"
                ).encode(),
            }
            for k, v in files.items():
                (Path("out") / k).write_bytes(v)
            seal = self.step("build", 3, SPEC=built["spec"])
            Path("out", name).unlink()
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as f:
                for k, v in files.items():
                    f.writestr(k, v)
            data = buf.getvalue()
            self.products.append(
                dict(
                    name=built["name"] + "-m" + seal["manifest"],
                    expired=False,
                    workflow_run=dict(id=42, head_branch="develop", head_sha=SHA),
                    digest="sha256:" + digest(data),
                    id=100 + i,
                )
            )
            self.rows[f"actions/artifacts/{100+i}/zip"] = data
        if retry_index is not None:
            self.owner["run_attempt"] = 2
            self.env["GITHUB_RUN_ATTEMPT"] = "2"
        return dict(MATRIX=self.plan["matrix"], SPEC=self.plan["spec"])

    def test_one_missing_or_duplicate_or_corrupt_target_never_writes(self):
        args = self.publish_fixture()
        for i in range(10):
            item = self.products.pop(i)
            with self.assertRaisesRegex(SystemExit, "Missing or mismatched"):
                self.step("publish", **args)
            self.products.insert(i, item)
        self.products.append(self.products[0])
        with self.assertRaisesRegex(SystemExit, "duplicate"):
            self.step("publish", **args)
        self.products.pop()
        for change in (
            dict(expired=True),
            dict(digest="other"),
            dict(workflow_run=dict(id=333)),
        ):
            with patch.dict(self.products[-1], change):
                with self.assertRaises(SystemExit):
                    self.step("publish", **args)
        broken = json.loads(args["MATRIX"])
        broken["include"][1]["spec"]["source_sha"] = "0" * 40
        with self.assertRaisesRegex(SystemExit, "mixed"):
            self.step("publish", MATRIX=json.dumps(broken), SPEC=args["SPEC"])
        self.assertEqual(self.writes, [])

    def test_latest_target_attempt_must_produce_its_own_product(self):
        args = self.publish_fixture()
        for i, item in enumerate(self.products.copy()):
            name = item["name"].split("-m", 1)[0].replace("-try-1", "-try-2")
            evidence = dict(item, name="evidence-" + name, id=700 + i)
            reservation = dict(
                item, name="reservation-" + name.replace(SDK, SDK[:12]), id=800 + i
            )
            for extra in ([evidence], [reservation], [evidence, reservation]):
                with self.subTest(target=i, count=len(extra)):
                    self.products.extend(extra)
                    with self.assertRaisesRegex(SystemExit, "attempt 2"):
                        self.step("publish", **args, GITHUB_RUN_ATTEMPT="2")
                    del self.products[-len(extra) :]
        self.assertFalse(self.writes)
        # An actual publish-only retry has no later build reservation.
        self.step("publish", **args, GITHUB_RUN_ATTEMPT="2")
        self.assertEqual(len(self.assets), 11)

    def test_partial_failed_retry_keeps_one_batch_number_for_both_sites(self):
        self.publish_fixture()
        failed = dict(
            self.owner,
            run_attempt=2,
            conclusion="failure",
            run_started_at="2026-12-28T02:00:00Z",
        )
        jobs = [dict(name="build (a5-arm64-cp312)", conclusion="failure")]

        def get(path):
            if "/jobs?" in path:
                return dict(jobs=jobs)
            return dict(artifacts=self.products)

        with self.assertRaisesRegex(d.CheckError, "previous plan"):
            d._run_record(get, failed, DAY, "A5")
        jobs[0].update(
            name="build (a5-arm64-cp312-n1)", run_id=42, run_attempt=2, head_sha=SHA
        )
        for chip in ("A2", "A5"):
            (_, rank), entry = d._run_record(get, failed, DAY, chip)
            self.assertEqual(rank, 1)
            self.assertIsNone(entry["sequence"])
            self.assertIsNone(entry["version"])
            self.assertIsNone(entry["artifact_id"])

        def retry(target, n, aid):
            key = f"reservation-kvclient-nightly-{DAY}-{n}-{SDK[:12]}-{target}-arm64-cp312-42-try-2"
            return dict(self.products[0], name=key, id=aid)

        self.products.append(retry("a5", 1, 810))
        jobs[0]["name"] = "build (a5-arm64-cp312)"
        for chip in ("A2", "A5"):
            _, entry = d._run_record(get, failed, DAY, chip)
            self.assertEqual((entry["sequence"], entry["phase"]), (1, "build"))
            self.assertIsNone(entry["artifact_id"])
        self.products.append(retry("a2", 2, 811))
        with self.assertRaisesRegex(d.CheckError, "Conflicting joint"):
            d._run_record(get, failed, DAY, "A2")

    def test_joint_retry_order_is_independent_of_site_and_api_order(self):
        # 001 failed, 002 was published, a later plan failed, then 001 retried.
        self.env["SLOTS"] = json.dumps({DAY: 1})
        self.step("publish", **self.publish_fixture())
        self.owner.update(
            created_at="2026-12-28T01:00:00Z", run_started_at="2026-12-28T01:01:00Z"
        )
        self.rows["actions/runs/42"] = self.owner
        old = owner_run(41, d.BATCH, "schedule", DAY, SHA)
        old.update(
            created_at="2026-12-28T00:00:00Z",
            run_started_at="2026-12-28T02:00:00Z",
            run_attempt=2,
            conclusion="failure",
        )
        new = owner_run(43, d.BATCH, "workflow_dispatch", DAY, SHA)
        new.update(
            created_at="2026-12-28T01:30:00Z",
            run_started_at="2026-12-28T01:31:00Z",
            conclusion="failure",
        )
        target = "a5-arm64-cp312"
        jobs = [
            dict(
                name=f"build ({target}-n1)",
                run_id=41,
                run_attempt=2,
                head_sha=SHA,
                conclusion="failure",
            )
        ]

        def reservation(attempt, n):
            return dict(
                id=810 + attempt,
                name=f"reservation-kvclient-nightly-{DAY}-{n}-{SDK[:12]}-{target}-41-try-{attempt}",
                workflow_run=dict(id=41, head_branch="develop", head_sha=SHA),
                expired=False,
                created_at=(
                    "2026-12-28T00:03:00Z" if attempt == 1 else "2026-12-28T02:05:00Z"
                ),
            )

        artifacts = {41: [reservation(1, 1)], 42: self.products, 43: []}
        by_run = {
            41: jobs,
            42: [self.published_job],
            43: [dict(name="plan", conclusion="failure")],
        }

        def get(path):
            key = path.split("?")[0].lstrip("/")
            if key == "releases":
                return [self.release]
            if key.endswith("/kvclient-wheel.yml/runs"):
                return dict(workflow_runs=list(rows), total_count=len(rows))
            for kind, data in (("artifacts", artifacts), ("jobs", by_run)):
                if key.endswith("/" + kind):
                    items = data[int(key.split("/")[2])]
                    return {kind: items, "total_count": len(items)}
            return self.rows[key]

        def check(runs, status, expected_id=None):
            nonlocal rows
            for rows in permutations(runs):
                for chip in ("A2", "A5"):
                    with self.subTest(
                        chip=chip, runs=[r["id"] for r in rows], expected=status
                    ):
                        state = d.nightly_status(get, chip=chip, day=DAY)
                        self.assertEqual(state["status"], status, state["reason"])
                        if expected_id:
                            self.assertEqual(
                                state["latest_build"]["run_id"], expected_id
                            )

        rows = ()
        pair = [old, self.owner]
        check(pair, "already_published", 42)
        check(pair + [new], "failed", 43)
        artifacts[41].append(reservation(2, 1))
        check(pair + [new], "failed", 43)
        with patch.dict(new, status="in_progress", conclusion=None):
            check(pair + [new], "in_progress", 43)
        with patch.dict(
            self.owner, run_attempt=2, run_started_at="2026-12-28T16:05:00Z"
        ):
            check(pair + [new], "failed", 43)
        artifacts[41].pop()
        with patch.dict(
            old, run_started_at="2026-12-28T16:00:00Z", conclusion="cancelled"
        ):
            check(pair, "already_published", 42)
        with patch.dict(
            new,
            run_started_at=self.owner["created_at"],
            created_at=self.owner["created_at"],
        ):
            check(pair + [new], "failed", 43)
        with patch.dict(
            new, run_started_at=old["created_at"], created_at=old["created_at"]
        ):
            check(pair + [new], "already_published", 42)
        # A new plan can fail before it reserves any number. A later run is
        # allowed to actually reserve and publish that same planned number.
        with patch.dict(jobs[0], name=f"build ({target}-n2)"):
            for previous in ([], artifacts[41]):
                with patch.dict(artifacts, {41: previous}):
                    with patch.dict(
                        old,
                        run_started_at="2026-12-28T00:50:00Z",
                        conclusion="cancelled",
                    ):
                        check(pair, "already_published", 42)
                    check(pair, "failed", 41)
                    state = d.nightly_status(get, chip="A5", day=DAY)
                    self.assertEqual(state["status"], "failed")
                    self.assertIsNone(state["latest_build"]["sequence"])
        with patch.dict(artifacts, {41: [reservation(1, 3)]}):
            check(pair, "unknown")
        for missing in ("run_id", "run_attempt", "head_sha"):
            incomplete = jobs[0].copy()
            incomplete.pop(missing)
            with patch.dict(by_run, {41: [incomplete]}):
                check(pair, "unknown")
        for mismatch in (
            {"run_id": 42},
            {"run_attempt": 1},
            {"head_sha": "0" * 40},
            {"head_branch": "unexpected"},
            {"name": "build (other-target-n1)"},
        ):
            with patch.dict(jobs[0], mismatch):
                check(pair, "unknown")
        with patch.dict(
            by_run,
            {
                41: jobs
                + [
                    dict(
                        jobs[0], name="build (a2-arm64-cp312-n3)", conclusion="success"
                    )
                ]
            },
        ):
            check(pair, "unknown")
        with patch.dict(jobs[0], name=f"build ({target}-n3)"):
            check(pair, "failed", 41)
            artifacts[41].append(reservation(2, 3))
            check(pair, "failed", 41)
        check(pair, "unknown")

    def test_oversize_and_corrupt_wheel(self):
        args = self.publish_fixture()
        key = "actions/artifacts/100/zip"
        with zipfile.ZipFile(io.BytesIO(self.rows[key])) as f:
            original = {k: f.read(k) for k in f.namelist()}
        for name, body in (
            ("SHA256SUMS", b"x" * 65537),
            ("wheel-result.json", b"{}"),
            (next(iter(original)), b"damaged"),
        ):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                for k, v in original.items():
                    z.writestr(k, body if k == name else v)
            data = buf.getvalue()
            with (
                patch.dict(self.rows, {key: data}),
                patch.dict(self.products[0], digest="sha256:" + digest(data)),
            ):
                with self.assertRaisesRegex(SystemExit, "size|checksum"):
                    self.step("publish", **args)
        self.assertFalse(self.writes)

    def test_legacy_cutover_and_late_publication(self):
        args = self.publish_fixture()
        for prefix in (A2, A5 + "-2"):
            with patch.dict(
                self.rows,
                {"releases?per_page=100": [[dict(draft=False, tag_name=prefix)]]},
            ):
                with self.assertRaisesRegex(SystemExit, "Legacy Nightly"):
                    self.step("publish", **args)
        self.assertEqual(self.writes, [])
        original = self.gh

        def raced_query(args, **kwargs):
            if any(p.endswith("/releases?per_page=100") for p in args):
                nonlocal calls
                calls += 1
                if calls == 2:
                    self.rows["releases?per_page=100"][0].append(
                        dict(tag_name=late, draft=False)
                    )
            return original(args, **kwargs)

        for late, reason in [
            (A5, "Legacy Nightly"),
            (self.tag + "-2", "Another Nightly"),
        ]:
            calls = 0
            with (
                patch.object(self, "gh", raced_query),
                self.assertRaisesRegex(SystemExit, reason),
            ):
                self.step("publish", **args)
            self.assertIs(self.release["draft"], True)
            self.assertFalse(any(method == "PATCH" for method, path in self.writes))
            self.rows["releases?per_page=100"][0].pop()

    def test_superseded_upload_cannot_become_a_successful_skip(self):
        args = self.publish_fixture()
        newer = dict(tag_name=self.tag + "-2", draft=False)
        visible = self.rows["releases?per_page=100"][0]
        for count in (0, 4, 10):
            self.break_at = count
            with self.assertRaises(TimeoutError):
                self.step("publish", **args)
            self.assertEqual(len(self.assets), count)
            visible.append(newer)
            writes = self.writes.copy()
            for automatic in ("true", "false"):
                with self.assertRaisesRegex(SystemExit, "Another Nightly"):
                    self.step(
                        "publish", **args, GITHUB_RUN_ATTEMPT="2", ONCE_DAILY=automatic
                    )
                self.assertEqual(self.writes, writes)
                self.assertTrue(self.release["draft"])
            visible.pop()
        # A retry of an already public run must still verify its own exact URLs.
        self.break_at = None
        self.step("publish", **args)
        visible.append(newer)
        same = self.step("publish", **args, GITHUB_RUN_ATTEMPT="3")
        self.assertEqual(len(json.loads(same["urls"])), 11)
        self.assertNotIn("duplicate", same)
        self.assertNotIn("if", JOBS["publish"]["steps"][-1])

    def test_manual_next_number_can_follow_the_previous_public_batch(self):
        self.dispatch("A2", "")
        self.env["SLOTS"] = json.dumps({DAY: 1})
        args = self.publish_fixture()
        self.assertTrue(self.tag.endswith("-2"))
        self.rows["releases?per_page=100"][0].append(
            dict(tag_name=self.tag[:-2], draft=False)
        )
        self.assertEqual(len(json.loads(self.step("publish", **args)["urls"])), 11)

    def test_partial_upload_retry_and_recovery(self):
        args = self.publish_fixture()
        self.break_at = 4
        with self.assertRaises(TimeoutError):
            self.step("publish", **args)
        self.assertTrue(self.release["draft"])
        self.assertEqual(len(self.assets), 4)
        self.break_at = None
        with patch.dict(self.assets[0], digest="bad"):
            with self.assertRaisesRegex(SystemExit, "conflicting"):
                self.step("publish", **args)
        with patch.dict(
            self.rows,
            {"git/matching-refs/tags/" + self.tag: [dict(ref="refs/tags/" + self.tag)]},
        ):
            with self.assertRaisesRegex(SystemExit, "Tag conflict"):
                self.step("publish", **args)
        self.assertEqual(len(self.assets), 4)
        self.step("publish", **args, GITHUB_RUN_ATTEMPT="2")
        self.assertEqual(len(self.assets), 11)
        self.assertEqual(len(self.writes), 13)
        self.assertIs(self.release["draft"], False)
        self.step("publish", **args, GITHUB_RUN_ATTEMPT="3")
        self.assertEqual(len(self.writes), 13)
        with self.assertRaisesRegex(SystemExit, "Already public"):
            self.build(self.plan, "4")
        with self.assertRaisesRegex(SystemExit, "Already public"):
            self.step("plan", GITHUB_RUN_ATTEMPT="4")

    def test_both_readers_accept_one_complete_public_batch_with_mixed_attempts(self):
        args = self.publish_fixture(retry_index=9)
        self.step("publish", **args)
        manifest = json.loads(self.blobs["release-manifest.json"])
        self.assertEqual(len(manifest["wheels"]), 10)
        self.assertEqual([r["run_attempt"] for r in manifest["wheels"]], [1] * 9 + [2])
        self.rows["actions/runs/42"] = self.owner
        self.rows["actions/runs/42/attempts/2/jobs?per_page=100&page=1"] = dict(
            total_count=1,
            jobs=[
                dict(
                    name="publish",
                    conclusion="success",
                    steps=[
                        dict(
                            name="Read all published assets back without credentials",
                            conclusion="success",
                        )
                    ],
                )
            ],
        )

        def get(path):
            if "/artifacts?" in path:
                return dict(total_count=len(self.products), artifacts=self.products)
            if "/jobs?" in path:
                return self.rows["actions/runs/42/attempts/2/jobs?per_page=100&page=1"]
            return self.rows[path[1:]]

        for machine in ("A2", "A5"):
            receipt, owner = d.public_status(
                get, [self.release], DAY, machine, details=True
            )
            _, record = d._run_record(get, owner, DAY, machine)
            bound = d._bind_public(record, receipt)
            self.assertEqual(
                bound["release_sha256"], digest(self.blobs["release-manifest.json"])
            )
            self.assertEqual(len(bound["products"]), 10)
            self.assertEqual(
                bound["wheel_sha256"],
                digest((machine.lower() + "-arm64-cp312").encode()),
            )
        self.products.pop(3)
        with self.assertRaises(d.CheckError):
            d._run_record(get, self.owner, DAY, "A5")

    def test_verified_owner_needs_readback_and_one_release_format(self):
        self.step("publish", **self.publish_fixture())
        self.rows["actions/runs/42"] = self.owner

        def get(path):
            if "/artifacts?" in path:
                return dict(artifacts=self.products)
            return self.rows[path[1:]]

        for chip, legacy in (("A2", A5), ("A5", A2)):
            other = dict(draft=False, tag_name=legacy + "-2")
            for rows in ([other, self.release], [self.release, other]):
                with self.assertRaisesRegex(d.CheckError, "Mixed"):
                    d.public_status(get, rows, DAY, chip, details=True)
            self.assertIsNotNone(
                d.public_status(get, [self.release, dict(other, draft=True)], DAY, chip)
            )
            key = "actions/runs/42/attempts/1/jobs?per_page=100&page=1"
            for jobs in (
                [],
                [dict(name="publish", conclusion="failure"), self.published_job],
                [self.published_job, self.published_job],
                [dict(name="publish", conclusion="success", steps=[])],
                [
                    dict(name="plan", conclusion="success"),
                    dict(name="build", conclusion="skipped"),
                    dict(name="publish", conclusion="skipped"),
                ],
            ):
                with patch.dict(self.rows, {key: dict(jobs=jobs)}):
                    with self.assertRaises(d.CheckError):
                        d.public_status(get, [self.release], DAY, chip)
                    with self.assertRaises(d.CheckError):
                        d._run_record(get, self.owner, DAY, chip)

    def test_duplicate_and_new_manual_version(self):
        args = self.publish_fixture()
        self.step("publish", **args)
        self.rows["actions/runs/42"] = self.owner
        self.rows["actions/runs/43"] = self.run
        self.env["GITHUB_RUN_ID"] = "43"
        self.inventory([self.release])
        self.assertEqual(self.step("plan"), {"build": "false"})
        for site in ("A2", "A5"):
            self.dispatch(site)
            self.assertEqual(self.step("plan"), {"build": "false"})
        with self.assertRaisesRegex(SystemExit, "helper digest"):
            self.step("plan", KVCLIENT_GUARD_SHA256="bad")
        with patch.dict(self.owner, conclusion="failure"):
            with self.assertRaisesRegex(SystemExit, "failed validation"):
                self.step("plan")
        self.dispatch("A5", "")
        self.assertEqual(json.loads(self.step("plan")["spec"])["tag"], self.tag + "-2")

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
        args = self.publish_fixture()
        blobs = self.blobs
        urls = self.step("publish", **args)["urls"]
        params = dict(URLS=urls, TAG=self.tag, PATH="offline")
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
            self.assertEqual(len(tried), 12)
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
            patch.dict(blobs, {"release-manifest.json": b"corrupt"}),
            patch.object(self, "gh", side_effect=read),
            self.assertRaisesRegex(SystemExit, "differs"),
        ):
            self.step("publish", 1, **params)


if __name__ == "__main__":
    unittest.main()
