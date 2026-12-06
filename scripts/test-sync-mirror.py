import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler
from urllib.response import addinfourl
from unittest.mock import call, patch

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
spec = importlib.util.spec_from_file_location("sync_mirror", Path(__file__).with_name("sync-mirror.py"))
mirror = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mirror)


class ConfigurationTests(unittest.TestCase):
    def test_organization_and_automatic_mappings(self):
        self.assertEqual(mirror.ORG, "UHRET")
        config = Path(__file__).resolve().parents[1] / "config" / "mirrors.json"
        entries = json.loads(config.read_text(encoding="utf-8"))
        self.assertCountEqual(
            [
                (entry["source"], entry["source_id"], entry["destination"],
                 entry["destination_id"], entry["mode"])
                for entry in entries
            ],
            [
                ("baban9999ytr/ARES-Mission-Control", 1457577185, "UHRET/ARES-Mission-Control", 1473070854, "automatic"),
                ("grassified/EarthSona", 1457837796, "UHRET/EarthSona", 1473069003, "automatic"),
                ("Hakanefe25/caly-full", 1458845714, "UHRET/caly-full", 1473142325, "automatic"),
                ("Hakanefe25/caly-demo", 1458807544, "UHRET/caly-demo", 1473142452, "automatic"),
                ("eeea2222/QK-norm-UHRET", 1458982774, "UHRET/QK-norm-UHRET", 1473070873, "automatic"),
                ("ilyascinar593-ops/solar-pulse", 1458958701, "UHRET/solar-pulse", 1473070859, "automatic"),
            ],
        )

    def test_rejects_other_destination_owners_before_network_access(self):
        for owner in ("former-owner", "uhret-other"):
            with self.subTest(owner=owner), patch.object(mirror, "verify_settings") as verify:
                entry = {"source": "fixture/Project", "source_id": 10,
                         "destination": f"{owner}/Project", "destination_id": 20}
                with self.assertRaisesRegex(mirror.SyncError, "Invalid source or destination"):
                    mirror.sync(entry)
                verify.assert_not_called()

    def test_rejects_same_organization_as_upstream(self):
        entry = {"source": "uHrEt/Other", "source_id": 10,
                 "destination": "UHRET/Project", "destination_id": 20}
        with patch.object(mirror, "verify_settings") as verify:
            with self.assertRaisesRegex(mirror.SyncError, "Invalid source or destination"):
                mirror.sync(entry)
            verify.assert_not_called()

    def test_duplicate_destinations_are_rejected_before_matrix_planning(self):
        entries = [
            {"destination": "UHRET/Project", "mode": "automatic"},
            {"destination": "uhret/pRoJeCt", "mode": "disabled"},
        ]
        with patch.object(mirror.Path, "read_text", return_value=json.dumps(entries)):
            with self.assertRaisesRegex(mirror.SyncError, "Duplicate destination"):
                mirror.main(["sync", "--validate-config", "UHRET", str(mirror.ORG_ID)])

    def test_destination_selection_normalizes_only_the_coordinate(self):
        entry = {"source": "Fixture/Project", "destination": "uHrEt/Project", "mode": "automatic"}
        with patch.object(mirror.Path, "read_text", return_value=json.dumps([entry])), \
                patch.object(mirror, "sync", return_value="verified") as sync, patch.object(mirror, "report"):
            self.assertEqual(mirror.main(["sync", "pRoJeCt"]), "verified")
            sync.assert_called_once()
            self.assertEqual(sync.call_args.args[0], entry)
            for invalid in ("other", "other/Project"):
                with self.assertRaisesRegex(mirror.SyncError, "missing"):
                    mirror.main(["sync", invalid])
            entry["mode"] = "disabled"
        with patch.object(mirror.Path, "read_text", return_value=json.dumps([entry])):
            with self.assertRaisesRegex(mirror.SyncError, "disabled"):
                mirror.main(["sync", "project"])

    def test_workflow_organization_name_and_id(self):
        with patch.object(mirror.Path, "read_text", return_value="[]"):
            self.assertIn("Verified", mirror.main(["sync", "--validate-config", "uhret", "334489527"]))
            self.assertIn("Verified", mirror.main(["sync", "--validate-config", "UHRET", "334489527"]))
            for owner, org_id in (("UHRET", "334489528"), ("other", "334489527")):
                with self.assertRaisesRegex(mirror.SyncError, "workflow organization identity"):
                    mirror.main(["sync", "--validate-config", owner, org_id])


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.source = {"full_name": "fixture/Project", "id": 10, "visibility": "public", "default_branch": "main"}
        self.destination = {"full_name": f"{mirror.ORG}/Project", "id": 20, "visibility": "public",
                            "default_branch": "main", "parent": self.source,
                            "owner": {"login": "UHRET", "id": 334489527},
                            "fork": True, "has_pages": False}
        self.entry = {"source": self.source["full_name"], "source_id": 10,
                      "destination": self.destination["full_name"], "destination_id": 20}

    def verify(self, actions=False, deployment=None):
        with patch.object(mirror, "github_api", side_effect=[
            self.source, self.destination, deployment or [], {"enabled": actions},
        ]) as api:
            result = mirror.verify_settings(self.entry)
        source, destination = self.entry["source"], self.entry["destination"]
        self.assertEqual(api.call_args_list, [
            call(f"repos/{source}", "SYNC_READ_TOKEN"),
            call(f"repos/{destination}", "GH_TOKEN"),
            call(f"repos/{destination}/deployments?per_page=1", "SYNC_READ_TOKEN"),
            call(f"repos/{destination}/actions/permissions", "GH_TOKEN"),
        ])
        return result

    def test_settings(self):
        self.assertEqual(self.verify(), "refs/heads/main")
        with self.assertRaisesRegex(mirror.SyncError, "Actions"):
            self.verify(actions=True)
        with self.assertRaisesRegex(mirror.SyncError, "deployment"):
            self.verify(deployment=[{"id": 3}])
        self.destination["has_pages"] = True
        with self.assertRaisesRegex(mirror.SyncError, "Pages"):
            self.verify()

    def test_identity_and_private_upstream(self):
        self.source["id"] = 99
        with self.assertRaisesRegex(mirror.SyncError, "identity"):
            self.verify()
        self.source["id"] = 10
        self.source["visibility"] = "private"
        with self.assertRaisesRegex(mirror.SyncError, "active public"):
            self.verify()

    def test_destination_and_parent_ids(self):
        self.assertEqual(self.verify(), "refs/heads/main")
        self.destination["id"] = 21
        with self.assertRaisesRegex(mirror.SyncError, "destination repository identity"):
            self.verify()
        self.destination["id"] = 20
        self.destination["parent"] = self.source | {"id": 11}
        with self.assertRaisesRegex(mirror.SyncError, "native fork"):
            self.verify()

    def test_api_coordinates_and_parent_can_use_canonical_casing(self):
        self.entry["source"] = "FIXTURE/pRoJeCt"
        self.entry["destination"] = "uhret/project"
        self.destination["parent"] = self.source | {"full_name": "FiXtUrE/PROject"}
        self.assertEqual(self.verify(), "refs/heads/main")
        self.source["full_name"] = "fixture/Other"
        with self.assertRaisesRegex(mirror.SyncError, "source repository identity"):
            self.verify()
        self.source["full_name"] = "fixture/Project"
        self.destination["full_name"] = "UHRET/Other"
        with self.assertRaisesRegex(mirror.SyncError, "destination repository identity"):
            self.verify()
        self.destination["full_name"] = "UHRET/Project"
        self.destination["parent"]["full_name"] = "other/Project"
        with self.assertRaisesRegex(mirror.SyncError, "native fork"):
            self.verify()

    def test_destination_organization_must_match_both_name_and_id(self):
        self.destination["owner"]["login"] = "uHrEt"
        self.assertEqual(self.verify(), "refs/heads/main")
        for owner in ({"login": "UHRET", "id": 34}, {"login": "other", "id": 334489527}):
            self.destination["owner"] = owner
            with self.assertRaisesRegex(mirror.SyncError, "organization identity"):
                self.verify()

    def test_default_branch_stays_case_sensitive(self):
        self.destination["default_branch"] = "Main"
        with self.assertRaisesRegex(mirror.SyncError, "Default branch settings differ"):
            self.verify()

    def test_one_transient_retry(self):
        transient = subprocess.CompletedProcess([], 1, b"", b"connection reset")
        good = subprocess.CompletedProcess([], 0, b"ok", b"")
        with patch.object(mirror.time, "sleep"), patch.object(mirror, "git", side_effect=[transient, good]) as git:
            self.assertEqual(mirror.read_git(".", "Checking", "status"), b"ok")
            self.assertEqual(git.call_count, 2)


