import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.parse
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

    def do_GET(self):
        fx = self.server.fixture
        fx["requests"].append((self.command, self.path))
        if not self._check_auth():
            return
        if self.path == "/api/v1/apps/zimaos_demo":
            return self.reply({"app": {"id": "zimaos_demo"}, "releases": fx.get("existing_releases", [])})
        self.reply({"error": "not_found"}, 404)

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
            create_err = fx.get("create_error")
            if create_err:
                return self.reply(create_err[1], create_err[0])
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

        mp_start = re.fullmatch(r"/api/v1/releases/rel_test01/artifacts/(amd64|arm64)/multipart/start", self.path)
        if mp_start:
            arch = mp_start.group(1)
            body = json.loads(raw.decode("utf-8")) if raw else {}
            upload_id = f"mpu_{arch}_1"
            staging_key = f"staging/zimaos_demo/rel_test01/{arch}/u1.raw"
            fx.setdefault("multiparts", {})[upload_id] = {
                "arch": arch,
                "staging_key": staging_key,
                "expected_sha256": body.get("expected_sha256", ""),
                "parts": {},
            }
            return self.reply(
                {
                    "upload_id": upload_id,
                    "staging_key": staging_key,
                    "part_size_bytes": fx.get("multipart_server_part_size", 16 * 1024 * 1024),
                    "max_part_size_bytes": fx.get("multipart_server_max_part_size", 64 * 1024 * 1024),
                },
                201,
            )

        mp_complete = re.fullmatch(
            r"/api/v1/releases/rel_test01/artifacts/(amd64|arm64)/multipart/([^/]+)/complete",
            self.path,
        )
        if mp_complete:
            arch = mp_complete.group(1)
            upload_id = urllib.parse.unquote(mp_complete.group(2))
            body = json.loads(raw.decode("utf-8")) if raw else {}
            state = fx.get("multiparts", {}).get(upload_id)
            if not state or state["staging_key"] != body.get("staging_key"):
                return self.reply({"error": "invalid_staging_key", "message": "Invalid multipart state"}, 400)
            req_parts = body.get("parts") or []
            assembled = bytearray()
            for item in sorted(req_parts, key=lambda p: p["part_number"]):
                pnum = item["part_number"]
                stored = state["parts"].get(pnum)
                if not stored or stored["etag"] != item["etag"]:
                    return self.reply({"error": "invalid_parts", "message": f"Part {pnum} mismatch"}, 400)
                assembled.extend(stored["data"])
            data = bytes(assembled)
            fx["uploads"][arch] = data
            sha = fx.get("override_sha") or hashlib.sha256(data).hexdigest()
            return self.reply(
                {
                    "artifact": {
                        "id": f"art_{arch}",
                        "arch": arch,
                        "sha256": sha,
                        "size_bytes": len(data),
                    }
                },
                200,
            )

        self.reply({"error": "not_found"}, 404)

    def do_PUT(self):
        fx = self.server.fixture
        fx["requests"].append((self.command, self.path))
        if not self._check_auth():
            return
        length = int(self.headers.get("Content-Length", "0"))
        data = self.rfile.read(length)
        split = urllib.parse.urlsplit(self.path)
        mp_part = re.fullmatch(
            r"/api/v1/releases/rel_test01/artifacts/(amd64|arm64)/multipart/([^/]+)/parts/([0-9]+)",
            split.path,
        )
        if mp_part:
            upload_id = urllib.parse.unquote(mp_part.group(2))
            part_num = int(mp_part.group(3))
            query_key = urllib.parse.parse_qs(split.query).get("key", [""])[0]
            state = fx.get("multiparts", {}).get(upload_id)
            if not state or state["staging_key"] != query_key:
                return self.reply({"error": "invalid_staging_key", "message": "Invalid key"}, 400)
            part_errors = fx.get("multipart_part_errors", {})
            if part_num in part_errors and part_errors[part_num]:
                code, err_payload = part_errors[part_num].pop(0)
                return self.reply(err_payload, code)
            etag = hashlib.md5(data).hexdigest()
            state["parts"][part_num] = {"data": data, "etag": etag}
            return self.reply({"part_number": part_num, "etag": etag, "size_bytes": len(data)}, 200)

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

    def do_DELETE(self):
        fx = self.server.fixture
        fx["requests"].append((self.command, self.path))
        if not self._check_auth():
            return
        split = urllib.parse.urlsplit(self.path)
        mp_abort = re.fullmatch(
            r"/api/v1/releases/rel_test01/artifacts/(amd64|arm64)/multipart/([^/]+)",
            split.path,
        )
        if mp_abort:
            upload_id = urllib.parse.unquote(mp_abort.group(2))
            query_key = urllib.parse.parse_qs(split.query).get("key", [""])[0]
            fx.setdefault("aborted_multiparts", []).append((upload_id, query_key))
            fx.get("multiparts", {}).pop(upload_id, None)
            return self.reply({"aborted": True}, 200)
        self.reply({"error": "not_found"}, 404)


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

    def test_channel_auto_derivation(self):
        cases = [
            ("v1.2.3-alpha.1", "dev"),
            ("1.2.3-dev.20261222", "dev"),
            ("1.2.3-beta.1", "beta"),
            ("1.2.3-rc.2", "beta"),
            ("v1.2.3", "beta"),
            ("1.2.3+dev.build1", "beta"),
        ]
        for ver, expected_channel in cases:
            with self.subTest(version=ver):
                self.fixture["create_body"] = None
                self.run_publish(
                    self.base_env(INPUT_ARM64_RAW="", INPUT_VERSION=ver, INPUT_CHANNEL="auto")
                )
                self.assertEqual(self.fixture["create_body"]["channel"], expected_channel)
                self.assertEqual(self.parse_outputs()["idempotent-skip"], "false")

    def test_changelog_file_and_external_mirrors_json(self):
        notes = self.root / "RELEASE_NOTES.md"
        notes.write_text("  - Fix icon sync\n- Support arm64  \n", encoding="utf-8")
        mirrors = json.dumps(
            {
                "amd64": ["https://github.com/IceWhaleTech/app/releases/download/v1.2.3/app-amd64.raw"],
                "arm64": ["http://mirror.local/app-arm64.raw"],
            }
        )
        self.run_publish(
            self.base_env(
                INPUT_ARM64_RAW="",
                INPUT_CHANGELOG="",
                INPUT_CHANGELOG_FILE=str(notes),
                INPUT_EXTERNAL_MIRRORS_JSON=mirrors,
            )
        )
        self.assertEqual(self.fixture["create_body"]["changelog"], "- Fix icon sync\n- Support arm64")
        self.assertEqual(
            self.fixture["create_body"]["external_mirrors"],
            {
                "amd64": ["https://github.com/IceWhaleTech/app/releases/download/v1.2.3/app-amd64.raw"],
                "arm64": ["http://mirror.local/app-arm64.raw"],
            },
        )

        # Mutual exclusion & invalid inputs fail before API requests
        self.fixture["requests"].clear()
        with self.assertRaisesRegex(module.PublishError, "at most one"):
            self.run_publish(
                self.base_env(INPUT_CHANGELOG="inline", INPUT_CHANGELOG_FILE=str(notes))
            )
        with self.assertRaisesRegex(module.PublishError, "not a regular file"):
            self.run_publish(
                self.base_env(INPUT_CHANGELOG="", INPUT_CHANGELOG_FILE=str(self.root / "missing.md"))
            )
        for bad_mirrors in ("not-json", "[]", '{"amd64":[]}', '{"amd64":["ftp://bad.invalid/a"]}'):
            with self.subTest(bad_mirrors=bad_mirrors):
                with self.assertRaises(module.PublishError):
                    self.run_publish(self.base_env(INPUT_EXTERNAL_MIRRORS_JSON=bad_mirrors))
        self.assertEqual(self.fixture["requests"], [])

    def test_409_release_exists_idempotent_recovery(self):
        png_path = self.root / "logo.png"
        png_path.write_bytes(self.PNG_SAMPLE)
        self.fixture["create_error"] = (409, {"error": "release_exists", "message": "already exists"})
        self.fixture["icon_url"] = "https://cdn.example/idempotent.png"

        # 1. Existing pending_review/published skips artifact upload & submit, still syncs icon
        self.fixture["existing_releases"] = [
            {
                "id": "rel_test01",
                "version": "1.2.3",
                "channel": "beta",
                "status": "published",
                "latest_admission_report": {"passed": True, "checks": []},
            }
        ]
        self.run_publish(self.base_env(INPUT_ARM64_RAW="", INPUT_ICON_PATH=str(png_path)))
        self.assertEqual(
            self.fixture["requests"],
            [
                ("POST", "/api/v1/apps/zimaos_demo/releases"),
                ("GET", "/api/v1/apps/zimaos_demo"),
                ("POST", "/api/v1/apps/zimaos_demo/icon"),
            ],
        )
        outputs = self.parse_outputs()
        self.assertEqual(outputs["release-id"], "rel_test01")
        self.assertEqual(outputs["status"], "published")
        self.assertEqual(outputs["admission-passed"], "true")
        self.assertEqual(outputs["icon-url"], "https://cdn.example/idempotent.png")
        self.assertEqual(outputs["idempotent-skip"], "true")
        self.assertIn("Idempotent skip: `true`", self.summary_file.read_text(encoding="utf-8"))

        # 2. Existing draft/rejected resumes upload -> validate -> icon -> submit
        self.fixture["requests"].clear()
        self.fixture["icon_uploads"].clear()
        self.outputs_file.unlink(missing_ok=True)
        self.fixture["existing_releases"] = [
            {"id": "rel_test01", "version": "1.2.3", "channel": "beta", "status": "rejected"}
        ]
        self.run_publish(self.base_env(INPUT_ARM64_RAW="", INPUT_ICON_PATH=str(png_path)))
        self.assertEqual(
            self.fixture["requests"],
            [
                ("POST", "/api/v1/apps/zimaos_demo/releases"),
                ("GET", "/api/v1/apps/zimaos_demo"),
                ("PUT", "/api/v1/releases/rel_test01/artifacts/amd64"),
                ("POST", "/api/v1/releases/rel_test01/validate"),
                ("POST", "/api/v1/apps/zimaos_demo/icon"),
                ("POST", "/api/v1/releases/rel_test01/submit"),
            ],
        )
        outputs = self.parse_outputs()
        self.assertEqual(outputs["status"], "pending_review")
        self.assertEqual(outputs["idempotent-skip"], "false")

        # 3. Existing yanked release rejects clearly
        self.fixture["existing_releases"] = [
            {"id": "rel_test01", "version": "1.2.3", "channel": "beta", "status": "yanked"}
        ]
        with self.assertRaisesRegex(module.PublishError, "non-editable status 'yanked'"):
            self.run_publish(self.base_env(INPUT_ARM64_RAW=""))

    def test_content_full_modules_prefix_and_traversal_rejection(self):
        raw_path = self._build_squashfs(
            {"usr/share/casaos/www/modules/zimaos_insights/icon.svg": self.SVG_SAMPLE},
            "full_prefix.raw",
        )
        self.manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "entries": {"main": {"icon": "content:/usr/share/casaos/www/modules/zimaos_insights/icon.svg"}},
                }
            ),
            encoding="utf-8",
        )
        self.run_publish(self.base_env(INPUT_AMD64_RAW=str(raw_path), INPUT_ARM64_RAW=""))
        self.assertEqual(len(self.fixture["icon_uploads"]), 1)
        self.assertEqual(self.fixture["icon_uploads"][0]["body"], self.SVG_SAMPLE)

        # Traversal under full prefix still rejected
        self.fixture["requests"].clear()
        self.manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "entries": {"main": {"icon": "content:/usr/share/casaos/www/modules/../../etc/passwd"}},
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(module.PublishError):
            self.run_publish(self.base_env(INPUT_AMD64_RAW=str(raw_path), INPUT_ARM64_RAW=""))
        self.assertEqual(self.fixture["requests"], [])
        outputs = self.parse_outputs()
        self.assertEqual(outputs["status"], "draft")
        self.assertEqual(outputs["admission-passed"], "true")

    def test_admission_failure_reports_checks_and_does_not_submit(self):
        self.fixture["admission_passed"] = False
        with self.assertRaisesRegex(module.PublishError, "path_blacklist"):
            self.run_publish(self.base_env(INPUT_ARM64_RAW=""))
        self.assertNotIn(("POST", "/api/v1/releases/rel_test01/submit"), self.fixture["requests"])

    def test_channel_auto_derivation(self):
        cases = [
            ("v1.2.3-alpha.1", "dev"),
            ("1.2.3-dev.20261222", "dev"),
            ("1.2.3-beta.1", "beta"),
            ("1.2.3-rc.2", "beta"),
            ("v1.2.3", "beta"),
            ("1.2.3+dev.build1", "beta"),
        ]
        for ver, expected_channel in cases:
            with self.subTest(version=ver):
                self.fixture["create_body"] = None
                self.run_publish(
                    self.base_env(INPUT_ARM64_RAW="", INPUT_VERSION=ver, INPUT_CHANNEL="auto")
                )
                self.assertEqual(self.fixture["create_body"]["channel"], expected_channel)
                self.assertEqual(self.parse_outputs()["idempotent-skip"], "false")

    def test_changelog_file_and_external_mirrors_json(self):
        notes = self.root / "RELEASE_NOTES.md"
        notes.write_text("  - Fix icon sync\n- Support arm64  \n", encoding="utf-8")
        mirrors = json.dumps(
            {
                "amd64": ["https://github.com/IceWhaleTech/app/releases/download/v1.2.3/app-amd64.raw"],
                "arm64": ["http://mirror.local/app-arm64.raw"],
            }
        )
        self.run_publish(
            self.base_env(
                INPUT_ARM64_RAW="",
                INPUT_CHANGELOG="",
                INPUT_CHANGELOG_FILE=str(notes),
                INPUT_EXTERNAL_MIRRORS_JSON=mirrors,
            )
        )
        self.assertEqual(self.fixture["create_body"]["changelog"], "- Fix icon sync\n- Support arm64")
        self.assertEqual(
            self.fixture["create_body"]["external_mirrors"],
            {
                "amd64": ["https://github.com/IceWhaleTech/app/releases/download/v1.2.3/app-amd64.raw"],
                "arm64": ["http://mirror.local/app-arm64.raw"],
            },
        )

        # Mutual exclusion & invalid inputs fail before API requests
        self.fixture["requests"].clear()
        with self.assertRaisesRegex(module.PublishError, "at most one"):
            self.run_publish(
                self.base_env(INPUT_CHANGELOG="inline", INPUT_CHANGELOG_FILE=str(notes))
            )
        with self.assertRaisesRegex(module.PublishError, "not a regular file"):
            self.run_publish(
                self.base_env(INPUT_CHANGELOG="", INPUT_CHANGELOG_FILE=str(self.root / "missing.md"))
            )
        for bad_mirrors in ("not-json", "[]", '{"amd64":[]}', '{"amd64":["ftp://bad.invalid/a"]}'):
            with self.subTest(bad_mirrors=bad_mirrors):
                with self.assertRaises(module.PublishError):
                    self.run_publish(self.base_env(INPUT_EXTERNAL_MIRRORS_JSON=bad_mirrors))
        self.assertEqual(self.fixture["requests"], [])

    def test_409_release_exists_idempotent_recovery(self):
        png_path = self.root / "logo.png"
        png_path.write_bytes(self.PNG_SAMPLE)
        self.fixture["create_error"] = (409, {"error": "release_exists", "message": "already exists"})
        self.fixture["icon_url"] = "https://cdn.example/idempotent.png"

        # 1. Existing pending_review/published skips artifact upload & submit, still syncs icon
        self.fixture["existing_releases"] = [
            {
                "id": "rel_test01",
                "version": "1.2.3",
                "channel": "beta",
                "status": "published",
                "latest_admission_report": {"passed": True, "checks": []},
            }
        ]
        self.run_publish(self.base_env(INPUT_ARM64_RAW="", INPUT_ICON_PATH=str(png_path)))
        self.assertEqual(
            self.fixture["requests"],
            [
                ("POST", "/api/v1/apps/zimaos_demo/releases"),
                ("GET", "/api/v1/apps/zimaos_demo"),
                ("POST", "/api/v1/apps/zimaos_demo/icon"),
            ],
        )
        outputs = self.parse_outputs()
        self.assertEqual(outputs["release-id"], "rel_test01")
        self.assertEqual(outputs["status"], "published")
        self.assertEqual(outputs["admission-passed"], "true")
        self.assertEqual(outputs["icon-url"], "https://cdn.example/idempotent.png")
        self.assertEqual(outputs["idempotent-skip"], "true")
        self.assertIn("Idempotent skip: `true`", self.summary_file.read_text(encoding="utf-8"))

        # 2. Existing draft/rejected resumes upload -> validate -> icon -> submit
        self.fixture["requests"].clear()
        self.fixture["icon_uploads"].clear()
        self.outputs_file.unlink(missing_ok=True)
        self.fixture["existing_releases"] = [
            {"id": "rel_test01", "version": "1.2.3", "channel": "beta", "status": "rejected"}
        ]
        self.run_publish(self.base_env(INPUT_ARM64_RAW="", INPUT_ICON_PATH=str(png_path)))
        self.assertEqual(
            self.fixture["requests"],
            [
                ("POST", "/api/v1/apps/zimaos_demo/releases"),
                ("GET", "/api/v1/apps/zimaos_demo"),
                ("PUT", "/api/v1/releases/rel_test01/artifacts/amd64"),
                ("POST", "/api/v1/releases/rel_test01/validate"),
                ("POST", "/api/v1/apps/zimaos_demo/icon"),
                ("POST", "/api/v1/releases/rel_test01/submit"),
            ],
        )
        outputs = self.parse_outputs()
        self.assertEqual(outputs["status"], "pending_review")
        self.assertEqual(outputs["idempotent-skip"], "false")

        # 3. Existing yanked release rejects clearly
        self.fixture["existing_releases"] = [
            {"id": "rel_test01", "version": "1.2.3", "channel": "beta", "status": "yanked"}
        ]
        with self.assertRaisesRegex(module.PublishError, "non-editable status 'yanked'"):
            self.run_publish(self.base_env(INPUT_ARM64_RAW=""))

    def test_content_full_modules_prefix_and_traversal_rejection(self):
        raw_path = self._build_squashfs(
            {"usr/share/casaos/www/modules/zimaos_insights/icon.svg": self.SVG_SAMPLE},
            "full_prefix.raw",
        )
        self.manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "entries": {"main": {"icon": "content:/usr/share/casaos/www/modules/zimaos_insights/icon.svg"}},
                }
            ),
            encoding="utf-8",
        )
        self.run_publish(self.base_env(INPUT_AMD64_RAW=str(raw_path), INPUT_ARM64_RAW=""))
        self.assertEqual(len(self.fixture["icon_uploads"]), 1)
        self.assertEqual(self.fixture["icon_uploads"][0]["body"], self.SVG_SAMPLE)

        # Traversal under full prefix still rejected
        self.fixture["requests"].clear()
        self.manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "entries": {"main": {"icon": "content:/usr/share/casaos/www/modules/../../etc/passwd"}},
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(module.PublishError):
            self.run_publish(self.base_env(INPUT_AMD64_RAW=str(raw_path), INPUT_ARM64_RAW=""))
        self.assertEqual(self.fixture["requests"], [])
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

    def test_channel_auto_derivation(self):
        cases = [
            ("v1.2.3-alpha.1", "dev"),
            ("1.2.3-dev.20261222", "dev"),
            ("1.2.3-beta.1", "beta"),
            ("1.2.3-rc.2", "beta"),
            ("v1.2.3", "beta"),
            ("1.2.3+dev.build1", "beta"),
        ]
        for ver, expected_channel in cases:
            with self.subTest(version=ver):
                self.fixture["create_body"] = None
                self.run_publish(
                    self.base_env(INPUT_ARM64_RAW="", INPUT_VERSION=ver, INPUT_CHANNEL="auto")
                )
                self.assertEqual(self.fixture["create_body"]["channel"], expected_channel)
                self.assertEqual(self.parse_outputs()["idempotent-skip"], "false")

    def test_changelog_file_and_external_mirrors_json(self):
        notes = self.root / "RELEASE_NOTES.md"
        notes.write_text("  - Fix icon sync\n- Support arm64  \n", encoding="utf-8")
        mirrors = json.dumps(
            {
                "amd64": ["https://github.com/IceWhaleTech/app/releases/download/v1.2.3/app-amd64.raw"],
                "arm64": ["http://mirror.local/app-arm64.raw"],
            }
        )
        self.run_publish(
            self.base_env(
                INPUT_ARM64_RAW="",
                INPUT_CHANGELOG="",
                INPUT_CHANGELOG_FILE=str(notes),
                INPUT_EXTERNAL_MIRRORS_JSON=mirrors,
            )
        )
        self.assertEqual(self.fixture["create_body"]["changelog"], "- Fix icon sync\n- Support arm64")
        self.assertEqual(
            self.fixture["create_body"]["external_mirrors"],
            {
                "amd64": ["https://github.com/IceWhaleTech/app/releases/download/v1.2.3/app-amd64.raw"],
                "arm64": ["http://mirror.local/app-arm64.raw"],
            },
        )

        # Mutual exclusion & invalid inputs fail before API requests
        self.fixture["requests"].clear()
        with self.assertRaisesRegex(module.PublishError, "at most one"):
            self.run_publish(
                self.base_env(INPUT_CHANGELOG="inline", INPUT_CHANGELOG_FILE=str(notes))
            )
        with self.assertRaisesRegex(module.PublishError, "not a regular file"):
            self.run_publish(
                self.base_env(INPUT_CHANGELOG="", INPUT_CHANGELOG_FILE=str(self.root / "missing.md"))
            )
        for bad_mirrors in ("not-json", "[]", '{"amd64":[]}', '{"amd64":["ftp://bad.invalid/a"]}'):
            with self.subTest(bad_mirrors=bad_mirrors):
                with self.assertRaises(module.PublishError):
                    self.run_publish(self.base_env(INPUT_EXTERNAL_MIRRORS_JSON=bad_mirrors))
        self.assertEqual(self.fixture["requests"], [])

    def test_409_release_exists_idempotent_recovery(self):
        png_path = self.root / "logo.png"
        png_path.write_bytes(self.PNG_SAMPLE)
        self.fixture["create_error"] = (409, {"error": "release_exists", "message": "already exists"})
        self.fixture["icon_url"] = "https://cdn.example/idempotent.png"

        # 1. Existing pending_review/published skips artifact upload & submit, still syncs icon
        self.fixture["existing_releases"] = [
            {
                "id": "rel_test01",
                "version": "1.2.3",
                "channel": "beta",
                "status": "published",
                "latest_admission_report": {"passed": True, "checks": []},
            }
        ]
        self.run_publish(self.base_env(INPUT_ARM64_RAW="", INPUT_ICON_PATH=str(png_path)))
        self.assertEqual(
            self.fixture["requests"],
            [
                ("POST", "/api/v1/apps/zimaos_demo/releases"),
                ("GET", "/api/v1/apps/zimaos_demo"),
                ("POST", "/api/v1/apps/zimaos_demo/icon"),
            ],
        )
        outputs = self.parse_outputs()
        self.assertEqual(outputs["release-id"], "rel_test01")
        self.assertEqual(outputs["status"], "published")
        self.assertEqual(outputs["admission-passed"], "true")
        self.assertEqual(outputs["icon-url"], "https://cdn.example/idempotent.png")
        self.assertEqual(outputs["idempotent-skip"], "true")
        self.assertIn("Idempotent skip: `true`", self.summary_file.read_text(encoding="utf-8"))

        # 2. Existing draft/rejected resumes upload -> validate -> icon -> submit
        self.fixture["requests"].clear()
        self.fixture["icon_uploads"].clear()
        self.outputs_file.unlink(missing_ok=True)
        self.fixture["existing_releases"] = [
            {"id": "rel_test01", "version": "1.2.3", "channel": "beta", "status": "rejected"}
        ]
        self.run_publish(self.base_env(INPUT_ARM64_RAW="", INPUT_ICON_PATH=str(png_path)))
        self.assertEqual(
            self.fixture["requests"],
            [
                ("POST", "/api/v1/apps/zimaos_demo/releases"),
                ("GET", "/api/v1/apps/zimaos_demo"),
                ("PUT", "/api/v1/releases/rel_test01/artifacts/amd64"),
                ("POST", "/api/v1/releases/rel_test01/validate"),
                ("POST", "/api/v1/apps/zimaos_demo/icon"),
                ("POST", "/api/v1/releases/rel_test01/submit"),
            ],
        )
        outputs = self.parse_outputs()
        self.assertEqual(outputs["status"], "pending_review")
        self.assertEqual(outputs["idempotent-skip"], "false")

        # 3. Existing yanked release rejects clearly
        self.fixture["existing_releases"] = [
            {"id": "rel_test01", "version": "1.2.3", "channel": "beta", "status": "yanked"}
        ]
        with self.assertRaisesRegex(module.PublishError, "non-editable status 'yanked'"):
            self.run_publish(self.base_env(INPUT_ARM64_RAW=""))

    def test_content_full_modules_prefix_and_traversal_rejection(self):
        raw_path = self._build_squashfs(
            {"usr/share/casaos/www/modules/zimaos_insights/icon.svg": self.SVG_SAMPLE},
            "full_prefix.raw",
        )
        self.manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "entries": {"main": {"icon": "content:/usr/share/casaos/www/modules/zimaos_insights/icon.svg"}},
                }
            ),
            encoding="utf-8",
        )
        self.run_publish(self.base_env(INPUT_AMD64_RAW=str(raw_path), INPUT_ARM64_RAW=""))
        self.assertEqual(len(self.fixture["icon_uploads"]), 1)
        self.assertEqual(self.fixture["icon_uploads"][0]["body"], self.SVG_SAMPLE)

        # Traversal under full prefix still rejected
        self.fixture["requests"].clear()
        self.manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "entries": {"main": {"icon": "content:/usr/share/casaos/www/modules/../../etc/passwd"}},
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(module.PublishError):
            self.run_publish(self.base_env(INPUT_AMD64_RAW=str(raw_path), INPUT_ARM64_RAW=""))
        self.assertEqual(self.fixture["requests"], [])


    def test_single_markdown_changelog_backward_compatible(self):
        notes = self.root / "v1.0.0.md"
        notes.write_text("Single English release note", encoding="utf-8")
        stdout = self.run_publish(
            self.base_env(INPUT_ARM64_RAW="", INPUT_CHANGELOG="", INPUT_CHANGELOG_FILE=str(notes))
        )
        self.assertEqual(self.fixture["create_body"]["changelog"], "Single English release note")
        self.assertNotIn("changelog_zh", self.fixture["create_body"])
        self.assertNotIn("changelog_i18n", self.fixture["create_body"])
        self.assertIn("Changelog locales: en", stdout)

    def test_markdown_sibling_discovery_and_non_locale_ignore(self):
        rel_dir = self.root / "releases"
        rel_dir.mkdir()
        base = rel_dir / "v1.0.0.md"
        base.write_text("English highlights", encoding="utf-8")
        (rel_dir / "v1.0.0.zh-CN.md").write_text("中文更新日志", encoding="utf-8")
        (rel_dir / "v1.0.0.ja_jp.md").write_text("日本語リリースノート", encoding="utf-8")
        (rel_dir / "v1.0.0.notes.md").write_text("Ignored scratch notes", encoding="utf-8")
        (rel_dir / "v1.0.0.draft.md").write_text("Ignored draft", encoding="utf-8")
        (rel_dir / "v1.0.0.de-DE.md").mkdir()  # subdirectory must be ignored

        stdout = self.run_publish(
            self.base_env(INPUT_ARM64_RAW="", INPUT_CHANGELOG="", INPUT_CHANGELOG_FILE=str(base))
        )
        body = self.fixture["create_body"]
        self.assertEqual(
            body["changelog_i18n"],
            {
                "en": "English highlights",
                "ja-JP": "日本語リリースノート",
                "zh-CN": "中文更新日志",
            },
        )
        self.assertEqual(body["changelog"], "English highlights")
        self.assertEqual(body["changelog_zh"], "中文更新日志")
        self.assertIn("Changelog locales: en, ja-JP, zh-CN", stdout)
        summary = self.summary_file.read_text(encoding="utf-8")
        self.assertIn("`en`, `ja-JP`, `zh-CN`", summary)

    def test_default_changelog_locale_zh_cn_and_inline_i18n(self):
        rel_dir = self.root / "zh_first"
        rel_dir.mkdir()
        base = rel_dir / "v1.0.0.md"
        base.write_text("中文主日志", encoding="utf-8")
        (rel_dir / "v1.0.0.en.md").write_text("English translation", encoding="utf-8")

        self.run_publish(
            self.base_env(
                INPUT_ARM64_RAW="",
                INPUT_CHANGELOG="",
                INPUT_CHANGELOG_FILE=str(base),
                INPUT_DEFAULT_CHANGELOG_LOCALE="zh-CN",
            )
        )
        body = self.fixture["create_body"]
        self.assertEqual(
            body["changelog_i18n"],
            {"en": "English translation", "zh-CN": "中文主日志"},
        )
        self.assertEqual(body["changelog"], "English translation")
        self.assertEqual(body["changelog_zh"], "中文主日志")

        # Inline changelog with non-en default locale also emits changelog_i18n
        self.run_publish(
            self.base_env(
                INPUT_ARM64_RAW="",
                INPUT_CHANGELOG="仅中文内联说明",
                INPUT_DEFAULT_CHANGELOG_LOCALE="zh_cn",
            )
        )
        body = self.fixture["create_body"]
        self.assertEqual(body["changelog_i18n"], {"zh-CN": "仅中文内联说明"})
        self.assertEqual(body["changelog"], "仅中文内联说明")
        self.assertEqual(body["changelog_zh"], "仅中文内联说明")

    def test_json_changelog_file_and_inline_json_input(self):
        json_file = self.root / "changelog.json"
        json_file.write_text(
            json.dumps(
                {
                    "de-DE": "Deutsche Hinweise",
                    "en": "English notes",
                    "zh_hant_tw": "繁體中文說明",
                    "ja_jp": "日本語メモ",
                }
            ),
            encoding="utf-8",
        )
        self.run_publish(
            self.base_env(INPUT_ARM64_RAW="", INPUT_CHANGELOG="", INPUT_CHANGELOG_FILE=str(json_file))
        )
        body = self.fixture["create_body"]
        self.assertEqual(
            body["changelog_i18n"],
            {
                "de-DE": "Deutsche Hinweise",
                "en": "English notes",
                "ja-JP": "日本語メモ",
                "zh-Hant-TW": "繁體中文說明",
            },
        )
        self.assertEqual(body["changelog"], "English notes")
        self.assertNotIn("changelog_zh", body)

        # Direct changelog-i18n-json input
        self.run_publish(
            self.base_env(
                INPUT_ARM64_RAW="",
                INPUT_CHANGELOG="",
                INPUT_CHANGELOG_I18N_JSON=json.dumps({"en": "EN", "zh_cn": "中文", "es-419": "Notas"}),
            )
        )
        body = self.fixture["create_body"]
        self.assertEqual(
            body["changelog_i18n"],
            {"en": "EN", "es-419": "Notas", "zh-CN": "中文"},
        )
        self.assertEqual(body["changelog"], "EN")
        self.assertEqual(body["changelog_zh"], "中文")

    def test_i18n_changelog_validation_and_conflicts_fail_fast(self):
        notes = self.root / "v1.0.0.md"
        notes.write_text("Base EN", encoding="utf-8")

        # Mutual exclusion checks
        for env_override in (
            {"INPUT_CHANGELOG": "inline", "INPUT_CHANGELOG_FILE": str(notes)},
            {"INPUT_CHANGELOG": "inline", "INPUT_CHANGELOG_I18N_JSON": '{"en":"inline"}'},
            {"INPUT_CHANGELOG_FILE": str(notes), "INPUT_CHANGELOG_I18N_JSON": '{"en":"inline"}'},
        ):
            with self.subTest(env_override=env_override):
                with self.assertRaisesRegex(module.PublishError, "at most one"):
                    self.run_publish(self.base_env(INPUT_ARM64_RAW="", **env_override))
                self.assertEqual(self.fixture["requests"], [])

        # Invalid locale & duplicate normalized JSON keys & empty/oversized values
        for bad_json in (
            "not-json",
            "{}",
            '{"not_a_locale_key": "hi"}',
            '{"zh_cn": "a", "zh-CN": "b"}',
            '{"en": "   "}',
            json.dumps({"en": "x" * 65537}),
        ):
            with self.subTest(bad_json=bad_json[:40]):
                with self.assertRaises(module.PublishError):
                    self.run_publish(
                        self.base_env(INPUT_ARM64_RAW="", INPUT_CHANGELOG="", INPUT_CHANGELOG_I18N_JSON=bad_json)
                    )
                self.assertEqual(self.fixture["requests"], [])

        # Invalid default-changelog-locale
        with self.assertRaisesRegex(module.PublishError, "Invalid default-changelog-locale"):
            self.run_publish(
                self.base_env(
                    INPUT_ARM64_RAW="",
                    INPUT_CHANGELOG="",
                    INPUT_CHANGELOG_FILE=str(notes),
                    INPUT_DEFAULT_CHANGELOG_LOCALE="english",
                )
            )

        # Conflicting sibling files (v1.0.0.zh_CN.md vs v1.0.0.zh-CN.md)
        dup_dir = self.root / "dup_siblings"
        dup_dir.mkdir()
        dup_base = dup_dir / "v1.0.0.md"
        dup_base.write_text("English", encoding="utf-8")
        (dup_dir / "v1.0.0.zh_CN.md").write_text("中文1", encoding="utf-8")
        (dup_dir / "v1.0.0.zh-CN.md").write_text("中文2", encoding="utf-8")
        with self.assertRaisesRegex(module.PublishError, "Conflicting changelog locale"):
            self.run_publish(
                self.base_env(INPUT_ARM64_RAW="", INPUT_CHANGELOG="", INPUT_CHANGELOG_FILE=str(dup_base))
            )
        self.assertEqual(self.fixture["requests"], [])

    def test_multipart_upload_flow_and_part_retry(self):
        # 18-byte fixture split into 4 parts (5+5+5+3) via server max_part_size_bytes=5
        self.fixture["multipart_server_max_part_size"] = 5
        self.fixture["multipart_part_errors"] = {
            2: [(503, {"error": "temporary_unavailable", "message": "retry part 2"})],
        }
        with patch.object(module, "MULTIPART_RETRY_DELAY_SECONDS", 0):
            stdout = self.run_publish(
                self.base_env(
                    INPUT_ARM64_RAW="",
                    INPUT_MULTIPART_THRESHOLD_MB="0",
                    INPUT_MULTIPART_PART_SIZE_MB="16",
                )
            )
        self.assertEqual(self.fixture["uploads"]["amd64"], b"hsqs-amd64-fixture")
        self.assertIn("Uploading amd64 artifact via multipart (18 bytes, 4 parts, part_size=5 bytes)", stdout)
        methods_and_paths = self.fixture["requests"]
        self.assertEqual(methods_and_paths[0], ("POST", "/api/v1/apps/zimaos_demo/releases"))
        self.assertEqual(methods_and_paths[1], ("POST", "/api/v1/releases/rel_test01/artifacts/amd64/multipart/start"))
        part_puts = [p for m, p in methods_and_paths if m == "PUT" and "/parts/" in p]
        self.assertEqual(len(part_puts), 5)  # 4 parts + 1 retry for part 2
        self.assertIn(
            ("POST", "/api/v1/releases/rel_test01/artifacts/amd64/multipart/mpu_amd64_1/complete"),
            methods_and_paths,
        )
        self.assertEqual(methods_and_paths[-1], ("POST", "/api/v1/releases/rel_test01/submit"))
        self.assertEqual(self.fixture.get("aborted_multiparts", []), [])

    def test_multipart_upload_aborts_on_unrecoverable_error(self):
        self.fixture["multipart_server_max_part_size"] = 5
        self.fixture["multipart_part_errors"] = {
            2: [(400, {"error": "invalid_part", "message": "bad chunk"})],
        }
        with self.assertRaisesRegex(module.PublishError, "HTTP 400.*bad chunk"):
            self.run_publish(
                self.base_env(
                    INPUT_ARM64_RAW="",
                    INPUT_MULTIPART_THRESHOLD_MB="0",
                )
            )
        self.assertEqual(
            self.fixture.get("aborted_multiparts"),
            [("mpu_amd64_1", "staging/zimaos_demo/rel_test01/amd64/u1.raw")],
        )
        self.assertFalse(any("/complete" in p for _, p in self.fixture["requests"]))
        self.assertNotIn(("POST", "/api/v1/releases/rel_test01/validate"), self.fixture["requests"])

    def test_manifest_auto_extracted_from_raw_when_manifest_path_omitted(self):
        manifest_payload = {
            "schema_version": 1,
            "name": "zimaos_demo",
            "version": "1.2.3",
            "entries": {"main": {"icon": "content:/icon.svg"}},
        }
        raw_path = self._build_squashfs(
            {
                "usr/share/casaos/modules/zimaos_demo.json": json.dumps(manifest_payload).encode("utf-8"),
                "usr/share/casaos/www/modules/zimaos_demo/icon.svg": self.SVG_SAMPLE,
            },
            "auto_manifest.raw",
        )
        stdout = self.run_publish(
            self.base_env(
                INPUT_MANIFEST_PATH="",
                INPUT_AMD64_RAW=str(raw_path),
                INPUT_ARM64_RAW="",
            )
        )
        self.assertIn("Auto-extracted manifest from amd64:usr/share/casaos/modules/zimaos_demo.json", stdout)
        self.assertEqual(self.fixture["create_body"]["payload"]["manifest"], manifest_payload)
        self.assertEqual(len(self.fixture["icon_uploads"]), 1)
        self.assertEqual(self.fixture["icon_uploads"][0]["body"], self.SVG_SAMPLE)

        # Missing manifest inside .raw fails fast before API requests
        self.fixture["requests"].clear()
        empty_raw = self._build_squashfs({"usr/share/casaos/www/modules/zimaos_demo/other.txt": b"hi"}, "nomanifest.raw")
        with self.assertRaisesRegex(module.PublishError, "could not be extracted"):
            self.run_publish(
                self.base_env(
                    INPUT_MANIFEST_PATH="",
                    INPUT_AMD64_RAW=str(empty_raw),
                    INPUT_ARM64_RAW="",
                )
            )
        self.assertEqual(self.fixture["requests"], [])

    def test_oss_mirror_base_url_and_mutual_exclusion(self):
        self.run_publish(
            self.base_env(
                INPUT_OSS_MIRROR_BASE_URL="https://casaos.oss-cn-shanghai.aliyuncs.com/IceWhaleTech/Demo/releases/download/v1.2.3/",
            )
        )
        self.assertEqual(
            self.fixture["create_body"]["external_mirrors"],
            {
                "amd64": [
                    "https://casaos.oss-cn-shanghai.aliyuncs.com/IceWhaleTech/Demo/releases/download/v1.2.3/"
                    "zimaos_demo-1.2.3-amd64.raw"
                ],
                "arm64": [
                    "https://casaos.oss-cn-shanghai.aliyuncs.com/IceWhaleTech/Demo/releases/download/v1.2.3/"
                    "zimaos_demo-1.2.3-arm64.raw"
                ],
            },
        )

        # Mutual exclusion & invalid URL fail fast
        self.fixture["requests"].clear()
        with self.assertRaisesRegex(module.PublishError, "at most one of external-mirrors-json or oss-mirror-base-url"):
            self.run_publish(
                self.base_env(
                    INPUT_EXTERNAL_MIRRORS_JSON='{"amd64":["https://example.com/a.raw"]}',
                    INPUT_OSS_MIRROR_BASE_URL="https://oss.example.com/base",
                )
            )
        for bad_url in ("ftp://oss.example.com/base", "https://user:pass@oss.example.com/base", "https://oss.example.com/base?q=1"):
            with self.subTest(bad_url=bad_url):
                with self.assertRaisesRegex(module.PublishError, "oss-mirror-base-url"):
                    self.run_publish(self.base_env(INPUT_OSS_MIRROR_BASE_URL=bad_url))
        self.assertEqual(self.fixture["requests"], [])

    def test_changelog_fallback_git_and_validation(self):
        git_repo = self.root / "git_notes_repo"
        git_repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=git_repo, check=True)
        subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=git_repo, check=True)
        subprocess.run(["git", "config", "user.name", "CI"], cwd=git_repo, check=True)
        (git_repo / "a.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=git_repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: initial release"], cwd=git_repo, check=True)
        subprocess.run(["git", "tag", "v1.0.0"], cwd=git_repo, check=True)
        (git_repo / "b.txt").write_text("v2\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=git_repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "fix: add multipart upload"], cwd=git_repo, check=True)

        orig_cwd = os.getcwd()
        try:
            os.chdir(git_repo)
            # Missing changelog-file falls back to git commits since v1.0.0
            self.run_publish(
                self.base_env(
                    INPUT_ARM64_RAW="",
                    INPUT_CHANGELOG="",
                    INPUT_CHANGELOG_FILE=str(self.root / "does-not-exist.md"),
                    INPUT_CHANGELOG_FALLBACK="git",
                )
            )
            self.assertIn("fix: add multipart upload", self.fixture["create_body"]["changelog"])
            self.assertNotIn("feat: initial release", self.fixture["create_body"]["changelog"])

            # Existing changelog-file still takes precedence over git fallback
            notes = self.root / "explicit.md"
            notes.write_text("Curated notes", encoding="utf-8")
            self.run_publish(
                self.base_env(
                    INPUT_ARM64_RAW="",
                    INPUT_CHANGELOG="",
                    INPUT_CHANGELOG_FILE=str(notes),
                    INPUT_CHANGELOG_FALLBACK="git",
                )
            )
            self.assertEqual(self.fixture["create_body"]["changelog"], "Curated notes")
        finally:
            os.chdir(orig_cwd)

        # Invalid changelog-fallback & multipart params fail fast before API requests
        self.fixture["requests"].clear()
        with self.assertRaisesRegex(module.PublishError, "Invalid changelog-fallback"):
            self.run_publish(self.base_env(INPUT_CHANGELOG_FALLBACK="auto"))
        for bad_env in (
            {"INPUT_MULTIPART_THRESHOLD_MB": "-1"},
            {"INPUT_MULTIPART_THRESHOLD_MB": "abc"},
            {"INPUT_MULTIPART_PART_SIZE_MB": "4"},
            {"INPUT_MULTIPART_PART_SIZE_MB": "65"},
        ):
            with self.subTest(bad_env=bad_env):
                with self.assertRaises(module.PublishError):
                    self.run_publish(self.base_env(**bad_env))
        self.assertEqual(self.fixture["requests"], [])


if __name__ == "__main__":
    unittest.main()
