import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

SOURCE = Path(__file__).parents[1] / "actions/publish-developer-release/publish.py"
spec = importlib.util.spec_from_file_location("publish_dev_release", SOURCE)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class DeveloperAPIHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data, code=200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self):
        if self.headers.get("Authorization") != "Bearer zdev_test_secret_token":
            self.reply({"error": "unauthorized", "message": "Invalid token"}, 401)
            return False
        return True

    def do_POST(self):
        fx = self.server.fixture
        fx["requests"].append((self.command, self.path))
        if fx.get("redirect"):
            self.send_response(307)
            self.send_header("Location", fx["redirect"])
            self.end_headers()
            return
        if not self._check_auth():
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b""

        if self.path == "/api/v1/apps/zimaos_demo/releases":
            fx["create_body"] = json.loads(raw.decode("utf-8"))
            return self.reply({"release": {"id": "rel_test01", "status": "draft"}}, 201)

        if self.path == "/api/v1/releases/rel_test01/validate":
            if fx["admission_passed"]:
                return self.reply(
                    {
                        "report": {
                            "id": "adm_01",
                            "passed": True,
                            "risk_level": "low",
                            "summary": "All 5 admission layers passed",
                            "checks": [
                                {"layer": "L1", "code": "squashfs_magic", "status": "pass", "message": "Valid SquashFS"},
                                {"layer": "L3", "code": "manifest_v1", "status": "pass", "message": "Manifest valid"},
                            ],
                        }
                    }
                )
            return self.reply(
                {
                    "report": {
                        "id": "adm_02",
                        "passed": False,
                        "risk_level": "high",
                        "summary": "Admission failed",
                        "checks": [
                            {"layer": "L2", "code": "path_blacklist", "status": "fail", "message": "Forbidden /usr/bin/sudo"},
                        ],
                    }
                }
            )

        if self.path == "/api/v1/releases/rel_test01/submit":
            return self.reply({"release": {"id": "rel_test01", "status": "pending_review"}}, 200)

        self.reply({"error": "not_found"}, 404)

    def do_PUT(self):
        fx = self.server.fixture
        fx["requests"].append((self.command, self.path))
        if not self._check_auth():
            return
        length = int(self.headers.get("Content-Length", "0"))
        data = self.rfile.read(length)
        arch = self.path.rsplit("/", 1)[-1]
        fx["uploads"][arch] = data
        sha = fx.get("override_sha") or hashlib.sha256(data).hexdigest()
        self.reply(
            {
                "artifact": {
                    "id": f"art_{arch}",
                    "arch": arch,
                    "sha256": sha,
                    "size_bytes": len(data),
                }
            }
        )


class PublishDeveloperReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.manifest = self.root / "zimaos_demo.json"
        self.manifest.write_text(
            json.dumps({"schema_version": 1, "name": "zimaos_demo", "version": "1.2.3"}),
            encoding="utf-8",
        )
        self.amd64_raw = self.root / "zimaos_demo-1.2.3-amd64.raw"
        self.amd64_raw.write_bytes(b"hsqs-amd64-fixture")
        self.arm64_raw = self.root / "zimaos_demo-1.2.3-arm64.raw"
        self.arm64_raw.write_bytes(b"hsqs-arm64-fixture")

        self.outputs_file = self.root / "outputs"
        self.summary_file = self.root / "summary"

        self.fixture = {"requests": [], "uploads": {}, "admission_passed": True}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), DeveloperAPIHandler)
        self.server.fixture = self.fixture
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.tmp.cleanup()

    def base_env(self, **overrides):
        env = {
            "INPUT_DEVELOPERS_URL": f"http://127.0.0.1:{self.server.server_port}",
            "INPUT_PUBLISH_TOKEN": "zdev_test_secret_token",
            "INPUT_APP_ID": "zimaos_demo",
            "INPUT_VERSION": "v1.2.3",
            "INPUT_CHANNEL": "beta",
            "INPUT_MANIFEST_PATH": str(self.manifest),
            "INPUT_AMD64_RAW": str(self.amd64_raw),
            "INPUT_ARM64_RAW": str(self.arm64_raw),
            "INPUT_MIN_OS_VERSION": ">=2.0.0",
            "INPUT_CHANGELOG": "Initial beta release",
            "INPUT_SUBMIT": "true",
            "INPUT_TIMEOUT": "30",
            "GITHUB_OUTPUT": str(self.outputs_file),
            "GITHUB_STEP_SUMMARY": str(self.summary_file),
        }
        env.update(overrides)
        return env

    def parse_outputs(self):
        if not self.outputs_file.exists():
            return {}
        return dict(line.split("=", 1) for line in self.outputs_file.read_text(encoding="utf-8").splitlines())

    def run_publish(self, env):
        with patch.dict(os.environ, env, clear=True), patch("sys.stdout", new_callable=io.StringIO) as out:
            module.main()
            return out.getvalue()

    def test_full_release_upload_validate_and_submit_flow(self):
        stdout = self.run_publish(self.base_env())
        self.assertEqual(
            self.fixture["requests"],
            [
                ("POST", "/api/v1/apps/zimaos_demo/releases"),
                ("PUT", "/api/v1/releases/rel_test01/artifacts/amd64"),
                ("PUT", "/api/v1/releases/rel_test01/artifacts/arm64"),
                ("POST", "/api/v1/releases/rel_test01/validate"),
                ("POST", "/api/v1/releases/rel_test01/submit"),
            ],
        )
        self.assertEqual(self.fixture["create_body"]["version"], "1.2.3")
        self.assertEqual(self.fixture["create_body"]["channel"], "beta")
        self.assertEqual(self.fixture["create_body"]["min_os_version"], ">=2.0.0")
        self.assertEqual(self.fixture["create_body"]["changelog"], "Initial beta release")
        self.assertEqual(self.fixture["create_body"]["payload"]["manifest"]["name"], "zimaos_demo")
        self.assertEqual(self.fixture["uploads"]["amd64"], b"hsqs-amd64-fixture")
        self.assertEqual(self.fixture["uploads"]["arm64"], b"hsqs-arm64-fixture")

        outputs = self.parse_outputs()
        self.assertEqual(outputs["release-id"], "rel_test01")
        self.assertEqual(outputs["status"], "pending_review")
        self.assertEqual(outputs["admission-passed"], "true")
        self.assertNotIn("zdev_test_secret_token", stdout + self.summary_file.read_text(encoding="utf-8"))

    def test_submit_false_leaves_draft_without_calling_submit(self):
        self.run_publish(self.base_env(INPUT_ARM64_RAW="", INPUT_SUBMIT="false"))
        self.assertNotIn(("POST", "/api/v1/releases/rel_test01/submit"), self.fixture["requests"])
        outputs = self.parse_outputs()
        self.assertEqual(outputs["status"], "draft")
        self.assertEqual(outputs["admission-passed"], "true")

    def test_admission_failure_reports_checks_and_does_not_submit(self):
        self.fixture["admission_passed"] = False
        with self.assertRaisesRegex(module.PublishError, "path_blacklist"):
            self.run_publish(self.base_env(INPUT_ARM64_RAW=""))
        self.assertNotIn(("POST", "/api/v1/releases/rel_test01/submit"), self.fixture["requests"])
        outputs = self.parse_outputs()
        self.assertEqual(outputs["release-id"], "rel_test01")
        self.assertEqual(outputs["admission-passed"], "false")

    def test_remote_sha256_mismatch_fails(self):
        self.fixture["override_sha"] = "f" * 64
        with self.assertRaisesRegex(module.PublishError, "SHA-256 mismatch"):
            self.run_publish(self.base_env(INPUT_ARM64_RAW=""))

    def test_redirects_and_missing_artifacts_are_rejected(self):
        self.fixture["redirect"] = "https://other.invalid/steal"
        with self.assertRaisesRegex(module.PublishError, "redirects are not allowed"):
            self.run_publish(self.base_env())

        self.fixture["redirect"] = None
        with self.assertRaisesRegex(module.PublishError, "at least one of amd64-raw or arm64-raw"):
            self.run_publish(self.base_env(INPUT_AMD64_RAW="", INPUT_ARM64_RAW=""))


if __name__ == "__main__":
    unittest.main()
