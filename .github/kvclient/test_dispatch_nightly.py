"""Offline tests. No GitHub requests, credentials or repository settings are needed."""

import base64
import io
import itertools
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

    def test_root_get_and_default_are_read_only(self):
        result = d.dispatch(self.api)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.calls[0], ("GET", "", None))
        self.assertEqual(result["github_cron_chip"], "A5")
        self.assertTrue(result["github_cron_fallback"])
        self.assertIn("2026-12-23T16%3A00%3A00Z", self.calls[-1][1])
        self.assertEqual(self.posts(), [])

    def test_standalone_capability_and_legacy_rollback(self):
        content = self.responses["/contents/" + d.FILE]
        source = base64.b64decode(content["content"])
        marker = b"KVCLIENT_DISPATCH_API: '1'"
        for data, compatible in (
            (source.replace(marker, b""), True),
            (source.replace(b"kv_ns_size_tool", b"moved"), True),
            (source.replace(marker, b"KVCLIENT_DISPATCH_API: '2'"), False),
            (source + b"\n  " + marker, False),
            (source.replace(b"daily_date:", b"# daily_date:"), False),
            (source.replace(b"vars.KVCLIENT_NIGHTLY_TRIGGER", b"disabled"), False),
        ):
            content["content"] = base64.b64encode(data).decode()
            if compatible:
                self.assertEqual(d.dispatch(self.api)["status"], "ready")
            else:
                with self.assertRaises(d.CheckError):
                    d.dispatch(self.api, run=True)
        self.assertEqual(self.posts(), [])

    def test_full_pages_never_authorize_an_unchecked_dispatch(self):
        for count in (999, 1000, 1001, 2499, 2500):
            pages = iter(
                [list(range(100))] * (count // 100) + [list(range(count % 100))]
            )
            rows = d.pages(lambda _: next(pages), "/releases")
            if count < 2500:
                self.assertEqual(len(list(rows)), count)
            else:
                with self.assertRaises(d.CheckError):
                    list(rows)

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
        assets = [
            {"name": n, "state": "uploaded", "size": 8}
            for n in (
                "wheel-result.json",
                "SHA256SUMS",
                "uc_manager_kvclient_fake-0.1.0.dev20261224002+develop.a5-cp312-cp312-linux_aarch64.whl",
            )
        ]
        self.responses["/releases"] = [
            {
                "tag_name": "kvclient-nightly/a5-develop-20261224-2",
                "draft": False,
                "prerelease": True,
                "body": f"Source: test\r\nRun: {d.WEB}/actions/runs/65\r\n",
                "assets": assets,
            }
        ]
        self.responses["/releases"][0]["target_commitish"] = self.sha
        self.responses["/actions/runs/65"] = dict(
            id=65,
            path=d.FILE,
            head_branch=d.REF,
            head_sha=self.sha,
            event="workflow_dispatch",
            status="completed",
            conclusion="success",
            created_at="2026-12-23T18:03:00Z",
            head_repository={"full_name": d.REPO},
            repository={"full_name": d.REPO},
        )
        result = d.dispatch(self.api, run=True)
        self.assertEqual(
            (result["status"], result["run_id"]), ("already_published", 65)
        )
        row = self.responses["/releases"][0]
        with patch.dict(row, body=row["body"] * 2), self.assertRaises(d.CheckError):
            d.dispatch(self.api, run=True)
        assets.pop()
        with self.assertRaises(d.CheckError):
            d.dispatch(self.api, run=True)
        self.assertEqual(self.posts(), [])

    def test_inflight_dispatch_or_late_cron(self):
        for event, target in (
            ("workflow_dispatch", "nightly"),
            ("schedule", "schedule"),
        ):
            self.responses[d.WORKFLOW + "/runs"]["workflow_runs"] = [
                {
                    "status": "queued",
                    "head_branch": "develop",
                    "event": event,
                    "id": 71,
                    "display_title": f"KV Client A5 FAKE / {target} / develop",
                }
            ]
            result = d.dispatch(self.api, run=True)
            self.assertEqual((result["status"], result["run_id"]), ("in_progress", 71))
        self.assertEqual(self.posts(), [])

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

    def test_highest_not_first(self):
        start = datetime(2026, 12, 25, tzinfo=d.BEIJING)
        for order in itertools.permutations((1, 2, 10)):
            for condition in ("ok", "missing", "draft", "running", "failed"):
                rows = []
                for n in order:
                    tag = "kvclient-nightly/a5-develop-20261225" + (
                        f"-{n}" if n > 1 else ""
                    )
                    version = f"0.1.0.dev20261225{n:03d}+develop.a5"
                    names = (
                        "wheel-result.json",
                        "SHA256SUMS",
                        f"uc_manager_kvclient_fake-{version}-cp312-cp312-linux_aarch64.whl",
                    )
                    if condition == "missing" and n == 10:
                        names = names[:2]
                    rows.append(
                        dict(
                            tag_name=tag,
                            draft=condition == "draft" and n == 10,
                            prerelease=True,
                            target_commitish="a" * 40,
                            body=f"Run: {d.WEB}/actions/runs/{n}\n",
                            assets=[
                                dict(name=name, size=12, state="uploaded")
                                for name in names
                            ],
                        )
                    )

                def api(path):
                    if path.startswith("/releases?"):
                        return rows
                    rid = 2 if condition == "draft" else 10
                    self.assertEqual(path, "/actions/runs/" + str(rid))
                    return dict(
                        id=rid,
                        path=d.FILE,
                        head_branch=d.REF,
                        head_sha="a" * 40,
                        event="schedule",
                        repository={"full_name": d.REPO},
                        head_repository={"full_name": d.REPO},
                        created_at="2026-12-24T20:00:00Z",
                        status="queued" if condition == "running" else "completed",
                        conclusion="failure" if condition == "failed" else "success",
                    )

                if condition in ("missing", "failed"):
                    with self.assertRaises(d.CheckError):
                        d.covered(api, start, "20261225")
                else:
                    r = d.covered(api, start, "20261225")
                    self.assertEqual(r["run_id"], 2 if condition == "draft" else 10)
                    self.assertEqual(
                        r["status"],
                        (
                            "in_progress"
                            if condition == "running"
                            else "already_published"
                        ),
                    )


if __name__ == "__main__":
    unittest.main()