class GitHubApiTests(unittest.TestCase):
    PATH = "repos/fixture/Project"
    URL = "https://api.github.com/" + PATH

    def setUp(self):
        env = patch.dict(os.environ, {"SYNC_READ_TOKEN": "fixture-read", "GH_TOKEN": "fixture-app"})
        env.start()
        self.addCleanup(env.stop)
        reporter = patch.object(mirror, "report")
        reporter.start()
        self.addCleanup(reporter.stop)
        sleeper = patch.object(mirror.time, "sleep")
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    def error(self, status, headers, body=b""):
        message = Message()
        for name, value in headers.items():
            message[name] = value
        return HTTPError(self.URL, status, "fixture", message, io.BytesIO(body))

    def api(self, token_env="SYNC_READ_TOKEN"):
        return mirror.github_api(self.PATH, token_env)

    def test_first_request_is_authenticated_with_the_selected_credential(self):
        for env, token in (("SYNC_READ_TOKEN", "fixture-read"), ("GH_TOKEN", "fixture-app")):
            with self.subTest(env=env), patch.object(mirror, "build_opener") as opener:
                fetch = opener.return_value.open
                fetch.return_value = io.BytesIO(b"[]")
                self.assertEqual(self.api(env), [])
                fetch.assert_called_once()
                request = fetch.call_args.args[0]
                self.assertEqual(request.full_url, self.URL)
                self.assertEqual(request.get_method(), "GET")
                self.assertEqual(request.get_header("Authorization"), f"Bearer {token}")
                self.sleep.assert_not_called()

    def test_missing_read_credential_does_not_fall_back_to_app_or_anonymous_access(self):
        with patch.dict(os.environ, {"SYNC_READ_TOKEN": ""}), patch.object(mirror, "build_opener") as opener:
            with self.assertRaisesRegex(mirror.SyncError, "Missing GitHub API credential"):
                self.api()
            opener.assert_not_called()

    def test_read_credential_never_reaches_git(self):
        with patch.object(mirror.subprocess, "run") as run:
            mirror.git(".", "ls-remote", "https://github.com/fixture/upstream.git")
            env = run.call_args.kwargs["env"]
            self.assertNotIn("SYNC_READ_TOKEN", env)
            self.assertNotIn("GH_TOKEN", env)
            mirror.git(".", "ls-remote", "https://github.com/UHRET/fixture.git", authenticated=True)
            env = run.call_args.kwargs["env"]
            self.assertNotIn("SYNC_READ_TOKEN", env)
            self.assertEqual(env["GH_TOKEN"], "fixture-app")

    def test_redirect_is_rejected_before_another_request_is_sent(self):
        for location in ("https://example.invalid/", "https://api.github.com/repositories/123"):
            with self.subTest(location=location), patch.object(HTTPSHandler, "https_open") as fetch:
                headers = Message()
                headers["Location"] = location
                response = addinfourl(io.BytesIO(b""), headers, self.URL, 301)
                response.msg = "Moved Permanently"
                fetch.return_value = response
                with self.assertRaisesRegex(mirror.SyncError, "HTTP 301"):
                    self.api()
                fetch.assert_called_once()
                self.sleep.assert_not_called()

    def test_primary_limit_waits_for_reset_and_retry_after(self):
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1030", "Retry-After": "5"}
        with patch.object(mirror, "build_opener") as opener, patch.object(mirror.time, "time", return_value=1000):
            fetch = opener.return_value.open
            fetch.side_effect = [self.error(403, headers), io.BytesIO(b"[]")]
            self.assertEqual(self.api(), [])
            self.assertEqual(fetch.call_count, 2)
            self.sleep.assert_called_once_with(31)

    def test_secondary_limit_defaults_to_one_minute_and_respects_total_wait_budget(self):
        body = b'{"message":"You have exceeded a secondary rate limit."}'
        with patch.object(mirror, "build_opener") as opener:
            fetch = opener.return_value.open
            fetch.side_effect = [self.error(403, {}, body), self.error(429, {}, body)]
            with self.assertRaisesRegex(mirror.SyncError, "exceeds the 60s remaining wait budget"):
                self.api()
            self.assertEqual(fetch.call_count, 2)
            self.sleep.assert_called_once_with(60)

    def test_secondary_limit_honors_explicit_retry_windows(self):
        with patch.object(mirror, "build_opener") as opener:
            fetch = opener.return_value.open
            fetch.side_effect = [
                self.error(429, {"Retry-After": "3"}),
                self.error(429, {"Retry-After": "10"}),
                io.BytesIO(b"[]"),
            ]
            self.assertEqual(self.api(), [])
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual(self.sleep.call_args_list, [call(3), call(10)])

    def test_transient_errors_honor_http_date_and_retry_network_failures(self):
        with patch.object(mirror, "build_opener") as opener, patch.object(mirror.time, "time", return_value=1000):
            fetch = opener.return_value.open
            fetch.side_effect = [
                self.error(503, {"Retry-After": "Thu, 01 Jan 1970 00:17:10 GMT"}),
                URLError("temporary DNS error"),
                io.BytesIO(b"[]"),
            ]
            self.assertEqual(self.api("GH_TOKEN"), [])
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual(self.sleep.call_args_list, [call(30), call(4)])

    def test_persistent_transient_failures_stop_after_two_retries(self):
        with patch.object(mirror, "build_opener") as opener:
            fetch = opener.return_value.open
            fetch.side_effect = [self.error(503, {"Retry-After": "invalid"}) for _ in range(3)]
            with self.assertRaisesRegex(mirror.SyncError, "HTTP 503 .* after 2 retries"):
                self.api()
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual(self.sleep.call_args_list, [call(2), call(4)])

    def test_does_not_retry_access_failures_or_excessive_waits_and_redacts_body(self):
        cases = [
            (self.error(403, {}, b"Forbidden: omit credential material"), "check visibility and access"),
            (self.error(429, {"Retry-After": "121"}), "exceeds the 120s remaining wait budget"),
            (self.error(403, {"X-RateLimit-Remaining": "0"}), "retry window is unknown"),
        ]
        for error, expected in cases:
            with self.subTest(expected=expected), patch.object(mirror, "build_opener") as opener:
                fetch = opener.return_value.open
                fetch.side_effect = error
                with self.assertRaisesRegex(mirror.SyncError, expected) as raised:
                    self.api()
                self.assertNotIn("credential material", str(raised.exception))
                fetch.assert_called_once()
                self.sleep.assert_not_called()


class GitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.up = self.root / "upstream.git"
        self.down = self.root / "fork.git"
        self.work = self.root / "work"
        for remote in (self.up, self.down):
            self.git(self.root, "init", "-q", "--bare", "-b", "main", str(remote))
        self.git(self.root, "init", "-q", "-b", "main", str(self.work))
        self.source = "fixture/Project"
        self.entry = {"source": self.source, "source_id": 10, "destination": f"{mirror.ORG}/Project",
                      "destination_id": 20, "mode": "automatic"}
        self.commit("README", "init")
        for remote in (self.up, self.down):
            self.git(self.work, "push", str(remote), "main")
        url = patch.object(mirror, "git_url", side_effect=lambda name: str(self.up if name == self.source else self.down))
        settings = patch.object(mirror, "verify_settings", return_value="refs/heads/main")
        for item in (url, settings):
            item.start()
            self.addCleanup(item.stop)

    def git(self, cwd, *args):
        return subprocess.check_output(
            ["git", "-C", str(cwd), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
            stderr=subprocess.STDOUT,
        ).decode().strip()

    def commit(self, name, text):
        (self.work / name).write_text(text)
        self.git(self.work, "add", name)
        self.git(self.work, "commit", "-qm", "fixture change")

    def sync(self, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            return mirror.sync(self.entry, **kwargs)

    def test_noop_branch_tag_and_ordinary_updates(self):
        self.assertIn("Verified 1", self.sync())
        self.commit("README", "normal update")
        self.git(self.work, "branch", "topic/feature")
        self.git(self.work, "tag", "-a", "v1", "-m", "release marker")
        self.git(self.work, "push", str(self.up), "main", "topic/feature", "v1")
        self.assertIn("Dry run", self.sync(dry_run=True))
        self.assertNotEqual(mirror.remote_refs(self.root, str(self.up)), mirror.remote_refs(self.root, str(self.down)))
        self.assertIn("after push", self.sync())
        self.assertEqual(mirror.remote_refs(self.root, str(self.up)), mirror.remote_refs(self.root, str(self.down)))
        self.git(self.work, "push", str(self.up), ":topic/feature")
        self.assertIn("Verified 2", self.sync())
        self.assertIn("refs/heads/topic/feature", mirror.remote_refs(self.root, str(self.down)))

    def test_git_branch_and_tag_names_stay_case_sensitive(self):
        self.git(self.work, "branch", "topic")
        self.git(self.work, "tag", "release")
        self.commit("README", "next commit")
        self.git(self.work, "branch", "Topic")
        self.git(self.work, "tag", "Release")
        self.git(self.work, "push", str(self.up), "topic", "Topic", "release", "Release")
        self.entry["destination"] = "uhret/pRoJeCt"
        self.assertIn("after push", self.sync())
        upstream = mirror.remote_refs(self.root, str(self.up))
        self.assertEqual(mirror.remote_refs(self.root, str(self.down)), upstream)
        self.assertNotEqual(upstream["refs/heads/topic"], upstream["refs/heads/Topic"])
        self.assertNotEqual(upstream["refs/tags/release"], upstream["refs/tags/Release"])

    def test_git_failures_do_not_affect_next_target(self):
        self.commit("README", "local changes")
        self.git(self.work, "push", str(self.down), "main")
        self.git(self.work, "reset", "--hard", "HEAD^")
        self.commit("README", "different upstream change")
        self.git(self.work, "push", str(self.up), "main")
        with self.assertRaisesRegex(mirror.SyncError, "Divergence"):
            self.sync()
        self.git(self.work, "push", "--force", str(self.down), "main")
        self.assertIn("Verified", self.sync())
        self.git(self.work, "reset", "--hard", "HEAD^")
        self.git(self.work, "push", "--force", str(self.up), "main")
        with self.assertRaisesRegex(mirror.SyncError, "rewrite"):
            self.sync()

    def test_replaced_tag(self):
        self.git(self.work, "tag", "-a", "v1", "-m", "one")
        for remote in (self.up, self.down):
            self.git(self.work, "push", str(remote), "v1")
        self.git(self.work, "tag", "-f", "-a", "v1", "-m", "two")
        self.git(self.work, "push", "--force", str(self.up), "v1")
        with self.assertRaisesRegex(mirror.SyncError, "replaced"):
            self.sync()

    def test_snapshot_and_sensitive_incoming_objects(self):
        self.entry["mode"] = "snapshot"
        self.entry["approved_refs"] = mirror.remote_refs(self.root, str(self.up))
        self.commit("change.txt", "gh" + "p_" + "A" * 36)
        self.git(self.work, "push", str(self.up), "main")
        with self.assertRaisesRegex(mirror.SyncError, "reviewed snapshot"):
            self.sync()
        self.entry["mode"] = "automatic"
        with self.assertRaisesRegex(mirror.SyncError, "Possible credential"):
            self.sync()
        self.git(self.work, "reset", "--hard", "HEAD^")
        self.commit("payload.bin", "version https://git-lfs.github.com/spec/v1\n"
                    "oid sha256:" + "b" * 64 + "\nsize 10\n")
        self.git(self.work, "push", "--force", str(self.up), "main")
        with self.assertRaisesRegex(mirror.SyncError, "Git LFS"):
            self.sync()

    def test_notice_changes_pause_the_target(self):
        self.commit("LICENSE", "first notice")
        self.git(self.work, "push", str(self.up), "main")
        self.assertIn("after push", self.sync())
        self.commit("LICENSE", "changed terms")
        self.git(self.work, "push", str(self.up), "main")
        with self.assertRaisesRegex(mirror.SyncError, "license"):
            self.sync()


if __name__ == "__main__":
    unittest.main(verbosity=2)
