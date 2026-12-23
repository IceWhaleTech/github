import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

SOURCE = Path(__file__).parents[1] / "actions/pack-raw/pack.py"
spec = importlib.util.spec_from_file_location("pack_raw", SOURCE)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


FAKE_PACK_SCRIPT = """#!/usr/bin/env python3
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

args = sys.argv[1:]
subcommand = ""
if args and not args[0].startswith("-"):
    subcommand = args[0]
    args = args[1:]
opts = {}
flags = set()
i = 0
while i < len(args):
    a = args[i]
    if a in ("--verify-only", "--unsigned", "--set-version"):
        flags.add(a)
        i += 1
    elif a.startswith("--"):
        opts[a] = args[i + 1]
        i += 2
    else:
        i += 1

record_path = os.environ.get("FAKE_PACK_RECORD")
key_info = {}
if "--signing-key" in opts:
    kp = Path(opts["--signing-key"])
    key_info = {
        "path": str(kp),
        "mode": oct(stat.S_IMODE(kp.stat().st_mode)),
        "content": kp.read_text(encoding="utf-8"),
    }

if record_path:
    Path(record_path).write_text(
        json.dumps({"subcommand": subcommand, "opts": opts, "flags": sorted(flags), "key_info": key_info}),
        encoding="utf-8",
    )

if os.environ.get("FAKE_PACK_FAIL") == "1":
    secret_echo = key_info.get("content", "")
    print(f"simulated failure leaking {secret_echo}", file=sys.stderr)
    sys.exit(2)

sysroot = Path(opts["--sysroot"])
manifest_path = sysroot / "usr" / "share" / "casaos" / "modules" / f"{opts['--name']}.json"
if not manifest_path.is_file():
    print(f"missing manifest: {manifest_path}", file=sys.stderr)
    sys.exit(1)

meta = {
    "schema_version": 1,
    "name": opts["--name"],
    "version": opts["--version"],
    "arch": opts["--arch"],
    "sysext_level": int(opts["--sysext-level"]),
    "manifest_format": "v1",
    "signed": "--signing-key" in opts,
}

if "--verify-only" not in flags:
    out_path = Path(opts["--out"])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = b"hsqs" + f"{opts['--name']}-{opts['--version']}-{opts['--arch']}".encode()
    out_path.write_bytes(payload)
    meta["sha256"] = hashlib.sha256(payload).hexdigest()
    meta["size_bytes"] = len(payload)
    if "--signing-key" in opts:
        meta["signature"] = "ZmFrZS1lZDI1NTE5LXNpZ25hdHVyZQ=="

if "--meta-out" in opts:
    meta_out = Path(opts["--meta-out"])
    meta_out.parent.mkdir(parents=True, exist_ok=True)
    meta_out.write_text(json.dumps(meta, indent=2), encoding="utf-8")
"""


def make_tar_gz(path, entries):
    """entries: list of (name, content_bytes_or_None, symlink_target_or_None)."""
    with tarfile.open(path, "w:gz") as tf:
        for name, data, link in entries:
            info = tarfile.TarInfo(name=name)
            if link is not None:
                info.type = tarfile.SYMTYPE
                info.linkname = link
                tf.addfile(info)
            elif data is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tf.addfile(info)
            else:
                info.size = len(data)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(data))


class BinaryHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get("Authorization")))
        data = self.server.binary_bytes
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class PackRawTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fake_bin = self.root / "zpkg"
        self.fake_bin.write_text(FAKE_PACK_SCRIPT, encoding="utf-8")
        os.chmod(self.fake_bin, 0o755)
        self.legacy_bin = self.root / "zimaos-raw-pack"
        self.legacy_bin.write_text(FAKE_PACK_SCRIPT, encoding="utf-8")
        os.chmod(self.legacy_bin, 0o755)

        self.sysroot = self.root / "sysroot"
        mod_dir = self.sysroot / "usr" / "share" / "casaos" / "modules"
        mod_dir.mkdir(parents=True)
        (mod_dir / "zimaos_demo.json").write_text(
            json.dumps({"schema_version": 1, "name": "zimaos_demo", "version": "1.2.3"}),
            encoding="utf-8",
        )

        self.record_file = self.root / "record.json"
        self.outputs_file = self.root / "github_output"
        self.summary_file = self.root / "github_summary"

    def tearDown(self):
        self.tmp.cleanup()

    def base_env(self, **overrides):
        env = {
            "INPUT_SYSROOT": str(self.sysroot),
            "INPUT_NAME": "zimaos_demo",
            "INPUT_VERSION": "v1.2.3",
            "INPUT_ARCH": "amd64",
            "INPUT_SYSEXT_LEVEL": "2",
            "INPUT_BINARY_PATH": str(self.fake_bin),
            "FAKE_PACK_RECORD": str(self.record_file),
            "GITHUB_OUTPUT": str(self.outputs_file),
            "GITHUB_STEP_SUMMARY": str(self.summary_file),
        }
        env.update(overrides)
        return env

    def parse_outputs(self):
        if not self.outputs_file.exists():
            return {}
        out = {}
        for line in self.outputs_file.read_text(encoding="utf-8").splitlines():
            k, v = line.split("=", 1)
            out[k] = v
        return out

    def run_pack(self, env):
        with patch.dict(os.environ, env, clear=True), patch("sys.stdout", new_callable=io.StringIO) as stdout:
            module.main()
            return stdout.getvalue()

    def test_verify_only_emits_manifest_format_without_signing_key(self):
        self.run_pack(self.base_env(INPUT_VERIFY_ONLY="true"))
        outputs = self.parse_outputs()
        self.assertEqual(outputs["raw-path"], "")
        self.assertEqual(outputs["sha256"], "")
        self.assertEqual(outputs["signature"], "")
        self.assertEqual(outputs["size-bytes"], "0")
        self.assertEqual(outputs["manifest-format"], "v1")
        record = json.loads(self.record_file.read_text(encoding="utf-8"))
        self.assertEqual(record["subcommand"], "pack")
        self.assertIn("--verify-only", record["flags"])
        self.assertEqual(record["opts"]["--version"], "1.2.3")

        # Legacy zimaos-raw-pack binary-path override still invokes without pack subcommand
        self.run_pack(self.base_env(INPUT_BINARY_PATH=str(self.legacy_bin), INPUT_VERIFY_ONLY="true"))
        legacy_record = json.loads(self.record_file.read_text(encoding="utf-8"))
        self.assertEqual(legacy_record["subcommand"], "")

    def test_unsigned_pack_writes_raw_and_outputs(self):
        out_raw = self.root / "dist" / "zimaos_demo-1.2.3-amd64.raw"
        out_meta = self.root / "dist" / "zimaos_demo-1.2.3-amd64.raw.meta.json"
        self.run_pack(
            self.base_env(
                INPUT_UNSIGNED="true",
                INPUT_OUTPUT=str(out_raw),
                INPUT_META_OUTPUT=str(out_meta),
            )
        )
        self.assertTrue(out_raw.is_file())
        self.assertTrue(out_meta.is_file())
        outputs = self.parse_outputs()
        self.assertEqual(outputs["raw-path"], str(out_raw))
        self.assertEqual(outputs["meta-path"], str(out_meta))
        self.assertEqual(outputs["sha256"], hashlib.sha256(out_raw.read_bytes()).hexdigest())
        self.assertEqual(outputs["signature"], "")
        self.assertEqual(outputs["manifest-format"], "v1")
        self.assertEqual(outputs["size-bytes"], str(out_raw.stat().st_size))

    def test_missing_signing_key_fails_unless_verify_only_or_unsigned(self):
        with self.assertRaisesRegex(module.PackError, "signing-key is required"):
            self.run_pack(self.base_env())

    def test_signing_key_uses_0600_temp_file_cleans_up_and_redacts_on_error(self):
        ephemeral_key = "SUPER_SECRET_EPHEMERAL_ED25519_TEST_KEY_VALUE_12345"
        out_raw = self.root / "signed.raw"
        stdout = self.run_pack(
            self.base_env(
                INPUT_SIGNING_KEY=ephemeral_key,
                INPUT_OUTPUT=str(out_raw),
            )
        )
        record = json.loads(self.record_file.read_text(encoding="utf-8"))
        self.assertEqual(record["key_info"]["mode"], "0o600")
        self.assertEqual(record["key_info"]["content"], ephemeral_key)
        self.assertFalse(Path(record["key_info"]["path"]).exists())
        self.assertNotIn(ephemeral_key, stdout)
        self.assertNotIn(ephemeral_key, self.summary_file.read_text(encoding="utf-8"))
        self.assertEqual(self.parse_outputs()["signature"], "ZmFrZS1lZDI1NTE5LXNpZ25hdHVyZQ==")

        # Also verify key cleanup + redaction when binary exits non-zero
        with self.assertRaises(module.PackError) as ctx:
            self.run_pack(
                self.base_env(
                    INPUT_SIGNING_KEY=ephemeral_key,
                    INPUT_OUTPUT=str(self.root / "fail.raw"),
                    FAKE_PACK_FAIL="1",
                )
            )
        self.assertNotIn(ephemeral_key, str(ctx.exception))
        self.assertIn("[redacted]", str(ctx.exception))
        record2 = json.loads(self.record_file.read_text(encoding="utf-8"))
        self.assertFalse(Path(record2["key_info"]["path"]).exists())

    def test_archive_extracts_build_sysroot_and_rejects_traversal(self):
        manifest_bytes = json.dumps({"schema_version": 1, "name": "zimaos_demo", "version": "1.2.3"}).encode()
        good_tar = self.root / "release.tar.gz"
        make_tar_gz(
            good_tar,
            [
                ("build/sysroot/usr/share/casaos/modules/zimaos_demo.json", manifest_bytes, None),
                ("build/sysroot/usr/bin/demo", b"#!/bin/sh\n", None),
            ],
        )
        out_raw = self.root / "from-archive.raw"
        self.run_pack(
            self.base_env(
                INPUT_SYSROOT="",
                INPUT_ARCHIVE=str(good_tar),
                INPUT_UNSIGNED="true",
                INPUT_OUTPUT=str(out_raw),
            )
        )
        self.assertTrue(out_raw.is_file())

        # Path traversal archive must be rejected
        bad_tar = self.root / "traversal.tar.gz"
        make_tar_gz(bad_tar, [("../escape.txt", b"pwned", None)])
        with self.assertRaisesRegex(module.PackError, "path traversal"):
            self.run_pack(self.base_env(INPUT_SYSROOT="", INPUT_ARCHIVE=str(bad_tar), INPUT_VERIFY_ONLY="true"))

        # Absolute path archive must be rejected
        abs_tar = self.root / "absolute.tar.gz"
        make_tar_gz(abs_tar, [("/etc/shadow", b"pwned", None)])
        with self.assertRaisesRegex(module.PackError, "absolute path"):
            self.run_pack(self.base_env(INPUT_SYSROOT="", INPUT_ARCHIVE=str(abs_tar), INPUT_VERIFY_ONLY="true"))

        # Escaping symlink archive must be rejected
        sym_tar = self.root / "symlink.tar.gz"
        make_tar_gz(sym_tar, [("usr/bin/link", None, "../../../etc/passwd")])
        with self.assertRaisesRegex(module.PackError, "escapes extraction directory"):
            self.run_pack(self.base_env(INPUT_SYSROOT="", INPUT_ARCHIVE=str(sym_tar), INPUT_VERIFY_ONLY="true"))

    def test_binary_url_verifies_sha256_and_passes_bearer_token(self):
        bin_bytes = self.fake_bin.read_bytes()
        expected_sha = hashlib.sha256(bin_bytes).hexdigest()

        server = ThreadingHTTPServer(("127.0.0.1", 0), BinaryHandler)
        server.binary_bytes = bin_bytes
        server.requests = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/zpkg"
            # Missing sha256 fails
            with self.assertRaisesRegex(module.PackError, "binary-sha256 is required"):
                self.run_pack(
                    self.base_env(INPUT_BINARY_PATH="", INPUT_BINARY_URL=url, INPUT_VERIFY_ONLY="true")
                )

            # Mismatched sha256 fails
            with self.assertRaisesRegex(module.PackError, "SHA-256 mismatch"):
                self.run_pack(
                    self.base_env(
                        INPUT_BINARY_PATH="",
                        INPUT_BINARY_URL=url,
                        INPUT_BINARY_SHA256="0" * 64,
                        INPUT_VERIFY_ONLY="true",
                    )
                )

            # Matching sha256 succeeds and sends Bearer token
            self.run_pack(
                self.base_env(
                    INPUT_BINARY_PATH="",
                    INPUT_BINARY_URL=url,
                    INPUT_BINARY_SHA256=expected_sha,
                    INPUT_GITHUB_TOKEN="ghp_test_token_98765",
                    INPUT_VERIFY_ONLY="true",
                )
            )
            self.assertEqual(server.requests[-1], ("/zpkg", "Bearer ghp_test_token_98765"))
            self.assertEqual(self.parse_outputs()["manifest-format"], "v1")
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_mutually_exclusive_sysroot_and_archive(self):
        with self.assertRaisesRegex(module.PackError, "exactly one of sysroot or archive"):
            self.run_pack(self.base_env(INPUT_ARCHIVE="/tmp/foo.tar.gz", INPUT_VERIFY_ONLY="true"))
        with self.assertRaisesRegex(module.PackError, "exactly one of sysroot or archive"):
            self.run_pack(self.base_env(INPUT_SYSROOT="", INPUT_ARCHIVE="", INPUT_VERIFY_ONLY="true"))

    def test_default_prebuilt_resolution_verifies_sha256_and_uses_tool_cache(self):
        bin_bytes = self.fake_bin.read_bytes()
        expected_sha = hashlib.sha256(bin_bytes).hexdigest()
        tool_cache = self.root / "tool-cache"

        server = ThreadingHTTPServer(("127.0.0.1", 0), BinaryHandler)
        server.binary_bytes = bin_bytes
        server.requests = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/linux-amd64-zpkg"
            host_key = module.detect_host_platform()
            with patch.dict(module.DEFAULT_PREBUILT_BINARIES, {host_key: (url, expected_sha)}, clear=True):
                # First call downloads from pinned default URL (without Authorization header) and populates RUNNER_TOOL_CACHE
                self.run_pack(
                    self.base_env(
                        INPUT_BINARY_PATH="",
                        INPUT_GITHUB_TOKEN="ghp_should_not_be_sent_to_oss",
                        RUNNER_TOOL_CACHE=str(tool_cache),
                        INPUT_VERIFY_ONLY="true",
                    )
                )
                self.assertEqual(len(server.requests), 1)
                self.assertEqual(server.requests[0], ("/linux-amd64-zpkg", None))
                self.assertEqual(self.parse_outputs()["manifest-format"], "v1")

                # Second call hits RUNNER_TOOL_CACHE cleanly without re-downloading
                self.run_pack(
                    self.base_env(
                        INPUT_BINARY_PATH="",
                        RUNNER_TOOL_CACHE=str(tool_cache),
                        INPUT_VERIFY_ONLY="true",
                    )
                )
                self.assertEqual(len(server.requests), 1)

            # Corrupt/mismatched pinned SHA-256 fails loudly
            with patch.dict(module.DEFAULT_PREBUILT_BINARIES, {host_key: (url, "0" * 64)}, clear=True):
                with self.assertRaisesRegex(module.PackError, "SHA-256 mismatch"):
                    self.run_pack(self.base_env(INPUT_BINARY_PATH="", INPUT_VERIFY_ONLY="true"))
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_explicit_source_ref_and_binary_mode_mutual_exclusion(self):
        called = []

        def fake_build(source_repo, source_ref, tmp_root, github_token="", secrets=None):
            called.append((source_repo, source_ref, github_token))
            return self.fake_bin

        with patch.object(module, "build_binary_from_source", side_effect=fake_build):
            self.run_pack(
                self.base_env(
                    INPUT_BINARY_PATH="",
                    INPUT_SOURCE_REPO="IceWhaleTech/ZimaOS-AppManagement",
                    INPUT_SOURCE_REF="feat/dual-layer-ota-p0",
                    INPUT_GITHUB_TOKEN="ghp_src_tok",
                    INPUT_VERIFY_ONLY="true",
                )
            )
        self.assertEqual(called, [("IceWhaleTech/ZimaOS-AppManagement", "feat/dual-layer-ota-p0", "ghp_src_tok")])

        with self.assertRaisesRegex(module.PackError, "at most one of binary-path, binary-url, or source-ref"):
            self.run_pack(
                self.base_env(
                    INPUT_BINARY_PATH="",
                    INPUT_BINARY_URL="https://example.invalid/bin",
                    INPUT_BINARY_SHA256="a" * 64,
                    INPUT_SOURCE_REF="main",
                    INPUT_VERIFY_ONLY="true",
                )
            )


    def test_pinned_default_prebuilt_binaries(self):
        self.assertEqual(module.DEFAULT_ZPKG_VERSION, "zpkg-v2.0.0-alpha1")
        self.assertEqual(
            set(module.DEFAULT_PREBUILT_BINARIES.keys()),
            {("linux", "amd64"), ("linux", "arm64"), ("darwin", "arm64")},
        )
        for (os_name, arch), (url, digest) in module.DEFAULT_PREBUILT_BINARIES.items():
            self.assertEqual(
                url,
                "https://casaos.oss-cn-shanghai.aliyuncs.com/IceWhaleTech/"
                f"ZimaOS-AppManagement/releases/download/zpkg-v2.0.0-alpha1/"
                f"{os_name}-{arch}-zpkg-v2.0.0-alpha1",
            )
            self.assertRegex(digest, r"^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
