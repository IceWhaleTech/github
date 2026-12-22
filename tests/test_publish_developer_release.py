import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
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

        if self.path == "/api/v1/apps/zimaos_demo/icon":
            fx["icon_uploads"].append(
                {
                    "content_type": self.headers.get("Content-Type"),
                    "content_length": self.headers.get("Content-Length"),
                    "body": raw,
                }
            )
            err = fx.get("icon_error")
            if err:
                return self.reply(err[1], err[0])
            return self.reply(
                {
                    "icon_url": fx.get("icon_url", "https://dl.example.com/assets/icons/zimaos_demo/abc123.png"),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "unchanged": bool(fx.get("icon_unchanged", False)),
                },
                200,
            )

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

        self.fixture = {"requests": [], "uploads": {}, "icon_uploads": [], "admission_passed": True}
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

    def _build_squashfs(self, files_map, filename="app.raw"):
        if not shutil.which("mksquashfs"):
            self.skipTest("mksquashfs is not installed")
        fs_root = self.root / f"sqroot_{filename}"
        fs_root.mkdir(parents=True, exist_ok=True)
        for rel_path, content in files_map.items():
            target = fs_root / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        out_raw = self.root / filename
        subprocess.run(["mksquashfs", str(fs_root), str(out_raw), "-noappend", "-quiet"], check=True)
        return out_raw

    PNG_SAMPLE = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRsample"
    SVG_SAMPLE = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"></svg>'
    WEBP_SAMPLE = b"RIFF\x18\x00\x00\x00WEBPVP8 sample"
    JPEG_SAMPLE = b"\xff\xd8\xff\xe0\x00\x10JFIFsample"

    def test_explicit_icon_path_png_and_svg_succeed(self):
        png_path = self.root / "logo.png"
        png_path.write_bytes(self.PNG_SAMPLE)
        self.fixture["icon_url"] = "https://cdn.example/icon.png"

        stdout = self.run_publish(self.base_env(INPUT_ARM64_RAW="", INPUT_ICON_PATH=str(png_path)))
        self.assertEqual(
            self.fixture["requests"],
            [
                ("POST", "/api/v1/apps/zimaos_demo/releases"),
                ("PUT", "/api/v1/releases/rel_test01/artifacts/amd64"),
                ("POST", "/api/v1/releases/rel_test01/validate"),
                ("POST", "/api/v1/apps/zimaos_demo/icon"),
                ("POST", "/api/v1/releases/rel_test01/submit"),
            ],
        )
        upload = self.fixture["icon_uploads"][0]
        self.assertEqual(upload["content_type"], "image/png")
        self.assertEqual(upload["content_length"], str(len(self.PNG_SAMPLE)))
        self.assertEqual(upload["body"], self.PNG_SAMPLE)
        outputs = self.parse_outputs()
        self.assertEqual(outputs["icon-url"], "https://cdn.example/icon.png")
        summary = self.summary_file.read_text(encoding="utf-8")
        self.assertIn("`synced`", summary)
        self.assertIn("Icon synced", stdout)

        # Also test SVG
        self.fixture["requests"].clear()
        self.fixture["icon_uploads"].clear()
        svg_path = self.root / "logo.svg"
        svg_path.write_bytes(b"\xef\xbb\xbf  " + self.SVG_SAMPLE)
        self.run_publish(self.base_env(INPUT_ARM64_RAW="", INPUT_ICON_PATH=str(svg_path)))
        self.assertEqual(self.fixture["icon_uploads"][0]["content_type"], "image/svg+xml")

    def test_explicit_icon_path_invalid_or_oversized_fails_fast(self):
        with self.assertRaisesRegex(module.PublishError, "not a regular file"):
            self.run_publish(self.base_env(INPUT_ICON_PATH=str(self.root / "missing.png")))
        self.assertEqual(self.fixture["requests"], [])

        bad_fmt = self.root / "bad.png"
        bad_fmt.write_bytes(b"not-actually-a-png")
        with self.assertRaisesRegex(module.PublishError, "Unsupported or invalid icon format"):
            self.run_publish(self.base_env(INPUT_ICON_PATH=str(bad_fmt)))
        self.assertEqual(self.fixture["requests"], [])

        huge = self.root / "huge.png"
        huge.write_bytes(self.PNG_SAMPLE + b"\x00" * (2 * 1024 * 1024))
        with self.assertRaisesRegex(module.PublishError, "exceeds"):
            self.run_publish(self.base_env(INPUT_ICON_PATH=str(huge)))
        self.assertEqual(self.fixture["requests"], [])

    def test_manifest_v1_auto_extract_and_path_traversal_rejection(self):
        raw_path = self._build_squashfs(
            {
                "usr/share/casaos/www/modules/zimaos_demo/icon.svg": self.SVG_SAMPLE,
                "usr/share/casaos/www/modules/shared_ui/appicon.webp": self.WEBP_SAMPLE,
            },
            "v1_icons.raw",
        )
        # Prefer "main" entry over alphabetically earlier entry
        self.manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "zimaos_demo",
                    "entries": {
                        "admin": {"icon": "content:/admin.svg"},
                        "main": {"icon": "content:/icon.svg"},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.run_publish(self.base_env(INPUT_AMD64_RAW=str(raw_path), INPUT_ARM64_RAW=""))
        self.assertEqual(len(self.fixture["icon_uploads"]), 1)
        self.assertEqual(self.fixture["icon_uploads"][0]["content_type"], "image/svg+xml")
        self.assertEqual(self.fixture["icon_uploads"][0]["body"], self.SVG_SAMPLE)

        # /modules/<pkg>/<rel> mapping with sorted non-main fallback
        self.fixture["icon_uploads"].clear()
        self.manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "zimaos_demo",
                    "entries": {
                        "ui": {"icon": "/modules/shared_ui/appicon.webp"},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.run_publish(self.base_env(INPUT_AMD64_RAW=str(raw_path), INPUT_ARM64_RAW=""))
        self.assertEqual(self.fixture["icon_uploads"][0]["content_type"], "image/webp")
        self.assertEqual(self.fixture["icon_uploads"][0]["body"], self.WEBP_SAMPLE)

        # Reject path traversal before making API requests
        for unsafe_decl in (
            "content:/../../etc/passwd",
            "content://etc/passwd",
            "content:/",
            "/modules/bad.pkg/icon.svg",
            "/modules/zimaos_demo/../../etc/passwd",
        ):
            with self.subTest(unsafe_decl=unsafe_decl):
                self.fixture["requests"].clear()
                self.manifest.write_text(
                    json.dumps({"schema_version": 1, "entries": {"main": {"icon": unsafe_decl}}}),
                    encoding="utf-8",
                )
                with self.assertRaises(module.PublishError):
                    self.run_publish(self.base_env(INPUT_AMD64_RAW=str(raw_path), INPUT_ARM64_RAW=""))
                self.assertEqual(self.fixture["requests"], [])

    def test_legacy_ui_icon_auto_extract(self):
        raw_path = self._build_squashfs(
            {"usr/share/casaos/www/modules/zimaos_demo/legacy.jpg": self.JPEG_SAMPLE},
            "legacy.raw",
        )
        self.manifest.write_text(
            json.dumps({"name": "zimaos_demo", "ui": {"icon": "content:/legacy.jpg"}}),
            encoding="utf-8",
        )
        self.run_publish(self.base_env(INPUT_AMD64_RAW=str(raw_path), INPUT_ARM64_RAW=""))
        self.assertEqual(len(self.fixture["icon_uploads"]), 1)
        self.assertEqual(self.fixture["icon_uploads"][0]["content_type"], "image/jpeg")
        self.assertEqual(self.fixture["icon_uploads"][0]["body"], self.JPEG_SAMPLE)

    def test_sync_icon_false_skips_all_icon_uploads(self):
        png_path = self.root / "logo.png"
        png_path.write_bytes(self.PNG_SAMPLE)
        self.manifest.write_text(
            json.dumps({"schema_version": 1, "entries": {"main": {"icon": "content:/icon.svg"}}}),
            encoding="utf-8",
        )
        self.run_publish(
            self.base_env(INPUT_ARM64_RAW="", INPUT_ICON_PATH=str(png_path), INPUT_SYNC_ICON="false")
        )
        self.assertEqual(self.fixture["icon_uploads"], [])
        self.assertEqual(self.parse_outputs()["icon-url"], "")
        self.assertIn("`skipped`", self.summary_file.read_text(encoding="utf-8"))

    def test_graceful_fallback_when_icon_missing_external_or_no_unsquashfs(self):
        raw_path = self._build_squashfs({"usr/share/casaos/www/modules/zimaos_demo/other.txt": b"hi"}, "noicon.raw")
        self.manifest.write_text(
            json.dumps({"schema_version": 1, "entries": {"main": {"icon": "content:/missing.svg"}}}),
            encoding="utf-8",
        )
        stdout = self.run_publish(self.base_env(INPUT_AMD64_RAW=str(raw_path), INPUT_ARM64_RAW=""))
        self.assertEqual(self.fixture["icon_uploads"], [])
        self.assertIn("Warning:", stdout)
        self.assertEqual(self.parse_outputs()["icon-url"], "")

        # External URL skips cleanly
        self.manifest.write_text(
            json.dumps({"schema_version": 1, "entries": {"main": {"icon": "https://cdn.example/logo.png"}}}),
            encoding="utf-8",
        )
        stdout = self.run_publish(self.base_env(INPUT_AMD64_RAW=str(raw_path), INPUT_ARM64_RAW=""))
        self.assertIn("external icon URL", stdout)
        self.assertEqual(self.fixture["icon_uploads"], [])

        # Missing unsquashfs skips cleanly
        self.manifest.write_text(
            json.dumps({"schema_version": 1, "entries": {"main": {"icon": "content:/icon.svg"}}}),
            encoding="utf-8",
        )
        with patch("shutil.which", return_value=None):
            stdout = self.run_publish(self.base_env(INPUT_AMD64_RAW=str(raw_path), INPUT_ARM64_RAW=""))
        self.assertIn("unsquashfs is not installed", stdout)
        self.assertEqual(self.fixture["icon_uploads"], [])

    def test_icon_not_uploaded_when_admission_validation_fails(self):
        png_path = self.root / "logo.png"
        png_path.write_bytes(self.PNG_SAMPLE)
        self.fixture["admission_passed"] = False
        with self.assertRaisesRegex(module.PublishError, "path_blacklist"):
            self.run_publish(self.base_env(INPUT_ARM64_RAW="", INPUT_ICON_PATH=str(png_path)))
        self.assertEqual(self.fixture["icon_uploads"], [])
        self.assertEqual(self.parse_outputs()["icon-url"], "")

    def test_unchanged_icon_and_token_redaction_on_icon_error(self):
        png_path = self.root / "logo.png"
        png_path.write_bytes(self.PNG_SAMPLE)
        self.fixture["icon_unchanged"] = True
        self.fixture["icon_url"] = "https://cdn.example/unchanged.png"
        stdout = self.run_publish(self.base_env(INPUT_ARM64_RAW="", INPUT_ICON_PATH=str(png_path)))
        self.assertEqual(self.parse_outputs()["icon-url"], "https://cdn.example/unchanged.png")
        summary = self.summary_file.read_text(encoding="utf-8")
        self.assertIn("`unchanged`", summary)
        self.assertNotIn("zdev_test_secret_token", stdout + summary)

        # Icon HTTP error redacts token and aborts before submit
        self.fixture["requests"].clear()
        self.fixture["icon_error"] = (
            400,
            {"error": "unsafe_svg", "message": "Token leak check zdev_test_secret_token"},
        )
        with self.assertRaises(module.PublishError) as ctx:
            self.run_publish(self.base_env(INPUT_ARM64_RAW="", INPUT_ICON_PATH=str(png_path)))
        self.assertNotIn("zdev_test_secret_token", str(ctx.exception))
        self.assertIn("[redacted]", str(ctx.exception))
        self.assertNotIn(("POST", "/api/v1/releases/rel_test01/submit"), self.fixture["requests"])


if __name__ == "__main__":
    unittest.main()
