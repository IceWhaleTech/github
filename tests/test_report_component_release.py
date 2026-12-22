import http.server
import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

REPORT_PATH = Path(__file__).resolve().parent.parent / "actions" / "report-component-release" / "report.py"
spec = importlib.util.spec_from_file_location("report_component_release", REPORT_PATH)
assert spec and spec.loader
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)


class _FakeE2EHandler(http.server.BaseHTTPRequestHandler):
    requests_seen = []
    responses = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8")
        self.__class__.requests_seen.append(
            {
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "body": json.loads(body),
            }
        )
        status, resp_body = self.__class__.responses.pop(0)
        raw = json.dumps(resp_body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, fmt, *args):
        return


class ReportComponentReleaseTest(unittest.TestCase):
    def setUp(self):
        _FakeE2EHandler.requests_seen = []
        _FakeE2EHandler.responses = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeE2EHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_build_payload_auto_detects_notes_prerelease_and_compare_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.name", "CI"], cwd=tmp, check=True)

            (Path(tmp) / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=tmp, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=tmp, check=True)
            subprocess.run(["git", "tag", "v2.0.0-alpha15"], cwd=tmp, check=True)

            notes_dir = Path(tmp) / "docs" / "releases"
            notes_dir.mkdir(parents=True)
            (notes_dir / "v2.0.0-alpha16.md").write_text("# v2.0.0-alpha16\n- fix raid\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=tmp, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "release alpha16"], cwd=tmp, check=True)
            subprocess.run(["git", "tag", "v2.0.0-alpha16"], cwd=tmp, check=True)

            env = {
                "INPUT_PLATFORM_URL": f"http://127.0.0.1:{self.port}/",
                "INPUT_PUBLISH_TOKEN": "ospub_test_secret",
                "INPUT_PACKAGE": "zimaos-local-storage",
                "INPUT_SOURCE_BRANCH": "feat/v2.0.0",
                "GITHUB_REPOSITORY": "IceWhaleTech/ZimaOS-LocalStorage",
                "GITHUB_REF_NAME": "v2.0.0-alpha16",
                "GITHUB_SHA": "abc123def456",
                "GITHUB_ACTOR": "yeabow",
                "GITHUB_RUN_ID": "99999",
                "GITHUB_SERVER_URL": "https://github.com",
            }
            url, tok, payload = report.build_payload(env=env, cwd=tmp)
            self.assertEqual(url, f"http://127.0.0.1:{self.port}")
            self.assertEqual(tok, "ospub_test_secret")
            self.assertEqual(payload["repo"], "IceWhaleTech/ZimaOS-LocalStorage")
            self.assertEqual(payload["package"], "zimaos-local-storage")
            self.assertEqual(payload["version"], "v2.0.0-alpha16")
            self.assertEqual(payload["release_notes"], "# v2.0.0-alpha16\n- fix raid")
            self.assertEqual(
                payload["compare_url"],
                "https://github.com/IceWhaleTech/ZimaOS-LocalStorage/compare/v2.0.0-alpha15...v2.0.0-alpha16",
            )
            self.assertEqual(
                payload["release_url"],
                "https://github.com/IceWhaleTech/ZimaOS-LocalStorage/releases/tag/v2.0.0-alpha16",
            )
            self.assertEqual(
                payload["workflow_url"],
                "https://github.com/IceWhaleTech/ZimaOS-LocalStorage/actions/runs/99999",
            )
            self.assertTrue(payload["prerelease"])
            self.assertFalse(payload["immediate"])
            self.assertFalse(payload["record_only"])

    def test_stable_version_auto_prerelease_false(self):
        self.assertFalse(report.parse_bool("auto", "prerelease", allow_auto=True, version="v1.8.2"))
        self.assertTrue(report.parse_bool("auto", "prerelease", allow_auto=True, version="v1.8.2-beta1"))
        self.assertTrue(report.parse_bool("auto", "prerelease", allow_auto=True, version="v2.0.0-alpha16"))

    def test_derive_source_branch_points_at_contains_and_tag_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp) / "origin.git"
            work = Path(tmp) / "work"
            subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
            subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
            subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=work, check=True)
            subprocess.run(["git", "config", "user.name", "CI"], cwd=work, check=True)

            # Commit on main, push, tag v1.8.2-alpha8
            (work / "a.txt").write_text("1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=work, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "c1"], cwd=work, check=True)
            subprocess.run(["git", "branch", "-M", "main"], cwd=work, check=True)
            subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=work, check=True)
            subprocess.run(["git", "tag", "v1.8.2-alpha8"], cwd=work, check=True)

            # Create feat/v2.0.0 ahead of main so main's commit is contained in both branches,
            # while only origin/main points directly at main's tip.
            subprocess.run(["git", "checkout", "-q", "-b", "feat/v2.0.0"], cwd=work, check=True)
            (work / "b.txt").write_text("2\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=work, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "c2"], cwd=work, check=True)
            subprocess.run(["git", "push", "-q", "-u", "origin", "feat/v2.0.0"], cwd=work, check=True)
            subprocess.run(["git", "tag", "v2.0.0-alpha15"], cwd=work, check=True)

            # Checking out v1.8.2-alpha8 (detached): --points-at resolves uniquely to main.
            subprocess.run(["git", "checkout", "-q", "v1.8.2-alpha8"], cwd=work, check=True)
            self.assertEqual(report.derive_source_branch("v1.8.2-alpha8", cwd=str(work)), "main")

            # Checking out v2.0.0-alpha15 (detached): --points-at resolves uniquely to feat/v2.0.0.
            subprocess.run(["git", "checkout", "-q", "v2.0.0-alpha15"], cwd=work, check=True)
            self.assertEqual(report.derive_source_branch("v2.0.0-alpha15", cwd=str(work)), "feat/v2.0.0")

            # Advance main so v1.8.2-alpha8 is now a historical commit shared by both main and feat/v2.0.0:
            # neither --points-at nor unique --contains matches, so it falls back to the tag name.
            subprocess.run(["git", "checkout", "-q", "main"], cwd=work, check=True)
            (work / "c.txt").write_text("3\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=work, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "c3"], cwd=work, check=True)
            subprocess.run(["git", "push", "-q", "origin", "main"], cwd=work, check=True)
            subprocess.run(["git", "checkout", "-q", "v1.8.2-alpha8"], cwd=work, check=True)
            self.assertEqual(report.derive_source_branch("v1.8.2-alpha8", cwd=str(work)), "v1.8.2-alpha8")

    def test_retries_on_503_and_writes_outputs(self):
        _FakeE2EHandler.responses = [
            (503, {"error": "temporarily unavailable"}),
            (
                200,
                {
                    "release": {"id": "crel-zimaos-local-storage-v2.0.0-alpha16"},
                    "bumps": [{"id": "bump-1"}],
                    "jobs": [{"id": "build-1"}],
                    "ignored": False,
                    "deduplicated": False,
                },
            ),
        ]
        result = report.post_component_release(
            f"http://127.0.0.1:{self.port}",
            "ospub_secret_123",
            {"repo": "IceWhaleTech/ZimaOS-LocalStorage", "version": "v2.0.0-alpha16"},
            retries=2,
            retry_delay=0,
            timeout=5,
        )
        self.assertEqual(len(_FakeE2EHandler.requests_seen), 2)
        self.assertEqual(_FakeE2EHandler.requests_seen[0]["path"], "/api/os-builds/component-releases")
        self.assertEqual(_FakeE2EHandler.requests_seen[0]["auth"], "Bearer ospub_secret_123")

        with tempfile.TemporaryDirectory() as tmp:
            out_file = os.path.join(tmp, "github_output.txt")
            outputs = report.write_outputs(result, output_file=out_file)
            self.assertEqual(outputs["release-id"], "crel-zimaos-local-storage-v2.0.0-alpha16")
            self.assertEqual(outputs["bump-count"], "1")
            self.assertEqual(outputs["job-ids"], "build-1")
            content = Path(out_file).read_text(encoding="utf-8")
            self.assertIn("release-id=crel-zimaos-local-storage-v2.0.0-alpha16\n", content)

    def test_fails_fast_on_403_without_retrying_or_leaking_token(self):
        _FakeE2EHandler.responses = [(403, {"error": "repository not allowed"})]
        with self.assertRaises(report.ReportError) as ctx:
            report.post_component_release(
                f"http://127.0.0.1:{self.port}",
                "ospub_never_leak_me",
                {"repo": "IceWhaleTech/Other", "version": "v1.0.0"},
                retries=3,
                retry_delay=0,
                timeout=5,
            )
        self.assertEqual(len(_FakeE2EHandler.requests_seen), 1)
        self.assertIn("HTTP 403", str(ctx.exception))
        self.assertNotIn("ospub_never_leak_me", str(ctx.exception))

    def test_downloads_file_attached_and_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            downloads_path = Path(tmp) / "builtin-downloads.json"
            downloads_data = {
                "amd64": {
                    "url": "https://dl-apac.zimaos.com/modules/zimaos_insights/1.2.3/zimaos_insights-1.2.3-amd64.raw",
                    "mirrors": [
                        "https://casaos.oss-cn-shanghai.aliyuncs.com/IceWhaleTech/ZimaOS-Insights/releases/download/v1.2.3/linux-amd64-zimaos_insights-v1.2.3.raw",
                        "https://dl-enam.zimaos.com/modules/zimaos_insights/1.2.3/zimaos_insights-1.2.3-amd64.raw",
                    ],
                    "sha256": "A" * 64,
                    "signature": "ed25519-sig-amd64",
                },
                "arm64": {
                    "url": "https://dl-apac.zimaos.com/modules/zimaos_insights/1.2.3/zimaos_insights-1.2.3-arm64.raw",
                    "sha256": "b" * 64,
                    "signature": "ed25519-sig-arm64",
                },
            }
            downloads_path.write_text(json.dumps(downloads_data), encoding="utf-8")

            env = {
                "INPUT_PLATFORM_URL": f"http://127.0.0.1:{self.port}",
                "INPUT_PUBLISH_TOKEN": "ospub_test_secret",
                "INPUT_PACKAGE": "zimaos-insights",
                "INPUT_DOWNLOADS_FILE": "builtin-downloads.json",
                "GITHUB_REPOSITORY": "IceWhaleTech/ZimaOS-Insights",
                "GITHUB_REF_NAME": "v1.2.3",
                "GITHUB_SHA": "abc123def456",
            }
            _, _, payload = report.build_payload(env=env, cwd=tmp)
            self.assertEqual(payload["downloads"]["amd64"]["sha256"], "a" * 64)
            self.assertEqual(payload["downloads"]["amd64"]["signature"], "ed25519-sig-amd64")
            self.assertEqual(len(payload["downloads"]["amd64"]["mirrors"]), 2)
            self.assertNotIn("mirrors", payload["downloads"]["arm64"])

            # Without downloads-file, payload omits downloads for backward compatibility
            env_without = dict(env)
            env_without.pop("INPUT_DOWNLOADS_FILE")
            _, _, payload_without = report.build_payload(env=env_without, cwd=tmp)
            self.assertNotIn("downloads", payload_without)

            # Invalid cases fail cleanly
            for name, content in (
                ("empty_obj", "{}"),
                ("bad_arch", json.dumps({"riscv64": {"url": "https://a/b.raw", "sha256": "a" * 64, "signature": "s"}})),
                ("bad_url", json.dumps({"amd64": {"url": "ftp://a/b.raw", "sha256": "a" * 64, "signature": "s"}})),
                ("bad_sha", json.dumps({"amd64": {"url": "https://a/b.raw", "sha256": "short", "signature": "s"}})),
                ("empty_sig", json.dumps({"amd64": {"url": "https://a/b.raw", "sha256": "a" * 64, "signature": "  "}})),
                ("bad_mirror", json.dumps({"amd64": {"url": "https://a/b.raw", "mirrors": ["not-a-url"], "sha256": "a" * 64, "signature": "s"}})),
            ):
                with self.subTest(case=name):
                    bad_file = Path(tmp) / f"bad-{name}.json"
                    bad_file.write_text(content, encoding="utf-8")
                    with self.assertRaises(report.ReportError):
                        report.load_downloads_file(str(bad_file))

            with self.assertRaisesRegex(report.ReportError, "not found or empty"):
                report.load_downloads_file(str(Path(tmp) / "missing.json"))


if __name__ == "__main__":
    unittest.main()
