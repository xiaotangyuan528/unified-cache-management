"""Offline release and dispatcher regressions. These tests never dispatch a job."""

import contextlib
import hashlib
import io
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_nightly as d
import kv_contract as c
import readback

CONTROL = Path(__file__).resolve().parent
WORKFLOW = CONTROL.parents[1] / c.FLOW


@lru_cache(maxsize=1)
def workflow():
    """The runner ships yq. Offline development can use PyYAML without yq."""
    try:
        import yaml
    except ImportError:
        return json.loads(
            subprocess.check_output(["yq", "-o=json", ".", str(WORKFLOW)])
        )
    return yaml.load(WORKFLOW.read_bytes(), Loader=yaml.BaseLoader)


def step(job, key):
    (item,) = (s for s in workflow()["jobs"][job]["steps"] if s.get("id") == key)
    return item


def expression(body):
    return "$" + "{{ " + body + " }}"


class WorkflowTests(unittest.TestCase):
    """Check actual Actions bindings, not strings found in comments."""

    def test_external_entry_and_queue(self):
        data = workflow()
        self.assertEqual(data["on"]["schedule"], [{"cron": "0 18 * * *"}])
        inputs = data["on"]["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["chip"]["options"], ["A2", "A5"])
        self.assertEqual(inputs["target"]["default"], "preview")
        self.assertEqual(inputs["daily_date"]["default"], "")
        self.assertEqual(data["env"]["KVCLIENT_DISPATCH_API"], "1")
        self.assertEqual(
            data["env"]["KVCLIENT_SIZING_CLI"], "ucm/store/asu/kv_ns_size_tool"
        )
        self.assertIn(".github/kvclient/**", data["on"]["push"]["paths"])
        # Changing an in-flight title breaks detection in the installed A5 dispatcher.
        title = data["run-name"]
        self.assertTrue(title.startswith("KV Client "))
        self.assertIn(" FAKE / ", title)
        self.assertIn("'external' && 'cron-disabled'", title)
        self.assertIn("inputs.target || github.event_name", title)
        self.assertTrue(title.endswith(" / " + expression("github.ref_name")))
        chip = "(github.event_name == 'schedule' && vars.KVCLIENT_NIGHTLY_CHIP) || inputs.chip || 'A2'"
        queue = data["concurrency"]
        self.assertEqual(str(queue["cancel-in-progress"]).lower(), "false")
        self.assertEqual(
            queue["group"],
            "kvclient-wheel-"
            + expression(
                "((github.event_name == 'schedule' && vars.KVCLIENT_NIGHTLY_TRIGGER != 'external') || "
                "(github.event_name == 'workflow_dispatch' && inputs.target == 'nightly')) "
                "&& format('nightly-{0}', " + chip + ") || github.run_id"
            ),
        )
        self.assertIn("vars.KVCLIENT_NIGHTLY_CHIP", title)
        self.assertEqual(
            step("plan", "recover")["env"]["REQUESTED_CHIP"], expression(chip)
        )
        self.assertEqual(
            step("plan", "resolve")["env"]["SCHEDULE_CHIP"],
            expression(
                "github.event_name == 'schedule' && vars.KVCLIENT_NIGHTLY_CHIP || 'A2'"
            ),
        )

    def test_untrusted_build_and_gate(self):
        jobs = workflow()["jobs"]
        for job in ("plan", "build"):
            self.assertNotIn("write", jobs[job]["permissions"].values())
        for job in ("plan", "build", "publish"):
            first = jobs[job]["steps"][0]["with"]
            self.assertEqual(first["ref"], expression("github.workflow_sha"))
            self.assertEqual(first["path"], "control")
            self.assertEqual(str(first["persist-credentials"]).lower(), "false")
        build = jobs["build"]
        self.assertEqual(
            build["if"],
            expression(
                "!cancelled() && needs.plan.result == 'success' && needs.plan.outputs.build == 'true'"
            ),
        )
        self.assertEqual(build["runs-on"], "ubuntu-24.04-arm")
        (sdk,) = (
            s["with"] for s in build["steps"] if s.get("with", {}).get("path") == "sdk"
        )
        self.assertEqual(
            sdk["ref"], expression("fromJSON(needs.plan.outputs.spec).source_sha")
        )
        commands = [
            s["run"].strip() for s in build["steps"] if "runner.sh" in s.get("run", "")
        ]
        self.assertEqual(
            commands,
            [
                "bash control/.github/kvclient/runner.sh " + p
                for p in ("prepare", "build", "verify")
            ],
        )
        native = (CONTROL / "build.sh").read_text(encoding="utf8")
        self.assertEqual(
            len(re.findall(r"(?m)^(?:if ! )?python3\.12 -m build\b", native)), 1
        )
        self.assertIn("UCM_MAJOR_VERSION=1 BUILD_UCM_ASU=1", native)
        self.assertIn(
            'list(REMOVE_ITEM defs "ASCEND_SUPPORTS_REGISTER_PIN=1")',
            [line.strip() for line in native.splitlines()],
        )
        runner = (
            (CONTROL / "runner.sh").read_text(encoding="utf8").split("verify)\n", 1)[1]
        )
        self.assertIn('"$py" -I /control/verify_install.py', runner.splitlines())
        self.assertIn('"$py" -I -m pip check', runner.splitlines())
        expected = {
            "artifact": "upload.outputs.artifact-id",
            "digest": "upload.outputs.artifact-digest",
            "manifest": "seal.outputs.manifest",
            "spec": "identity.outputs.spec",
            "slot": "identity.outputs.slot",
            "built_attempt": "identity.outputs.built_attempt",
        }
        for key, output in expected.items():
            self.assertEqual(build["outputs"][key], expression("steps." + output))
        paths = [
            s["with"].get("path", "").splitlines()
            for s in build["steps"]
            if "upload-artifact@" in s.get("uses", "")
        ]
        self.assertTrue(any("audit/native-files.json" in p for p in paths))
        self.assertIn(["out/"], paths)
        gate = jobs["gate"]
        self.assertEqual(gate["name"], "KV Client ARM64 package check")
        self.assertEqual(gate["permissions"], {})
        self.assertEqual(gate["needs"], ["plan", "build"])
        self.assertEqual(
            re.findall(r"(?m)^\s*(\S+)\) (?:echo|exit)", gate["steps"][0]["run"]),
            ["true/success|false/skipped", "*"],
        )
        self.assertIn("*) exit 1", gate["steps"][0]["run"])

    def test_retry_keeps_the_original_attempt_and_anonymous_downloads(self):
        jobs = workflow()["jobs"]
        pub = jobs["publish"]
        self.assertIn("vars.KVCLIENT_NIGHTLY_PUBLISH == 'true'", pub["if"])
        self.assertIn("github.event.repository.default_branch", pub["if"])
        self.assertIn("needs.build.result == 'success'", pub["if"])
        env = step("publish", "publish")["env"]
        for key in ("SLOT", "BUILT_ATTEMPT", "SPEC", "ARTIFACT", "DIGEST", "MANIFEST"):
            self.assertEqual(env[key], expression("needs.build.outputs." + key.lower()))
        self.assertEqual(
            env["ONCE_DAILY"],
            expression("github.event_name == 'schedule' || inputs.daily_date != ''"),
        )
        recovery = step("plan", "recover")
        for action in (recovery, step("publish", "publish")):
            self.assertEqual(
                action["run"].strip(),
                "python3 -I -B control/.github/kvclient/publish.py",
            )
        self.assertEqual(recovery["env"]["RECHECK_ONLY"], "1")
        self.assertEqual(
            recovery["if"],
            "needs.inventory.result == 'success' && github.run_attempt != '1'",
        )
        self.assertIn("steps.recover.outputs.tag == ''", step("plan", "resolve")["if"])
        for job, source, condition in [
            ("publish", "publish", "steps.publish.outputs.duplicate != 'true'"),
            ("plan", "recover", "steps.recover.outputs.tag != ''"),
        ]:
            (check,) = (
                s for s in jobs[job]["steps"] if "readback.py" in s.get("run", "")
            )
            self.assertEqual(check["if"], condition)
            self.assertEqual(set(check["env"]), {"URLS", "TAG"})
            self.assertEqual(
                check["env"]["URLS"], expression("steps." + source + ".outputs.urls")
            )


class NightlyTests(unittest.TestCase):
    def setUp(self):
        keys = ("KVCLIENT_BASE_VERSION", "CANN_IMAGE", "KVCLIENT_CONTRACT_SHA256")
        # Local runs must need no deployment environment, credentials or network.
        workflow = (Path(__file__).resolve().parents[2] / c.FLOW).read_text(
            encoding="utf8"
        )
        values = {}
        for key in keys:
            (value,) = re.findall(r"^  " + key + r": ([^\n]+)$", workflow, re.M)
            values[key] = value.strip().strip("'")
            self.assertEqual(os.environ.get(key, values[key]), values[key])
        values.update(
            GITHUB_REPOSITORY=c.FORK,
            WORKFLOW_SHA="a" * 40,
            GITHUB_SHA="a" * 40,
            GITHUB_RUN_ID="470",
            GITHUB_RUN_ATTEMPT="3",
            GITHUB_REF="refs/heads/develop",
            GITHUB_EVENT_NAME="workflow_dispatch",
            REQUESTED_CHIP="A5",
        )
        patcher = patch.dict(os.environ, values, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.policy = c.profile()

    def execute_plan(self, event, data, responses, **extra):
        def api(args):
            self.assertEqual(args[:2], ["gh", "api"])
            self.assertFalse({"POST", "PUT", "DELETE", "PATCH"}.intersection(args))
            return json.dumps(responses[args[2]]).encode()

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            info, out = path / "input", path / "output"
            data.update(repository={"default_branch": "develop"})
            info.write_text(json.dumps(data), encoding="utf8")
            with (
                patch.dict(
                    os.environ,
                    dict(
                        GITHUB_EVENT_NAME=event,
                        GITHUB_EVENT_PATH=str(info),
                        GITHUB_OUTPUT=str(out),
                        GITHUB_RUN_ATTEMPT="1",
                        **extra,
                    ),
                ),
                patch.object(subprocess, "check_output", api),
                patch.object(sys, "path", sys.path[:]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                runpy.run_path(str(CONTROL / "plan.py"), run_name="__main__")
            result = dict(
                line.split("=", 1)
                for line in out.read_text(encoding="utf8").splitlines()
            )
            self.assertEqual(result["build"], "true")
            return json.loads(result["spec"])

    def test_real_control_paths_and_pr_merge(self):
        # Both adding and forgetting a file break the isolated branch contract.
        files = [c.FLOW] + [
            p.relative_to(CONTROL.parents[1]).as_posix()
            for p in CONTROL.iterdir()
            if p.is_file()
        ]
        sha = "b" * 40
        base = "1e3097aa2f336dd981ebce64b999337cc889b1ce"
        prefix = "repos/" + c.FORK
        delta = dict(
            merge_base_commit={"sha": base},
            files=[dict(filename=f, status="added") for f in files],
        )
        responses = {prefix + "/compare/" + base + "..." + sha: delta}
        self.assertEqual(
            self.execute_plan("push", {}, responses, GITHUB_SHA=sha)["source_sha"], base
        )
        delta["files"].append(dict(filename="setup.py", status="modified"))
        with self.assertRaisesRegex(SystemExit, "Unexpected fork delta"):
            self.execute_plan("push", {}, responses, GITHUB_SHA=sha)
        pr = dict(
            base=dict(sha="f" * 40, ref="develop", repo=dict(full_name=c.FORK)),
            head=dict(sha="d" * 40, ref="topic", repo=dict(full_name="someone/fork")),
            changed_files=1,
            draft=False,
        )
        responses = {
            prefix + "/pulls/1": pr,
            prefix
            + "/pulls/1/files?per_page=100": [
                [dict(filename=".github/kvclient/build.sh")]
            ],
        }
        plan = self.execute_plan(
            "pull_request",
            dict(number=1, pull_request=pr),
            responses,
            GITHUB_REF="refs/pull/1/merge",
            GITHUB_SHA=sha,
        )
        self.assertEqual(
            (plan["chip"], plan["source_sha"], plan["pr_mode"]), ("A2", sha, "merge")
        )

    def test_preview_target_registration(self):
        ref = "repos/" + c.UPSTREAM + "/branches/develop"
        for chip in ("A2", "A5"):
            plan = self.execute_plan(
                "workflow_dispatch",
                dict(inputs=dict(chip=chip, target="preview")),
                {ref: dict(commit={"sha": "c" * 40})},
            )
            self.assertEqual(plan["chip"], chip)
            self.assertIsNone(plan["tag"])
            self.assertEqual(plan["providers"], {"compiled": ["FAKE"], "validated": []})
            if chip == "A5":
                self.assertIs(plan["kv_client_register_pin"], False)
                self.assertIs(plan["ucm_register_pin"], True)
            else:
                self.assertNotIn("kv_client_register_pin", plan)
                self.assertNotIn("ucm_register_pin", plan)

    def test_retry_owner_and_chip_are_independent(self):
        def release(chip, seq, run):
            return dict(
                draft=False,
                tag_name=c.public_id(chip, "20261225", seq)[0],
                body=f"Run: {d.WEB}/actions/runs/{run}\r\n",
            )

        first = release("A5", 1, 470)
        next_release = release("A5", 2, 471)
        other = {"draft": False, "tag_name": "kvclient-nightly/develop-20261225"}
        pick = lambda rows: c.previous_release(rows, "20261225", "A5", 470)
        for rows in [[first, next_release, other], [other, next_release, first]]:
            self.assertEqual(pick(rows), first)
        self.assertIsNone(pick([next_release, other]))
        for invalid in [
            dict(first, body=""),
            release("A2", 1, 470),
            release("A5", 3, 470),
        ]:
            with self.assertRaises(SystemExit):
                pick([invalid, first])

    def test_installed_dispatcher_still_recognizes_the_workflow(self):
        # The site runs a digest-pinned copy of the historical dispatcher. Its
        # three real feature markers must coexist with the new API marker.
        text = (Path(__file__).resolve().parents[2] / c.FLOW).read_text(encoding="utf8")
        for keyword in (
            "daily_date:",
            "KVCLIENT_NIGHTLY_TRIGGER",
            "kv_ns_size_tool",
            "KVCLIENT_DISPATCH_API: '1'",
            "KVCLIENT_SIZING_CLI: ucm/store/asu/kv_ns_size_tool",
        ):
            self.assertIn(keyword, text)
        self.assertIn(".github/kvclient/**", text)
        self.assertEqual(d.FILE, c.FLOW)
        self.assertEqual(d.REF, "develop")
        self.assertEqual(d.REPO, c.FORK)

    def plan(self, chip):
        return dict(
            schema_version=2,
            distribution=c.NAME,
            version=None,
            tag=None,
            sequence=None,
            business_date="20261225",
            source_repository=c.UPSTREAM,
            source_branch="develop",
            source_sha="d" * 40,
            workflow_repository=c.FORK,
            workflow_file=c.FLOW,
            workflow_sha="a" * 40,
            run_id=470,
            run_attempt=1,
            platform="linux_aarch64",
            runtime="ascend",
            build_type="nightly",
            python_abi="cp312",
            backend="FAKE",
            providers={"compiled": ["FAKE"], "validated": []},
            **{
                k: v
                for k, v in self.policy["targets"][chip.lower()].items()
                if k != "variant"
            },
        )

    def test_public_identity_and_publish_only_retry(self):
        for chip, suffix in (("A5", ".a5"), ("A2", "")):
            os.environ["REQUESTED_CHIP"] = chip
            p = self.plan(chip)
            c.check_spec(p, "plan")
            for n in (1, 2, 10, 999):
                tag, version = c.public_id(chip, "20261225", n)
                self.assertEqual(version, f"0.1.0.dev20261225{n:03d}+develop" + suffix)
                s = dict(p, tag=tag, version=version, sequence=n, run_attempt=2)
                c.check_spec(s, "publish", original=p, attempt=2, issued=n)
                with self.assertRaises(SystemExit):
                    c.check_spec(s, "seal", original=p, attempt=2, issued=n)
                with self.assertRaises(SystemExit):
                    c.check_spec(s, "publish", original=p, attempt=3, issued=n)
                with self.assertRaises(SystemExit):
                    c.check_spec(s, "publish", original=p, attempt=2, issued=n + 1)
        for bad in (0, 1000, True, "5"):
            with self.assertRaises(SystemExit):
                c.public_id("A5", "20261225", bad)

    def test_consumer_drift_blocked(self):
        for chip in ("A2", "A5"):
            p = self.plan(chip)
            tag, v = c.public_id(chip, "20261225", 1)
            s = dict(p, tag=tag, version=v, sequence=1, run_attempt=3)
            c.check_spec(s, "seal", original=p, attempt=3, issued=1)
            for k, val in dict(
                schema_version=3,
                chip="A3",
                source_sha="b" * 40,
                workflow_sha="e" * 40,
                workflow_file="other.yml",
                python_abi="cp311",
                builder_digest="sha256:" + "2" * 64,
                runtime_digest="sha256:" + "3" * 64,
                version=v + ".extra",
                backend="ASU",
                cann="9.2.1",
                run_attempt=True,
                run_id=900,
                ucm_register_pin=0,
                kv_client_register_pin=True,
                providers={"compiled": ["FAKE"], "validated": ["FAKE"]},
            ).items():
                with self.subTest(chip=chip, k=k), self.assertRaises(SystemExit):
                    c.check_spec(
                        dict(s, **{k: val}), "seal", original=p, attempt=3, issued=1
                    )
        with self.assertRaises(SystemExit):
            c.checked_json('{"chip":"A2","chip":"A5"}')

    def test_policy_change_requires_approval(self):
        for field, bad in (
            ("KVCLIENT_BASE_VERSION", "0.2.0"),
            ("KVCLIENT_CONTRACT_SHA256", "b" * 64),
            ("CANN_IMAGE", "other/repo@sha256:" + "b" * 64),
        ):
            with patch.dict(os.environ, {field: bad}), self.assertRaises(SystemExit):
                c.profile()

    def test_recheck_the_current_window_on_publication(self):
        tag, _ = c.public_id("A5", "20261225", 1)

        def row(s):
            return dict(tag_name=s, draft=False)

        other = [
            row(tag.replace("a5-", "") + "-1"),
            row(tag[:-1] + "6-01"),
            dict(row(tag + "-1"), draft=True),
        ]
        for bad in ("-0", "-1", "-01", "-1000", "-extra", ""):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                c.public_tags(other + [row(tag), row(tag + bad)], "A5", "20261225")
        valid = [tag, tag + "-2", tag + "-10", tag + "-999"]
        self.assertEqual(
            c.public_tags(other + list(map(row, valid)), "A5", "20261225"), set(valid)
        )

    def test_build_retry_reserves_a_slot_only_for_the_unpublished_target(self):
        def record(chip, n, prefix=""):
            return {
                "name": f"{prefix}kvclient-nightly-20261225-{n}-dddddddddddd-{chip}-arm64-cp312-470-try-1",
                "workflow_run": dict(id=470, head_branch="develop"),
            }

        pages = [
            {"artifacts": [record("a5", 1), record("a2", 89)]},
            {"artifacts": [record("a5", 9, "reservation-")]},
        ]
        published = []
        run = dict(
            event="schedule",
            path=c.FLOW,
            head_branch="develop",
            head_repository=dict(full_name=c.FORK),
        )

        def reply(args):
            self.assertEqual(args[:2], ["gh", "api"])
            return json.dumps(
                {
                    "actions/artifacts?per_page=100": pages,
                    "actions/runs/470": run,
                    "releases?per_page=100": [published],
                }[args[-1].split(c.FORK + "/")[1]]
            ).encode()

        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            env = dict(
                SPEC=json.dumps(self.plan("A5")),
                ARTIFACT_NAME="kvclient-nightly-dddddddddddd-a5-arm64-cp312-470",
                DEFAULT_BRANCH="develop",
                OCCUPIED="2",
                GITHUB_OUTPUT="out",
                GITHUB_ENV="env",
            )
            with (
                patch.dict(os.environ, env),
                patch.object(sys, "path", sys.path[:]),
                patch.object(subprocess, "check_output", reply),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                runpy.run_path(str(CONTROL / "identity.py"))
                saved = json.loads(Path("reservation.json").read_bytes())
                self.assertEqual((saved["sequence"], saved["run_attempt"]), (10, 3))
                self.assertIn(
                    "name=kvclient-nightly-20261225-10-dddddddddddd-a5-arm64-cp312-470-try-3",
                    Path("out").read_text().splitlines(),
                )
                published.append(
                    dict(draft=False, tag_name="kvclient-nightly/a5-develop-20261225")
                )
                with self.assertRaisesRegex(SystemExit, "Already published"):
                    runpy.run_path(str(CONTROL / "identity.py"))

    def test_recovery_is_read_only_and_keeps_the_built_attempt(self):
        """No dispatch, upload, edit or binary execution. All API responses are local."""
        tag, version = c.public_id("A5", "20261225", 1)
        original = self.plan("A5")
        spec = dict(original, tag=tag, version=version, sequence=1)
        name = c.wheel_filename(version)

        def sha(data):
            return hashlib.sha256(data).hexdigest()

        wheel = b"fixture"
        h = sha(wheel)
        row = dict(spec, filename=name, sha256=h, ucm_version="0.10.0")
        files = {
            name: wheel,
            "wheel-result.json": json.dumps(row).encode(),
            "SHA256SUMS": f"{h}  {name}\n".encode(),
        }
        manifest = sha(files["wheel-result.json"])
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as bundle:
            for path, data in files.items():
                bundle.writestr(path, data)
        digest = "sha256:" + sha(archive.getvalue())
        repo = {"full_name": c.FORK}
        ref = spec["workflow_sha"]
        run = dict(
            id=470,
            run_attempt=3,
            path=c.FLOW,
            head_sha=ref,
            head_branch="develop",
            repository=repo,
            head_repository=repo,
            event="workflow_dispatch",
            created_at="2026-12-24T18:00:00Z",
        )
        release = dict(
            id=16,
            tag_name=tag,
            draft=False,
            prerelease=True,
            target_commitish=ref,
            html_url=f"{d.WEB}/releases/tag/{tag}",
            body=(
                f"Source: https://github.com/{c.UPSTREAM}/commit/{spec['source_sha']}\n"
                f"Workflow: {ref}\nRun: {d.WEB}/actions/runs/470\n"
                "A5 functional target: generic ascend, UCM PIN on, KV Client PIN off. Build/load checks used CANN 9.1.0 / 910B.\n"
                "ARM64 installation & loading passed. Device validation not performed.\n"
                f"Artifact: 15\nManifest SHA256: {manifest}\nWheel SHA256: {h}"
            ),
        )
        items = [
            dict(
                name=path,
                id=i,
                state="uploaded",
                size=len(body),
                digest="sha256:" + sha(body),
                browser_download_url=f"{d.WEB}/releases/download/{tag}/{path.replace('+','%2B')}",
            )
            for i, (path, body) in enumerate(files.items(), 1)
        ]
        artifact = dict(
            id=15,
            workflow_run=dict(id=470, head_sha=ref),
            expired=False,
            digest=digest,
            name=f"kvclient-nightly-20261225-1-{spec['source_sha'][:12]}-a5-arm64-cp312-470-try-1",
        )
        newer = dict(
            release,
            tag_name=tag + "-2",
            body=release["body"].replace("runs/470", "runs/471"),
        )
        pages = [[newer], [release]]
        routes = {
            "actions/runs/470": run,
            "actions/runs/470/artifacts?per_page=100": [{"artifacts": [artifact]}],
            "actions/artifacts/15": artifact,
            "actions/artifacts/15/zip": archive.getvalue(),
            "releases?per_page=100": pages,
            "releases/16": release,
            "releases/16/assets?per_page=100": [items],
            "git/ref/tags/"
            + tag: dict(ref="refs/tags/" + tag, object=dict(type="commit", sha=ref)),
        }

        def respond(args, *, input):
            self.assertEqual(args[:4], ["gh", "api", "-X", "GET"])
            self.assertIsNone(input)
            data = routes[args[4].removeprefix("repos/" + c.FORK + "/")]
            return data if isinstance(data, bytes) else json.dumps(data).encode()

        def execute(restore):
            extras = (
                {"RECHECK_ONLY": "1"}
                if restore
                else dict(
                    INITIAL_PLAN=json.dumps(original),
                    SPEC=json.dumps(spec),
                    ARTIFACT="15",
                    SLOT="1",
                    DIGEST=digest,
                    MANIFEST=manifest,
                    BUILT_ATTEMPT="1",
                    ONCE_DAILY="true",
                )
            )
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "out"
                with (
                    patch.dict(os.environ, dict(extras, GITHUB_OUTPUT=str(out))),
                    patch.object(sys, "path", sys.path[:]),
                    patch.object(subprocess, "check_output", respond),
                    patch(
                        "http.client.HTTPSConnection",
                        side_effect=AssertionError("unexpected upload"),
                    ),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    try:
                        runpy.run_path(str(CONTROL / "publish.py"), run_name="__main__")
                    except SystemExit as ex:
                        if ex.code != 0:
                            raise
                return (
                    dict(line.split("=", 1) for line in out.read_text().splitlines())
                    if out.exists()
                    else {}
                )

        for restore in (False, True):
            output = execute(restore)
            self.assertEqual(output["tag"], tag)
            self.assertEqual(set(json.loads(output["urls"])), set(files))
            with (
                patch.dict(items[0], digest="sha256:" + "0" * 64),
                self.assertRaises(SystemExit),
            ):
                execute(restore)
            with patch.dict(artifact, expired=True), self.assertRaises(SystemExit):
                execute(restore)
            with (
                patch.dict(routes, {"actions/artifacts/15/zip": b"changed"}),
                self.assertRaises(SystemExit),
            ):
                execute(restore)
        changed = dict(release, body=release["body"].replace("runs/470", "runs/492"))
        with (
            patch.dict(routes, {"releases?per_page=100": [[changed]]}),
            self.assertRaisesRegex(SystemExit, "reservation"),
        ):
            execute(True)
        with patch.dict(routes, {"releases?per_page=100": [[newer]]}):
            self.assertEqual(execute(True), {})
            self.assertEqual(execute(False), {"duplicate": "true"})
        with (
            patch.dict(artifact, digest="sha256:" + "0" * 64),
            self.assertRaises(SystemExit),
        ):
            execute(True)
        with patch.dict(os.environ, REQUESTED_CHIP="A2"), self.assertRaises(SystemExit):
            execute(True)

    def test_limits_and_strict_types(self):
        sizes = {
            "wheel-result.json": 65536,
            "SHA256SUMS": 42,
            "test.whl": 128 * 1024**2,
        }
        c.delivery_limits("test.whl", sizes)
        for bad in [
            dict(sizes, extra=1),
            dict(sizes, SHA256SUMS=0),
            dict(sizes, SHA256SUMS=65537),
            {"test.whl": 42},
        ]:
            with self.assertRaises(SystemExit):
                c.delivery_limits("test.whl", bad)
        for actual, expected in [(1, True), (False, 0), ("0", 0), (1.0, 1)]:
            with self.assertRaises(SystemExit):
                c.check_fields({"a": actual}, {"a": expected})

    def test_metadata_and_native_root(self):
        spec = {"version": "0.1.0"}
        info = c.NAME.replace("-", "_") + "-0.1.0.dist-info/"
        data = {
            "ucm/__init__.py": b"",
            "ucm/shared/metrics/libmetrics.so": b"lib",
            info + "METADATA": f"Name: {c.NAME}\nVersion: 0.1.0\n".encode(),
            info + "WHEEL": b"Tag: cp312-cp312-linux_aarch64\nRoot-Is-Purelib: false\n",
            info + "RECORD": b"",
        }

        def layout(fields):
            blob = io.BytesIO()
            with zipfile.ZipFile(blob, "w") as z:
                for name, body in fields.items():
                    z.writestr(name, body)
            c.check_layout(blob, spec)

        layout(data)
        for field, extra in (
            (info + "METADATA", b"name: other\n"),
            (info + "METADATA", b"version: 1\n"),
            (info + "WHEEL", b"tag: cp311-cp311-linux_aarch64\n"),
            (info + "WHEEL", b"Root-Is-Purelib: true\n"),
            ("lib.so", b"placeholder"),
            ("other/lib.so.2", b"\x7fELF"),
        ):
            with self.subTest(field=field, extra=extra), self.assertRaises(SystemExit):
                layout({**data, field: data.get(field, b"") + extra})

    def test_anonymous_readback_isolated_file(self):
        tag, _ = c.public_id("A5", "20261225", 1)
        name = "wheel-result.json"
        url = f"{d.WEB}/releases/download/{tag}/{name}"
        os.environ.update(PATH="/test", TAG=tag, GH_TOKEN="must-not-be-forwarded")
        saved = []

        def download(args, *, env):
            self.assertEqual(env, {"PATH": "/test"})
            self.assertEqual(args[-1], url)
            saved.append(Path(args[args.index("--output") + 1]))
            saved[-1].write_bytes(b"done")

        with (
            patch.object(readback.subprocess, "check_output", side_effect=download),
            patch("builtins.print"),
        ):
            readback.verify(name, url, hashlib.sha256(b"done").hexdigest())
            for link in (url, url + "?other"):
                with self.assertRaises(SystemExit):
                    readback.verify(name, link, "0" * 64)
        self.assertEqual(len(saved), 2)
        self.assertFalse(any(p.exists() for p in saved))

    def test_inactive_cron_does_not_suppress_a_dispatch(self):
        start = datetime(2026, 12, 25, tzinfo=d.BEIJING)
        for label, busy in (
            ("cron-disabled", False),
            ("schedule", True),
            ("nightly", True),
        ):

            def api(path):
                if path.startswith("/releases?"):
                    return []
                return {
                    "workflow_runs": [
                        dict(
                            id=31,
                            head_branch=d.REF,
                            event=(
                                "workflow_dispatch"
                                if label == "nightly"
                                else "schedule"
                            ),
                            status="queued",
                            display_title=f"KV Client A5 FAKE / {label} / develop",
                        )
                    ]
                }

            self.assertEqual(bool(d.covered(api, start, "20261225")), busy)


if __name__ == "__main__":
    unittest.main()
