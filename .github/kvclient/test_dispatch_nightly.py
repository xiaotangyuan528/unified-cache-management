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
        body=f"Workflow: {sha}\r\nRun: {d.WEB}/actions/runs/{n}\r\n",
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

    def owner(self, rid=65, chip="A5", event="workflow_dispatch"):
        return owner_run(rid, chip, event, "20261224", self.sha)

    def release(self, chip, n):
        release, owner, ref = public_fixture(chip, n, "20261224", self.sha)
        self.responses[f"/actions/runs/{n}"] = owner
        self.responses["/git/ref/tags/" + release["tag_name"]] = ref
        return release

    def test_root_get_and_default_are_read_only(self):
        result = d.dispatch(self.api)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.calls[0], ("GET", "", None))
        self.assertEqual(result["github_cron_chip"], "A5")
        self.assertEqual(result["github_cron_other_chip"], "A2")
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
        marker = b"KVCLIENT_DISPATCH_API: '2'"
        self.assertIn(marker, source)
        for data, legacy in (
            (source.replace(marker, b""), True),
            (source.replace(marker, b"# " + marker), True),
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
        self.responses["/releases"] = [
            {"draft": True, "tag_name": "kvclient-nightly/a5-develop-20261224"},
            {"draft": False, "tag_name": "kvclient-nightly/develop-20261224"},
        ]
        self.responses[d.WORKFLOW + "/runs"]["workflow_runs"].append(
            {"status": "completed", "conclusion": "failure"}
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
                self.responses[d.WORKFLOW + "/runs"]["workflow_runs"] = [row]
                for status in d.IN_FLIGHT:
                    row.update(status=status, conclusion=None)
                    result = d.dispatch(self.api, run=True, chip=chip)
                    self.assertEqual(
                        (result["status"], result["run_id"]), ("in_progress", 71)
                    )
        self.assertEqual(self.posts(), [])

    def test_inflight_other_chip_and_disabled_cron_do_not_suppress(self):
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

    def test_latest_across_pages_and_chip_specific_failures(self):
        for chip, other in (("A2", "A5"), ("A5", "A2")):
            first = [self.release(chip, 2)] + [self.release(other, 999)] * 99
            latest = self.release(chip, 10)
            second = [dict(self.release(chip, 11), draft=True), latest]
            run = self.owner(10, chip, "schedule")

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
            ("/actions/variables/KVCLIENT_NIGHTLY_CHIP", "value", "both"),
            ("/contents/" + d.FILE, "content", ""),
            (d.WORKFLOW + "/runs", "total_count", 1),
        ):
            with patch.dict(self.responses[path], {key: value}):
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

    @patch.dict(os.environ, {"GH_TOKEN": "test-only"}, clear=True)
    def test_injected_credential_takes_priority(self):
        with patch.object(d.subprocess, "run") as run:
            self.assertEqual(d.credential(), "test-only")
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
