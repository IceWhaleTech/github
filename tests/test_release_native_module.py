import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
PREPARE_PATH = REPO_ROOT / "actions" / "release-native-module" / "prepare.py"
ACTION_YML_PATH = REPO_ROOT / "actions" / "release-native-module" / "action.yml"

spec = importlib.util.spec_from_file_location("release_native_module_prepare", PREPARE_PATH)
assert spec and spec.loader
prepare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)


def _write_signed_raw(dist_dir: Path, filename: str, *, app_id: str, arch: str, version: str, payload: bytes):
    raw_path = dist_dir / filename
    raw_path.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    meta_path = Path(f"{raw_path}.meta.json")
    meta_path.write_text(
        json.dumps(
            {
                "name": app_id,
                "arch": arch,
                "version": version,
                "sha256": sha,
                "signed": True,
                "signature": f"sig-{arch}-{version}",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return raw_path, meta_path, sha


def _parse_github_output(path: Path) -> dict[str, str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    result = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        if "<<" in line and "=" not in line.split("<<", 1)[0]:
            key, delim = line.split("<<", 1)
            i += 1
            buf = []
            while i < len(lines) and lines[i] != delim:
                buf.append(lines[i])
                i += 1
            result[key] = "\n".join(buf)
        elif "=" in line:
            key, val = line.split("=", 1)
            result[key] = val
        i += 1
    return result


class ReleaseNativeModuleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dist = self.root / "dist"
        self.dist.mkdir()
        self.gh_output = self.root / "github_output.txt"

    def tearDown(self):
        self.tmp.cleanup()

    def test_dual_arch_full_prepare_with_oss_extra_files_and_docs_notes(self):
        amd_raw, amd_meta, amd_sha = _write_signed_raw(
            self.dist,
            "linux-amd64-zimaos_insights-v0.2.0-beta.1.raw",
            app_id="zimaos_insights",
            arch="amd64",
            version="0.2.0-beta.1",
            payload=b"hsqs-amd64-payload-bytes",
        )
        arm_raw, arm_meta, arm_sha = _write_signed_raw(
            self.dist,
            "linux-arm64-zimaos_insights-v0.2.0-beta.1.raw",
            app_id="zimaos_insights",
            arch="arm64",
            version="0.2.0-beta.1",
            payload=b"hsqs-arm64-payload-bytes",
        )
        tarball = self.dist / "linux-amd64-zimaos-insights-v0.2.0-beta.1.tar.gz"
        tarball.write_bytes(b"tarball-fixture")

        notes_dir = self.root / "docs" / "releases"
        notes_dir.mkdir(parents=True)
        notes_file = notes_dir / "v0.2.0-beta.1.md"
        notes_file.write_text("# v0.2.0-beta.1\n- Unified release action\n", encoding="utf-8")

        env = {
            "INPUT_APP_ID": "zimaos_insights",
            "INPUT_VERSION": "v0.2.0-beta.1",
            "INPUT_DIST_DIR": "dist",
            "INPUT_OSS_ENABLED": "true",
            "INPUT_OSS_REGION": "oss-cn-shanghai",
            "INPUT_OSS_BUCKET": "casaos",
            "INPUT_OSS_EXTRA_FILES": "dist/linux-amd64-zimaos-insights-v0.2.0-beta.1.tar.gz\n",
            "GITHUB_REPOSITORY": "IceWhaleTech/ZimaOS-Insights",
            "GITHUB_REF": "refs/tags/v0.2.0-beta.1",
            "GITHUB_REF_NAME": "v0.2.0-beta.1",
            "GITHUB_OUTPUT": str(self.gh_output),
        }
        outputs = prepare.prepare_release(env=env, cwd=self.root)
        parsed_gh = _parse_github_output(self.gh_output)
        self.assertEqual(outputs["version"], "0.2.0-beta.1")
        self.assertEqual(outputs["release_tag"], "v0.2.0-beta.1")
        self.assertEqual(outputs["e2e_package"], "zimaos-insights")
        self.assertEqual(outputs["is_prerelease"], "true")
        self.assertEqual(outputs["resolved_changelog_file"], str(notes_file))
        self.assertEqual(parsed_gh["version"], "0.2.0-beta.1")

        # Verify builtin-downloads.json has 6 R2 regions + OSS first mirror
        downloads = json.loads(Path(outputs["downloads_path"]).read_text(encoding="utf-8"))
        self.assertEqual(set(downloads.keys()), {"amd64", "arm64"})
        self.assertEqual(
            downloads["amd64"]["url"],
            "https://dl-apac.zimaos.com/modules/zimaos_insights/0.2.0-beta.1/zimaos_insights-0.2.0-beta.1-amd64.raw",
        )
        self.assertEqual(
            downloads["amd64"]["mirrors"][0],
            "https://casaos.oss-cn-shanghai.aliyuncs.com/IceWhaleTech/ZimaOS-Insights/releases/download/"
            "v0.2.0-beta.1/linux-amd64-zimaos_insights-v0.2.0-beta.1.raw",
        )
        self.assertEqual(len(downloads["amd64"]["mirrors"]), 6)  # 1 OSS + 5 secondary R2
        self.assertEqual(downloads["amd64"]["sha256"], amd_sha)
        self.assertEqual(downloads["arm64"]["sha256"], arm_sha)
        self.assertEqual(downloads["amd64"]["signature"], "sig-amd64-0.2.0-beta.1")

        # Verify external_mirrors_json
        ext = json.loads(outputs["external_mirrors_json"])
        self.assertEqual(ext["amd64"], [downloads["amd64"]["mirrors"][0]])
        self.assertEqual(ext["arm64"], [downloads["arm64"]["mirrors"][0]])

        # Verify checksums.txt covers both raw, both meta, and extra tarball
        checksums_lines = Path(outputs["checksums_path"]).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(checksums_lines), 5)
        self.assertTrue(any(amd_sha in line and amd_raw.name in line for line in checksums_lines))
        self.assertTrue(any(arm_meta.name in line for line in checksums_lines))
        self.assertTrue(any(tarball.name in line for line in checksums_lines))

        # Verify multiline oss_assets parsed cleanly from GITHUB_OUTPUT (relative POSIX paths for fast-glob)
        oss_lines = parsed_gh["oss_assets"].splitlines()
        self.assertEqual(len(oss_lines), 6)  # checksums.txt + 5 files
        self.assertEqual(
            oss_lines[0],
            "dist/checksums.txt:/IceWhaleTech/ZimaOS-Insights/releases/download/v0.2.0-beta.1/checksums.txt",
        )
        self.assertIn(
            f"dist/{amd_meta.name}:/IceWhaleTech/ZimaOS-Insights/releases/download/v0.2.0-beta.1/{amd_meta.name}",
            oss_lines,
        )

        # Verify GitHub release notes include release notes + Checksums section
        gh_notes = Path(outputs["github_notes_path"]).read_text(encoding="utf-8")
        self.assertIn("Unified release action", gh_notes)
        self.assertIn("## Checksums", gh_notes)
        self.assertIn(amd_sha, gh_notes)

    def test_single_arch_prefixed_tag_without_oss_and_git_fallback(self):
        # Initialize git repo for git-log fallback notes
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.name", "CI"], cwd=self.root, check=True)
        (self.root / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: add zimaos-collection arm64"], cwd=self.root, check=True)

        _write_signed_raw(
            self.dist,
            "linux-arm64-zimaos-collection-v1.0.0.raw",
            app_id="zimaos-collection",
            arch="arm64",
            version="1.0.0",
            payload=b"hsqs-collection-arm64",
        )

        env = {
            "INPUT_APP_ID": "zimaos-collection",
            "INPUT_VERSION": "1.0.0",
            "INPUT_RELEASE_TAG": "collection-v1.0.0",
            "INPUT_ARTIFACT_VERSION": "v1.0.0",
            "INPUT_ARCHES": "arm64",
            "INPUT_DIST_DIR": "dist",
            "INPUT_OSS_ENABLED": "false",
            "INPUT_CHANGELOG_FALLBACK": "git",
            "GITHUB_REPOSITORY": "IceWhaleTech/Folio",
        }
        outputs = prepare.prepare_release(env=env, cwd=self.root)
        self.assertEqual(outputs["release_tag"], "collection-v1.0.0")
        self.assertEqual(outputs["amd64_raw"], "")
        self.assertTrue(outputs["arm64_raw"].endswith("linux-arm64-zimaos-collection-v1.0.0.raw"))
        self.assertEqual(outputs["external_mirrors_json"], "")
        self.assertEqual(outputs["oss_assets"], "")
        self.assertEqual(outputs["is_prerelease"], "false")

        downloads = json.loads(Path(outputs["downloads_path"]).read_text(encoding="utf-8"))
        self.assertEqual(list(downloads.keys()), ["arm64"])
        self.assertEqual(len(downloads["arm64"]["mirrors"]), 5)  # R2 mirrors only (no OSS)

        plain_notes = Path(outputs["e2e_notes_file"]).read_text(encoding="utf-8")
        self.assertIn("feat: add zimaos-collection arm64", plain_notes)

    def test_verification_rejects_bad_magic_unsigned_and_tampered_sha(self):
        base_env = {
            "INPUT_APP_ID": "zimaos-wiki",
            "INPUT_VERSION": "1.0.0",
            "INPUT_ARCHES": "amd64",
            "INPUT_DIST_DIR": "dist",
        }
        raw_name = "linux-amd64-zimaos-wiki-v1.0.0.raw"

        # 1. Invalid SquashFS magic
        _write_signed_raw(
            self.dist, raw_name, app_id="zimaos-wiki", arch="amd64", version="1.0.0", payload=b"NOT_SQUASHFS"
        )
        with self.assertRaisesRegex(prepare.PrepareError, "bad magic header"):
            prepare.prepare_release(env=base_env, cwd=self.root)

        # 2. Unsigned metadata
        raw_path, meta_path, _ = _write_signed_raw(
            self.dist, raw_name, app_id="zimaos-wiki", arch="amd64", version="1.0.0", payload=b"hsqs-valid"
        )
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["signed"] = False
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        with self.assertRaisesRegex(prepare.PrepareError, "signed must be true"):
            prepare.prepare_release(env=base_env, cwd=self.root)

        # 3. Tampered payload (SHA mismatch)
        _write_signed_raw(
            self.dist, raw_name, app_id="zimaos-wiki", arch="amd64", version="1.0.0", payload=b"hsqs-original"
        )
        raw_path.write_bytes(b"hsqs-tampered")
        with self.assertRaisesRegex(prepare.PrepareError, "sha256 mismatch"):
            prepare.prepare_release(env=base_env, cwd=self.root)

    def test_action_yml_has_no_untrusted_shell_interpolation_and_links_sibling_scripts(self):
        text = ACTION_YML_PATH.read_text(encoding="utf-8")
        # Ensure all sibling script references exist in this repo
        for rel in (
            "actions/release-native-module/prepare.py",
            "actions/publish-developer-release/publish.py",
            "actions/publish-raw/publish.py",
            "actions/report-component-release/report.py",
        ):
            self.assertTrue((REPO_ROOT / rel).is_file(), f"Missing sibling script: {rel}")

        # Verify e2e_component reports normalized v<semver> while linking to the actual GitHub release tag
        self.assertIn("INPUT_VERSION: v${{ steps.prepare.outputs.version }}", text)
        self.assertIn(
            "INPUT_RELEASE_URL: ${{ github.server_url }}/${{ github.repository }}/releases/tag/${{ steps.prepare.outputs.release_tag }}",
            text,
        )

        # Verify no ${{ ... }} expressions appear inside bash `run:` lines
        in_run_block = False
        run_indent = 0
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.lstrip()
            indent = len(line) - len(stripped)
            if in_run_block:
                if stripped and indent <= run_indent:
                    in_run_block = False
                else:
                    self.assertNotIn(
                        "${{",
                        line,
                        f"Unsafe expression interpolation inside run block at line {lineno}: {line}",
                    )
            if re.match(r"^\s*run:\s*\|", line):
                in_run_block = True
                run_indent = indent
            elif re.match(r"^\s*run:\s+", line):
                self.assertNotIn(
                    "${{",
                    line,
                    f"Unsafe expression interpolation in inline run at line {lineno}: {line}",
                )


if __name__ == "__main__":
    unittest.main()
