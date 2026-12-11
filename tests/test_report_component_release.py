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


if __name__ == "__main__":
    unittest.main()
