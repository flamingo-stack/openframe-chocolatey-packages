#!/usr/bin/env python3
"""Checks when submit.py submits, skips and fails, against a fake GitHub. Usage: python3 winget/test_submit.py"""
import base64
import hashlib
import io
import json
import sys
import unittest
import urllib.error
from unittest import mock

import submit

PROD = {"prod": {"version": "1.7.201", "sha256": "ab"}}
PREFIX = "New version: FlamingoAI.OpenFrameClient version "


def pull(state="open", merged=None, title=PREFIX + "1.7.200"):
    return {"html_url": "PR", "state": state, "merged_at": merged, "title": title, "pull_request": {"merged_at": merged}}


class Submit(unittest.TestCase):
    def run_main(self, published=("1.7.99", "1.7.162"), ours=(), earlier=(), leftover=False, args=("--submit",), new_file=None):
        self.writes, self.read, self.committed = [], [], []

        def api(method, path, body=None, missing_ok=False):
            if method != "GET":
                self.writes.append(f"{method} {path}")
                if path == "graphql":
                    self.commit = body["variables"]["i"]
                    self.committed = self.commit["fileChanges"]["additions"]
                if path.endswith("/pulls"):
                    self.pr = body
                return {"html_url": "NEW"}
            self.read.append(path)
            if path == "user":
                return {"login": "bot"}
            if path.endswith("/OpenFrameClient"):
                return [{"name": v} for v in published]
            if new_file and path.endswith(new_file):
                self.assertTrue(missing_ok)
                return None
            if "/contents/" in path:
                return {"content": base64.b64encode(b"old\r\n")}
            if "/pulls?" in path:
                return list(ours)
            if path.startswith("search/"):
                return {"items": list(earlier)}
            if path.endswith("FlamingoAI.OpenFrameClient-1.7.201"):
                return {"ref": "x"} if leftover else None
            return {"object": {"sha": "head"}}

        with mock.patch.object(submit, "api", api), mock.patch.object(submit.Path, "read_text", return_value=json.dumps(PROD)), \
                mock.patch.object(submit, "check_downloads") as self.checked, \
                mock.patch.object(sys, "argv", ["submit.py", "openframe-client", *args]), mock.patch("builtins.print") as out:
            try:
                submit.main()
            finally:
                self.output = "\n".join(str(c.args[0]) for c in out.call_args_list)

    def submitted(self):
        return "POST repos/microsoft/winget-pkgs/pulls" in self.writes

    def test_new_version_is_submitted_with_the_upstream_line_endings(self):
        self.run_main(earlier=[pull("closed", "2026-12-20")])
        self.assertTrue(self.submitted())
        self.checked.assert_called_once()
        self.assertEqual(self.commit["branch"],
                         {"repositoryNameWithOwner": "bot/winget-pkgs", "branchName": "FlamingoAI.OpenFrameClient-1.7.201"})
        self.assertEqual(self.pr["head"], "bot:FlamingoAI.OpenFrameClient-1.7.201")
        self.assertIn("repos/bot/winget-pkgs/git/ref/heads/master", self.read)
        self.assertEqual(len(self.committed), 3)
        for f in self.committed:
            data = base64.b64decode(f["contents"])
            self.assertIn("/1.7.201/", f["path"])
            self.assertEqual(data.count(b"\n"), data.count(b"\r\n"))
        self.assertTrue(any("/1.7.162/" in p for p in self.read))  # newest by number, not by text

    def test_a_file_winget_does_not_have_yet_is_submitted(self):
        self.run_main(new_file="FlamingoAI.OpenFrameClient.locale.en-US.yaml")
        self.assertEqual(len(self.committed), 3)
        for f in self.committed:
            data = base64.b64decode(f["contents"])
            self.assertEqual(data.count(b"\n"), data.count(b"\r\n"))

    def test_folders_that_are_not_versions_are_ignored(self):
        self.run_main(published=("1.7.99", "1.7.162", "Beta", ".validation"))
        self.assertTrue(self.submitted())
        self.assertTrue(any("/1.7.162/" in p for p in self.read))

    def test_published_version_shows_a_template_change_and_is_not_submitted(self):
        self.run_main(published=("1.7.201",))
        self.assertEqual(self.writes, [])
        self.assertIn("NestedInstallerType: exe", self.output)

    def test_dry_run_writes_nothing(self):
        self.run_main(args=())
        self.assertEqual(self.writes, [])

    def test_open_or_merged_submission_is_not_repeated(self):
        for ours in (pull(), pull("closed", "2026-12-20")):
            self.run_main(ours=[ours])
            self.assertEqual(self.writes, [])

    def test_submission_closed_without_merging_fails(self):
        with self.assertRaisesRegex(SystemExit, "closed without merging"):
            self.run_main(ours=[pull("closed")])

    def test_unmerged_previous_version_fails_after_submitting(self):
        for earlier in (pull(), pull("closed")):
            with self.assertRaisesRegex(SystemExit, "never merged"):
                self.run_main(earlier=[earlier])
            self.assertTrue(self.submitted())

    def test_other_pull_requests_are_ignored(self):
        self.run_main(earlier=[pull(title="Remove version: FlamingoAI.OpenFrameClient version 1.7.190"), pull(title=PREFIX + "1.7.201")])
        self.assertTrue(self.submitted())

    def test_branch_left_by_a_failed_run_is_replaced(self):
        self.run_main(leftover=True)
        self.assertIn("DELETE", self.writes[0])
        self.assertTrue(self.submitted())

    def test_downloads_must_match_their_checksums(self):
        def check(sha):
            with mock.patch("urllib.request.urlopen", return_value=io.BytesIO(b"exe")), mock.patch("builtins.print"):
                submit.check_downloads({"a.yaml": f"InstallerUrl: https://x\n  InstallerSha256: {sha}\n".encode()})

        check(hashlib.sha256(b"exe").hexdigest().upper())
        with self.assertRaisesRegex(SystemExit, "the manifest says"):
            check("AB")
        with self.assertRaisesRegex(SystemExit, "no installers"):
            submit.check_downloads({"a.yaml": b""})

    def test_console_templates_are_filled(self):
        prod = {"version": "1.0.429", "sha256_x64": "ab", "sha256_arm64": "cd"}
        with mock.patch.object(submit, "api", return_value={"published_at": "2026-12-21T10:00:00Z"}):
            text = b"".join(submit.render(submit.HERE / "openframe-console", prod).values()).decode()
            for line in ("PackageVersion: 1.0.429", "ReleaseDate: 2026-12-21", "InstallerSha256: AB", "InstallerSha256: CD"):
                self.assertIn(line + "\n", text)
            del prod["sha256_arm64"]
            with self.assertRaisesRegex(SystemExit, "unfilled tokens"):
                submit.render(submit.HERE / "openframe-console", prod)

    def test_api_errors_stop_the_run(self):
        with mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: io.BytesIO(b'{"errors": ["denied"]}')):
            with self.assertRaisesRegex(SystemExit, "denied"):
                submit.api("POST", "graphql", {})
        missing = urllib.error.HTTPError("u", 404, "", {}, io.BytesIO(b"gone"))
        self.addCleanup(missing.close)
        with mock.patch("urllib.request.urlopen", side_effect=missing):
            self.assertIsNone(submit.api("GET", "x", missing_ok=True))
            with self.assertRaisesRegex(SystemExit, "404 gone"):
                submit.api("GET", "x")


if __name__ == "__main__":
    unittest.main()
