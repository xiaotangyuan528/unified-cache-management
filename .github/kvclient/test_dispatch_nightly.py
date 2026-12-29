"""Offline tests. No GitHub requests, credentials or repository settings are needed."""

import base64
import io
import json
import os
import sys
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from itertools import permutations
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_nightly as d  # noqa: E402


def owner_run(rid, chip, event, day, sha):
    target = "nightly" if event == "workflow_dispatch" else "schedule"
    return dict(
        id=rid,
        run_attempt=1,
        path=d.FILE,
        head_branch=d.REF,
        head_sha=sha,
        event=event,
        display_title=f"KV Client {chip} FAKE / {target} / develop",
        status="completed",
        conclusion="success",
        created_at=f"{day[:4]}-{day[4:6]}-{day[6:]}T01:00:00Z",
        head_repository={"full_name": d.REPO},
        repository={"full_name": d.REPO},
    )


def public_fixture(chip, n, day, sha):
    """A completed release, its original workflow and a lightweight tag."""
    stem = "a5-develop" if chip == "A5" else "develop"
    suffix = ".a5" if chip == "A5" else ""
    version = f"0.1.0.dev{day}{n:03d}+develop{suffix}"
    tag = f"kvclient-nightly/{stem}-{day}" + (f"-{n}" if n > 1 else "")
    names = (
        "wheel-result.json",
        "SHA256SUMS",
        f"uc_manager_kvclient_fake-{version}-cp312-cp312-linux_aarch64.whl",
    )
    release = dict(
        id=100 + n,
        tag_name=tag,
        draft=False,
        prerelease=True,
        target_commitish=sha,
        body=(
            f"Workflow: {sha}\r\nRun: {d.WEB}/actions/runs/{n}\r\n"
            f"Source: https://github.com/ModelEngine-Group/unified-cache-management/commit/{'b' * 40}\n"
            f"Artifact: {1000+n}\nManifest SHA256: {'c'*64}\nWheel SHA256: {'c'*64}"
        ),
        assets=[
            dict(
                name=name,
                id=i,
                state="uploaded",
                size=8,
                digest="sha256:" + "c" * 64,
                browser_download_url=f"{d.WEB}/releases/download/{tag}/{name}",
            )
            for i, name in enumerate(names, start=1)
        ],
    )
    owner = owner_run(n, chip, "workflow_dispatch", day, sha)
    ref = dict(ref=f"refs/tags/{tag}", object=dict(type="commit", sha=sha))
    return release, owner, ref


def artifact(run, n, chip, kind="product", attempt=1, legacy=False):
    code = "b" * (12 if legacy or kind == "reservation" else 40)
    marker = "-m" + "c" * 64 if kind == "product" and not legacy else ""
    prefix = "" if kind == "product" else kind + "-"
    rid = run["id"]
    return dict(
        name=f"{prefix}kvclient-nightly-20261224-{n}-{code}-{chip.lower()}-arm64-cp312-{rid}-try-{attempt}{marker}",
        workflow_run=dict(id=rid, head_sha=run["head_sha"], head_branch="develop"),
        expired=False,
        id={"product": 1000, "reservation": 2000, "evidence": 3000}[kind] + n,
    )


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.clock = datetime(2026, 12, 24, 2, tzinfo=d.BEIJING)
        self.sha = "a" * 40
        self.responses = {
            "": {"full_name": d.REPO, "fork": True, "default_branch": "develop"},
            d.WORKFLOW: {"path": d.FILE, "state": "active"},
            "/branches/develop": {"commit": {"sha": self.sha}},
            "/contents/"
            + d.FILE: {
                "content": base64.b64encode(
                    (Path(__file__).resolve().parents[2] / d.FILE).read_bytes()
                ).decode()
            },
            "/actions/variables/KVCLIENT_NIGHTLY_PUBLISH": {"value": "true"},
            "/actions/variables/KVCLIENT_NIGHTLY_CHIP": {"value": "A5"},
            "/releases": [],
            d.WORKFLOW + "/runs": {"workflow_runs": []},
            d.WORKFLOW
            + "/dispatches": {
                "workflow_run_id": 213,
                "html_url": d.WEB + "/actions/runs/213",
            },
        }
        # Keep the real client, request encoding and endpoint restrictions. Replace transport only.
        transport = patch.object(
            urllib.request.OpenerDirector, "open", side_effect=self.respond
        )
        clock = patch.object(d, "now", return_value=self.clock)
        self.addCleanup(transport.stop)
        self.addCleanup(clock.stop)
        transport.start()
        self.now = clock.start()
        self.api = d.client("offline-test")

    def respond(self, request, timeout):
        self.assertTrue(request.full_url.startswith(d.API))
        self.assertEqual(request.get_header("Authorization"), "Bearer offline-test")
        self.assertGreater(timeout, 0)
        path = request.full_url[len(d.API) :]
        self.calls.append((request.get_method(), path, request.data))
        key = path.split("?")[0]
        if key not in self.responses:
            self.assertEqual(key, "/actions/variables/KVCLIENT_NIGHTLY_TRIGGER")
            raise urllib.error.HTTPError(request.full_url, 404, "not set", {}, None)
        value = self.responses[key]
        if isinstance(value, Exception):
            raise value
        return io.BytesIO(json.dumps(value).encode())

    def posts(self):
        return [c for c in self.calls if c[0] == "POST"]

    def use_dual_workflow(self):
        source = self.responses["/contents/" + d.FILE]
        body = base64.b64decode(source["content"])
        v2 = body.replace(b"KVCLIENT_DISPATCH_API: '3'", b"KVCLIENT_DISPATCH_API: '2'")
        self.assertNotEqual(body, v2)
        source["content"] = base64.b64encode(v2).decode()

    def owner(self, rid=65, chip="A5", event="workflow_dispatch"):
        return owner_run(rid, chip, event, "20261224", self.sha)

    def register(self, run, artifacts=(), jobs=None):
        rid = run["id"]
        path = f"/actions/runs/{rid}"
        rows = self.responses[d.WORKFLOW + "/runs"]["workflow_runs"]
        rows[:] = [x for x in rows if x["id"] != rid] + [run]
        self.responses[path] = run
        self.responses[path + "/artifacts"] = dict(artifacts=list(artifacts))
        self.responses[path + f"/attempts/{run['run_attempt']}/jobs"] = {
            "jobs": jobs or []
        }

    def release(self, chip, n, *, legacy=False):
        release, owner, ref = public_fixture(chip, n, "20261224", self.sha)
        self.register(
            owner,
            [
                artifact(owner, n, chip, k, legacy=legacy)
                for k in ("reservation", "product")
            ],
        )
        self.responses["/git/ref/tags/" + release["tag_name"]] = ref
        return release

    def test_root_get_and_default_are_read_only(self):
        result = d.dispatch(self.api)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.calls[0], ("GET", "", None))
        self.assertEqual(result["github_cron_chip"], "10-wheel")
        self.assertIsNone(result["github_cron_other_chip"])
        self.assertEqual(len(result["build_targets"]), 10)
        self.assertEqual(result["chip"], "A5")
        self.assertTrue(result["github_cron_fallback"])
        self.assertIn("2026-12-23T16%3A00%3A00Z", self.calls[-1][1])
        self.assertIn("2026-12-24T15%3A59%3A59Z", self.calls[-1][1])
        self.assertEqual(self.posts(), [])

    def test_cli_and_default_compatibility(self):
        with patch.object(d, "credential", return_value="offline-test"):
            for args, chip in (
                ([], "A5"),
                (["--chip", "A2"], "A2"),
                (["--chip", "A5"], "A5"),
            ):
                self.calls.clear()
                with (
                    patch.object(sys, "argv", ["dispatch", "--run", *args]),
                    patch("sys.stdout", new_callable=io.StringIO) as out,
                ):
                    self.assertEqual(d.main(), 0)
                    self.assertEqual(json.loads(out.getvalue())["chip"], chip)
                (post,) = self.posts()
                self.assertEqual(
                    json.loads(post[2]),
                    {
                        "ref": "develop",
                        "inputs": {
                            "target": "nightly",
                            "chip": chip,
                            "daily_date": "20261224",
                        },
                    },
                )
        self.calls.clear()
        with self.assertRaises(d.CheckError):
            d.dispatch(self.api, run=True, chip="both")
        self.assertEqual(self.calls, [])

    def test_legacy_workflow_rejects_a2_before_post(self):
        content = self.responses["/contents/" + d.FILE]
        source = base64.b64decode(content["content"])
        marker = b"KVCLIENT_DISPATCH_API: '3'"
        self.assertIn(marker, source)
        for data, legacy in (
            (source.replace(marker, b"kv_ns_size_tool"), True),
            (source.replace(marker, b"# " + marker), False),
            (source.replace(marker, b"KVCLIENT_DISPATCH_API: '1'"), True),
            (source + b"\n  " + marker, False),
            (source.replace(b"daily_date:", b"# daily_date:"), False),
            (source.replace(b"vars.KVCLIENT_NIGHTLY_TRIGGER", b"disabled"), False),
        ):
            content["content"] = base64.b64encode(data).decode()
            with self.assertRaises(d.CheckError):
                d.dispatch(self.api, run=True, chip="A2")
            if legacy:
                self.assertEqual(d.dispatch(self.api)["status"], "ready")
            else:
                with self.assertRaises(d.CheckError):
                    d.dispatch(self.api, run=True)
        self.assertEqual(self.posts(), [])

    def test_scope_and_redirects(self):
        for path in ("", "/releases", d.WORKFLOW, "https://example.org"):
            with self.assertRaises(d.CheckError):
                self.api(path, {})
        self.assertIsNone(
            d.NoRedirect().redirect_request(
                None, None, 307, "", {}, "https://example.org"
            )
        )
        self.assertEqual(self.calls, [])

    def test_once_with_failed_run_and_other_chip(self):
        self.use_dual_workflow()
        self.responses["/releases"] = [
            {"draft": True, "tag_name": "kvclient-nightly/a5-develop-20261224"},
            {"draft": False, "tag_name": "kvclient-nightly/develop-20261224"},
        ]
        self.responses[d.WORKFLOW + "/runs"]["workflow_runs"].append(
            dict(self.owner(chip="A2"), status="completed", conclusion="failure")
        )
        self.responses["/actions/variables/KVCLIENT_NIGHTLY_TRIGGER"] = {
            "value": "external"
        }
        result = d.dispatch(self.api, run=True)
        self.assertFalse(result["github_cron_fallback"])
        self.assertEqual(result["url"], d.WEB + "/actions/runs/213")
        self.assertEqual(result["run_id"], 213)
        (post,) = self.posts()
        self.assertEqual(post[1], d.WORKFLOW + "/dispatches")
        self.assertEqual(
            json.loads(post[2]),
            {
                "ref": "develop",
                "inputs": {"chip": "A5", "target": "nightly", "daily_date": "20261224"},
            },
        )

    def test_existing_release_and_partial_release(self):
        release = self.release("A5", 2)
        self.responses["/releases"] = [release]
        self.responses["/actions/runs/2"] = self.owner(2)
        result = d.dispatch(self.api, run=True)
        self.assertEqual((result["status"], result["run_id"]), ("already_published", 2))
        release["assets"].pop()
        with self.assertRaises(d.CheckError):
            d.dispatch(self.api, run=True)
        self.assertEqual(self.posts(), [])

    def test_public_asset_index_and_encoded_paths(self):
        for chip in ("A2", "A5"):
            release = self.release(chip, 10)
            self.responses["/releases"] = [self.release(chip, 2), release]
            manifest, sums, wheel = release["assets"]
            manifest["size"] = sums["size"] = 65536
            wheel["size"] = 128 * 1024**2
            url = wheel["browser_download_url"]
            for u in (
                url,
                url.replace("+", "%2B"),
                url.replace("nightly/", "nightly%2F").replace("+", "%2b"),
            ):
                with patch.dict(wheel, browser_download_url=u):
                    result = d.dispatch(self.api, run=True, chip=chip)
                    self.assertEqual(result["run_id"], 10)
            for asset, update in (
                (manifest, dict(id=0)),
                (manifest, dict(id=True)),
                (manifest, dict(id=sums["id"])),
                (manifest, dict(size=65537)),
                (sums, dict(size=False)),
                (wheel, dict(size=128 * 1024**2 + 1)),
                (wheel, dict(name=wheel["name"].replace("0.1.0", "0.2.0"))),
                (sums, dict(digest="sha256:" + "x" * 64)),
                (sums, dict(digest="sha256:" + "c" * 63)),
                (sums, dict(state="starter")),
                (wheel, dict(browser_download_url=url.replace("github.com", "evil"))),
                (wheel, dict(browser_download_url=url.replace(d.REPO, "other/repo"))),
                (wheel, dict(browser_download_url=url.replace("-10/", "-2/"))),
                (wheel, dict(browser_download_url=url + "?token=x")),
                (wheel, dict(browser_download_url=url + "#fragment")),
                (wheel, dict(browser_download_url=url.replace("+", "%252B"))),
            ):
                with (
                    self.subTest(chip=chip, update=update),
                    patch.dict(asset, update),
                    self.assertRaisesRegex(d.CheckError, "original publish"),
                ):
                    d.dispatch(self.api, run=True, chip=chip)
            with patch.dict(sums):
                del sums["digest"]
                with self.assertRaises(d.CheckError):
                    d.dispatch(self.api, run=True, chip=chip)
        self.assertEqual(self.posts(), [])

    def test_public_release_must_resolve_to_one_run_and_commit(self):
        for chip in ("A2", "A5"):
            release = self.release(chip, 3)
            self.responses["/releases"] = [release]
            run = self.responses["/actions/runs/3"]
            ref = self.responses["/git/ref/tags/" + release["tag_name"]]
            for obj, update in (
                (release, dict(body=release["body"] + "Run: other/repo\n")),
                (release, dict(body=release["body"].replace(self.sha, "b" * 40))),
                (release, dict(target_commitish="b" * 40)),
                (release, dict(id=-1)),
                (ref, dict(ref="refs/tags/other")),
                (ref["object"], dict(type="tag")),
                (ref["object"], dict(sha="b" * 40)),
                (run, dict(run_attempt=0)),
                (run, dict(id=4)),
                (run, dict(event="pull_request")),
                (run, dict(head_branch="test")),
                (run, dict(repository={"full_name": "other/repo"})),
            ):
                with (
                    self.subTest(chip=chip, update=update),
                    patch.dict(obj, update),
                    self.assertRaisesRegex(d.CheckError, "original publish"),
                ):
                    d.dispatch(self.api, run=True, chip=chip)
        self.assertEqual(self.posts(), [])

    def test_inflight_dispatch_or_late_cron(self):
        for chip in ("A2", "A5"):
            for event in ("workflow_dispatch", "schedule"):
                row = self.owner(71, chip, event)
                self.register(row)
                for status in d.IN_FLIGHT:
                    row.update(status=status, conclusion=None)
                    result = d.dispatch(self.api, run=True, chip=chip)
                    self.assertEqual(
                        (result["status"], result["run_id"]), ("in_progress", 71)
                    )
        self.assertEqual(self.posts(), [])

    def test_inflight_other_chip_and_disabled_cron_do_not_suppress(self):
        self.use_dual_workflow()
        other = dict(self.owner(42, "A5"), status="in_progress")
        off = dict(
            self.owner(43, "A2", "schedule"),
            status="queued",
            display_title="KV Client A2 FAKE / cron-disabled / develop",
        )
        self.responses[d.WORKFLOW + "/runs"]["workflow_runs"] = [other, off]
        self.responses["/actions/variables/KVCLIENT_NIGHTLY_TRIGGER"] = {
            "value": "external"
        }
        result = d.dispatch(self.api, run=True, chip="A2")
        self.assertFalse(result["github_cron_fallback"])
        self.assertIsNone(result["github_cron_other_chip"])
        self.assertEqual(result["status"], "dispatched")
        self.assertEqual(len(self.posts()), 1)

    def test_joint_request_never_posts_over_a_legacy_publication_or_active_run(self):
        for site, other in (("A2", "A5"), ("A5", "A2")):
            with self.subTest(site=site):
                legacy, _, _ = public_fixture(other, 2, "20261224", self.sha)
                self.responses["/releases"] = [legacy]
                self.assertEqual(self.status(site)["status"], "ready")
                for run in (False, True):
                    with self.assertRaisesRegex(d.CheckError, "Single-chip"):
                        d.dispatch(self.api, chip=site, run=run)
                self.responses["/releases"] = [dict(legacy, draft=True)]
                active = dict(
                    self.owner(92, other), status="in_progress", conclusion=None
                )
                path = d.WORKFLOW + "/runs"
                with patch.dict(self.responses, {path: dict(workflow_runs=[active])}):
                    with self.assertRaisesRegex(d.CheckError, "still running"):
                        d.dispatch(self.api, chip=site, run=True)
                self.assertEqual(d.dispatch(self.api, chip=site)["status"], "ready")
        self.assertEqual(self.posts(), [])

    def test_latest_across_pages_and_chip_specific_failures(self):
        for chip, other in (("A2", "A5"), ("A5", "A2")):
            first = [self.release(chip, 2)] + [self.release(other, 999)] * 99
            latest = self.release(chip, 10)
            draft, _, _ = public_fixture(chip, 11, "20261224", self.sha)
            second = [dict(draft, draft=True), latest]
            run = self.responses["/actions/runs/10"]
            run.update(self.owner(10, chip, "schedule"))

            def api(path, *args, **kwargs):
                if path.startswith("/releases?"):
                    return first if path.endswith("page=1") else second
                if path == "/actions/runs/10":
                    return run
                return self.api(path, *args, **kwargs)

            result = d.dispatch(api, run=True, chip=chip)
            self.assertEqual(
                (result["tag"], result["run_id"]), (latest["tag_name"], 10)
            )
            with patch.dict(run, status="in_progress"):
                self.assertEqual(
                    d.dispatch(api, run=True, chip=chip)["status"], "in_progress"
                )
            for invalid in (
                dict(conclusion="failure"),
                dict(conclusion="cancelled"),
                dict(path="elsewhere"),
                dict(display_title=self.owner(10, other, "schedule")["display_title"]),
                dict(created_at="2026-12-24T16:00:00Z"),
                dict(head_sha="f" * 40),
                dict(head_repository={"full_name": "other/repo"}),
            ):
                with patch.dict(run, invalid), self.assertRaises(d.CheckError):
                    d.dispatch(api, run=True, chip=chip)
            for invalid in (
                dict(body=latest["body"] * 2),
                dict(assets=self.release(other, 10)["assets"]),
                dict(assets=latest["assets"][:2]),
                dict(tag_name=latest["tag_name"] + "00"),
                dict(tag_name=first[0]["tag_name"]),
            ):
                with patch.dict(latest, invalid), self.assertRaises(d.CheckError):
                    d.dispatch(api, run=True, chip=chip)
        self.assertEqual(self.posts(), [])

    def test_pagination_ceiling_is_fail_closed(self):
        for count in (1000, 2499, 2500):
            pages = iter(
                [list(range(100))] * (count // 100) + [list(range(count % 100))]
            )
            rows = d.pages(lambda _: next(pages), "/releases")
            if count < 2500:
                self.assertEqual(len(list(rows)), count)
            else:
                with self.assertRaises(d.CheckError):
                    list(rows)

    def test_refuse_unexpected_state(self):
        for path, key, value in (
            ("", "default_branch", "main"),
            ("", "fork", False),
            (d.WORKFLOW, "state", "disabled_manually"),
            ("/actions/variables/KVCLIENT_NIGHTLY_PUBLISH", "value", "false"),
            ("/contents/" + d.FILE, "content", ""),
            (d.WORKFLOW + "/runs", "total_count", 1),
        ):
            with patch.dict(self.responses[path], {key: value}):
                with self.assertRaises(d.CheckError):
                    d.dispatch(self.api, run=True)
        self.assertEqual(self.posts(), [])

    def test_v2_chip_and_v3_matrix_selection(self):
        source = self.responses["/contents/" + d.FILE]
        original = base64.b64decode(source["content"])
        with patch.dict(
            self.responses["/actions/variables/KVCLIENT_NIGHTLY_CHIP"],
            {"value": "both"},
        ):
            self.assertEqual(len(d.dispatch(self.api)["build_targets"]), 10)
            v2 = original.replace(
                b"KVCLIENT_DISPATCH_API: '3'", b"KVCLIENT_DISPATCH_API: '2'"
            )
            with patch.dict(source, {"content": base64.b64encode(v2).decode()}):
                with self.assertRaises(d.CheckError):
                    d.dispatch(self.api, run=True)
        self.assertEqual(self.posts(), [])

    def test_day_or_branch_change(self):
        self.now.side_effect = [self.clock, self.clock + timedelta(days=1)]
        with self.assertRaises(d.CheckError):
            d.dispatch(self.api, run=True)
        self.now.side_effect = None

        def moved(path, *args, **kwargs):
            data = self.api(path, *args, **kwargs)
            if path == "/branches/develop":
                self.responses[path]["commit"]["sha"] = "b" * 40
            return data

        with self.assertRaises(d.CheckError):
            d.dispatch(moved, run=True)
        self.assertEqual(self.posts(), [])

    def test_uncertain_post_is_never_retried(self):
        for response in (
            None,
            TimeoutError("sensitive"),
            {"workflow_run_id": 1, "html_url": "https://example.org"},
        ):
            self.calls.clear()
            self.responses[d.WORKFLOW + "/dispatches"] = response
            with self.assertRaisesRegex(
                d.CheckError, "Dispatch not confirmed"
            ) as caught:
                d.dispatch(self.api, run=True)
            self.assertNotIn("sensitive", str(caught.exception))
            self.assertEqual(len(self.posts()), 1)

    def status(self, chip="A5", day="20261224"):
        return d.nightly_status(self.api, chip=chip, day=day)

    def test_read_only_receipt_new_and_legacy(self):
        for chip in ("A2", "A5"):
            for legacy in (True, False):
                release = self.release(chip, 1, legacy=legacy)
                self.responses["/releases"] = [release]
                self.calls.clear()
                snap = self.status(chip)
                self.assertTrue(snap["complete"], snap)
                self.assertEqual(snap["status"], "already_published")
                record = snap["latest_published"]
                self.assertEqual(record, snap["latest_build"])
                self.assertEqual(record["run_id"], 1)
                self.assertEqual(record["source_sha"], "b" * 40)
                self.assertEqual(record["manifest_sha256"], "c" * 64)
                self.assertEqual(record["wheel_sha256"], "c" * 64)
                self.assertEqual(record["release_id"], 101)
                self.assertEqual(record["artifact_id"], 1001)
                self.assertEqual(
                    record["evidence_level"], "legacy" if legacy else "manifest"
                )
                self.assertTrue(
                    all(m == "GET" and "/variables" not in p for m, p, _ in self.calls)
                )

    def test_reservation_prefix_and_full_source_are_order_independent(self):
        for chip in ("A2", "A5"):
            release = self.release(chip, 1)
            self.responses["/releases"] = [release]
            run = self.responses["/actions/runs/1"]
            items = [
                artifact(run, 1, chip, kind)
                for kind in ("product", "evidence", "reservation")
            ]
            for order in permutations(items):
                self.register(run, order)
                self.assertEqual(self.status(chip)["status"], "already_published")
            changed = items[1]["name"].replace("b" * 40, "b" * 12 + "a" * 28)
            with patch.dict(items[1], name=changed):
                self.assertEqual(self.status(chip)["status"], "unknown")
            with patch.dict(items[2], id=items[0]["id"]):
                self.assertEqual(self.status(chip)["status"], "unknown")
        self.assertFalse(self.posts())

    def test_only_failure_prevents_redispatch(self):
        for chip in ("A2", "A5"):
            r = dict(self.owner(31, chip), conclusion="failure")
            self.register(
                r,
                [artifact(r, 1, chip, "reservation")],
                [dict(name="build", conclusion="failure")],
            )
            snap = self.status(chip)
            self.assertEqual(snap["status"], "failed")
            self.assertTrue(snap["complete"])
            self.assertIsNone(snap["latest_published"])
            self.assertEqual(snap["latest_build"]["sequence"], 1)
            self.assertEqual(snap["latest_build"]["phase"], "build")
            self.assertEqual(snap["latest_build"]["source_prefix"], "b" * 12)
            self.assertIsNone(snap["latest_build"]["source_sha"])
            self.assertEqual(snap["latest_build"]["url"], d.WEB + "/actions/runs/31")
            self.assertEqual(
                d.dispatch(self.api, run=True, chip=chip)["status"], "failed"
            )
            other = "A2" if chip == "A5" else "A5"
            self.assertEqual(self.status(other)["status"], "ready")
        self.assertFalse(self.posts())

    def test_newer_unpublished_and_queued_never_mask_failure(self):
        r = dict(self.owner(3), conclusion="failure")
        self.responses["/releases"] = [self.release("A5", 1)]
        self.register(
            r,
            [artifact(r, 2, "A5", "reservation")],
            [dict(name="build", conclusion="failure")],
        )
        for state, conclusion, expected in (
            ("completed", "failure", "failed"),
            ("completed", "cancelled", "cancelled"),
            ("queued", None, "in_progress"),
            ("in_progress", None, "in_progress"),
        ):
            r.update(status=state, conclusion=conclusion)
            self.responses[d.WORKFLOW + "/runs"]["workflow_runs"].reverse()
            snap = self.status()
            self.assertTrue(snap["complete"], snap)
            self.assertEqual(snap["status"], expected)
            self.assertEqual(snap["latest_build"]["sequence"], 2)
            self.assertEqual(snap["latest_published"]["sequence"], 1)
            self.assertEqual(d.dispatch(self.api, run=True)["status"], expected)
        self.assertFalse(self.posts())

    def test_before_reservation_and_skipped_duplicate(self):
        self.responses["/releases"] = [self.release("A5", 1)]
        owner = self.owner(5)
        self.register(
            owner,
            jobs=[
                dict(name="plan", conclusion="success"),
                dict(name="build", conclusion="skipped"),
                dict(name="publish", conclusion="skipped"),
            ],
        )
        self.assertEqual(self.status()["latest_build"]["run_id"], 1)
        self.register(
            dict(self.owner(6), conclusion="failure"),
            jobs=[dict(name="plan", conclusion="failure")],
        )
        snap = self.status()
        self.assertEqual(snap["status"], "failed")
        self.assertIsNone(snap["latest_build"]["sequence"])
        self.assertIsNone(snap["latest_build"]["source_sha"])
        self.assertIsNone(snap["latest_build"]["run_attempt"])
        self.assertEqual(snap["latest_build"]["phase"], "plan")
        self.assertEqual(snap["latest_published"]["run_id"], 1)
        self.assertFalse(self.posts())

    def test_failed_publish_and_successful_publish_only_retry(self):
        release = self.release("A5", 1)
        run = self.responses["/actions/runs/1"]
        run.update(conclusion="failure")
        self.responses["/actions/runs/1/attempts/1/jobs"] = {
            "jobs": [dict(name="publish", conclusion="failure")]
        }
        snap = self.status()
        self.assertEqual(snap["status"], "failed")
        self.assertEqual(snap["latest_build"]["phase"], "publish")
        self.assertIsNone(snap["latest_published"])
        self.responses["/releases"] = [release]
        run.update(run_attempt=2)
        self.responses["/actions/runs/1/attempts/2/jobs"] = {
            "jobs": [
                dict(
                    name="publish",
                    conclusion="failure",
                    steps=[
                        dict(
                            name="Read all three published assets back without credentials",
                            conclusion="failure",
                        )
                    ],
                )
            ]
        }
        snap = self.status()
        self.assertEqual(snap["latest_build"]["phase"], "readback")
        self.assertEqual(snap["latest_build"]["run_attempt"], 1)
        self.assertIsNone(snap["latest_published"])
        with self.assertRaises(d.CheckError):
            d.dispatch(self.api, run=True)
        run.update(run_attempt=3, conclusion="success")
        retry = dict(name="publish", conclusion="success", steps=[])
        self.responses["/actions/runs/1/attempts/3/jobs"] = {"jobs": [retry]}
        self.assertEqual(self.status()["status"], "unknown")
        retry["steps"].append(
            dict(
                name="Read all three published assets back without credentials",
                conclusion="success",
            )
        )
        snap = self.status()
        self.assertEqual(snap["status"], "already_published")
        self.assertEqual(snap["latest_published"]["run_attempt"], 1)
        self.assertEqual(snap["latest_published"]["published_attempt"], 3)
        # A late retry of 001 only re-reads its publication. It is not a new build.
        run["run_started_at"] = "2026-12-24T05:00:00Z"
        failed = dict(
            self.owner(9), conclusion="failure", created_at="2026-12-24T04:00:00Z"
        )
        self.register(failed, jobs=[dict(name="plan", conclusion="failure")])
        snap = self.status()
        self.assertEqual(snap["status"], "failed")
        self.assertEqual(snap["latest_build"]["run_id"], 9)
        self.assertEqual(snap["latest_published"]["run_id"], 1)
        self.assertFalse(self.posts())

    def test_actual_reservation_date_and_conflicting_numbers(self):
        release = self.release("A2", 2)
        self.responses["/releases"] = [release]
        run = self.responses["/actions/runs/2"]
        run.update(run_attempt=2)
        later = dict(
            artifact(run, 2, "A2", "reservation", 2), created_at="2026-12-24T04:00:00Z"
        )
        first = artifact(run, 1, "A2", "reservation")
        self.register(run, [first, later, artifact(run, 2, "A2", "product", 2)])
        bad = dict(
            self.owner(4, "A2"), conclusion="failure", created_at="2026-12-24T02:00:00Z"
        )
        self.register(bad, jobs=[dict(name="plan", conclusion="failure")])
        self.assertEqual(self.status("A2")["status"], "already_published")
        with patch.dict(first, name=first["name"].replace("-1-b", "-2-b")):
            self.assertEqual(self.status("A2")["status"], "unknown")
        self.register(bad, [artifact(bad, 2, "A2", "reservation")])
        self.assertEqual(self.status("A2")["status"], "unknown")
        self.assertFalse(self.posts())

    def test_rebuild_uses_actual_attempt_and_sequence_not_api_order(self):
        release = self.release("A5", 2)
        row = self.responses["/actions/runs/2"]
        row.update(run_attempt=2)
        records = [
            artifact(row, 2, "A5", "product", 2),
            artifact(row, 2, "A5", "reservation", 2),
            artifact(row, 1, "A5", "reservation", 1),
        ]
        self.register(row, records)
        self.responses["/releases"] = [release]
        snap = self.status()
        self.assertEqual(snap["latest_build"]["run_attempt"], 2)
        self.assertEqual(snap["latest_build"]["artifact_id"], 1002)
        self.assertEqual(snap["latest_build"]["sequence"], 2)
        self.assertEqual(snap["status"], "already_published")

    def test_artifact_and_published_identity_must_agree(self):
        for chip in ("A2", "A5"):
            release = self.release(chip, 1)
            self.responses["/releases"] = [release]
            product = self.responses["/actions/runs/1/artifacts"]["artifacts"][1]
            name = product["name"]
            owner = product["workflow_run"]
            body = release["body"]
            for obj, change in [
                (release, dict(body=body.replace("Artifact: 1001", "Artifact: 5000"))),
                (release, dict(body=body.replace("b" * 40, "b" * 12 + "d" * 28))),
                (release, dict(body=body + "\nArtifact: 1001")),
                (release["assets"][2], dict(digest="sha256:" + "a" * 64)),
                (owner, dict(id=2)),
                (owner, dict(head_sha="d" * 40)),
                (product, dict(expired=True)),
                (product, dict(id=2001)),
                (product, dict(name=name.replace("-1-" + "b" * 40, "-2-" + "b" * 40))),
                (product, dict(name=name.replace("20261224", "20261223"))),
                (product, dict(name=name.replace("try-1", "try-2"))),
                (product, dict(name=name.replace("-m" + "c" * 64, ""))),
                (product, dict(name=name.replace("c" * 64, "e" * 64))),
            ]:
                with self.subTest(chip=chip, change=change), patch.dict(obj, change):
                    self.assertEqual(self.status(chip)["status"], "unknown")
                    with self.assertRaises(d.CheckError):
                        d.dispatch(self.api, chip=chip, run=True)
            # Even changing both release fields cannot replace the digest recorded by Actions.
            with (
                patch.dict(
                    release,
                    body=body.replace(
                        "Manifest SHA256: " + "c" * 64, "Manifest SHA256: " + "d" * 64
                    ),
                ),
                patch.dict(release["assets"][0], digest="sha256:" + "d" * 64),
            ):
                self.assertFalse(self.status(chip)["complete"])
            self.assertEqual(self.status(chip)["status"], "already_published")
        self.assertFalse(self.posts())

    def test_swapping_public_run_across_targets_or_sequences_blocks(self):
        for chip, other in (("A2", "A5"), ("A5", "A2")):
            release = self.release(chip, 1)
            self.responses["/releases"] = [release]
            for swapped in (other, chip):
                self.release(swapped, 2)
                body = (
                    release["body"]
                    .replace("/actions/runs/1", "/actions/runs/2")
                    .replace("Artifact: 1001", "Artifact: 1002")
                )
                with patch.dict(release, body=body):
                    result = self.status(chip)
                    self.assertFalse(result["complete"])
                    self.assertEqual(result["status"], "unknown")
                    with self.assertRaises(d.CheckError):
                        d.dispatch(self.api, chip=chip, run=True)
            self.responses[d.WORKFLOW + "/runs"]["workflow_runs"].clear()
        self.assertFalse(self.posts())

    def test_status_requires_consistent_pages_and_authoritative_owners(self):
        self.responses["/releases"] = [self.release("A5", 1)]
        inventory = self.responses[d.WORKFLOW + "/runs"]
        owner = self.responses["/actions/runs/1"]
        for obj, values in [
            (inventory, dict(workflow_runs=[])),
            (inventory, dict(workflow_runs=[owner, owner])),
            (inventory, dict(workflow_runs=[dict(owner, run_attempt=2)])),
            (inventory, dict(total_count=2)),
            (self.responses["/actions/runs/1/artifacts"], dict(total_count=3)),
            (self.responses, {"/actions/runs/1/artifacts": TimeoutError("sensitive")}),
            (
                self.responses,
                {
                    "/releases": urllib.error.HTTPError(
                        "api", 403, "sensitive", {}, None
                    )
                },
            ),
        ]:
            with patch.dict(obj, values):
                snap = self.status()
                self.assertFalse(snap["complete"])
                self.assertEqual(snap["status"], "unknown")
                self.assertNotIn("sensitive", snap["reason"])
                with self.assertRaises(d.CheckError):
                    d.dispatch(self.api, run=True)
        self.assertFalse(self.posts())

    def test_status_can_query_history_without_a_dispatch_credential(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(d, "credential") as credential,
            patch.object(d, "client", return_value=self.api) as factory,
            patch.object(
                sys,
                "argv",
                ["dispatch", "--status", "--chip", "A2", "--date", "20261223"],
            ),
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            self.assertEqual(d.main(), 0)
            self.assertEqual(json.loads(out.getvalue())["status"], "ready")
            self.assertIn("2026-12-22T16%3A00%3A00Z", self.calls[-1][1])
            factory.assert_called_once_with(None, read_only=True)
            credential.assert_not_called()
        for day in ("20261223", "20261225", "20260229", ""):
            with self.assertRaises(d.CheckError):
                d.dispatch(self.api, run=True, chip="A2", day=day)
        self.assertFalse(self.posts())
        self.assertEqual(
            d.dispatch(self.api, run=True, chip="A2", day="20261224")["status"],
            "dispatched",
        )
        self.assertEqual(len(self.posts()), 1)

    def test_partial_get_or_post_is_never_retried(self):
        error = d.http.client.IncompleteRead(b"sensitive")
        with patch.dict(self.responses, {"/releases": error}):
            snap = self.status()
            self.assertEqual(snap["status"], "unknown")
            self.assertFalse(snap["complete"])
            self.assertNotIn("sensitive", snap["reason"])
            with self.assertRaises(d.CheckError):
                d.dispatch(self.api, run=True)
        self.assertFalse(self.posts())
        self.responses[d.WORKFLOW + "/dispatches"] = error
        with self.assertRaises(d.DispatchUnconfirmed):
            d.dispatch(self.api, run=True)
        self.assertEqual(len(self.posts()), 1)

    @patch.dict(os.environ, {"GH_TOKEN": "test-only"}, clear=True)
    def test_injected_credential_takes_priority(self):
        with patch.object(d.subprocess, "run") as run:
            self.assertEqual(d.credential(), "test-only")
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
