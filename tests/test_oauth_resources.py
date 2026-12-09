import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "actions" / "oauth-resources"))
import export as oauth_export  # noqa: E402


SINGLE_OPENAPI = """\
openapi: 3.0.3
info:
  title: AI Gateway
  version: v1
x-zima-resource:
  audience: urn:zimaos:ai
  namespace: zimaos:ai
  title:
    en: AI models & generation
    zh-CN: AI 模型与生成
  definitions:
    - name: zimaos:ai:read
      effect: read
      title:
        en: View AI models
        zh-CN: 查看 AI 模型
      requires_consent: true
      application_available: true
      application_default: false
    - name: zimaos:ai:video:generate
      effect: write
      title:
        en: Generate videos
        zh-CN: 生成视频
      requires_consent: true
      application_available: true
      application_default: false
      requires_scopes:
        - zimaos:ai:read
  operations:
    listAIModels:
      required_scopes: [zimaos:ai:read]
      effect: read
      application_allowed: true
      path_access: none
    submitVideoGeneration:
      required_scopes: [zimaos:ai:read, zimaos:ai:video:generate]
      effect: write
      application_allowed: true
      path_access: none
paths:
  /models:
    get:
      operationId: listAIModels
  /videos/generations:
    post:
      operationId: submitVideoGeneration
"""

MULTI_OPENAPI = """\
openapi: 3.0.3
info:
  title: Agent Management
  version: v1
x-zima-resources:
  - audience: urn:zimaos:media
    namespace: zimaos:media
    title:
      en: Media execution
      zh-CN: 媒体执行
    definitions:
      - name: zimaos:media:read
        effect: read
        requires_consent: true
        application_available: true
        application_default: false
    operations:
      mediaListJobs:
        required_scopes: [zimaos:media:read]
        effect: read
        application_allowed: true
        path_access: none
  - audience: urn:zimaos:agent
    namespace: zimaos:agent
    title:
      en: Agent resources
      zh-CN: Agent 资源配置
    definitions:
      - name: zimaos:agent:resources:read
        effect: read
        requires_consent: true
        application_available: false
        application_default: false
    operations:
      getResourceSettings:
        required_scopes: [zimaos:agent:resources:read]
        effect: read
        application_allowed: false
        administrative: true
paths:
  /media/jobs:
    get:
      operationId: mediaListJobs
  /settings/resources:
    get:
      operationId: getResourceSettings
"""


class OAuthResourcesTests(unittest.TestCase):
    def test_single_resource_export_and_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = root / "openapi.yaml"
            spec.write_text(SINGLE_OPENAPI, encoding="utf-8")
            out_dir = root / "resources.d"

            files = oauth_export.run(str(spec), "export", out_dir)
            self.assertEqual(files, [out_dir / "zimaos-ai.json"])
            self.assertEqual(stat.S_IMODE(out_dir.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o644)

            data = json.loads(files[0].read_text(encoding="utf-8"))
            self.assertEqual(data["schema_version"], 1)
            self.assertEqual(data["audience"], "urn:zimaos:ai")
            self.assertEqual(len(data["definitions"]), 2)
            self.assertIn("submitVideoGeneration", data["operations"])

            verified = oauth_export.run(str(spec), "check", out_dir, verify_files=True)
            self.assertEqual(verified, files)

    def test_multi_resource_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = root / "openapi.yaml"
            spec.write_text(MULTI_OPENAPI, encoding="utf-8")
            out_dir = root / "resources.d"

            files = oauth_export.run(str(spec), "export", out_dir)
            self.assertEqual(
                [p.name for p in files],
                ["zimaos-media.json", "zimaos-agent.json"],
            )
            for path in files:
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)

    def test_rejects_unknown_operation_id(self):
        bad = SINGLE_OPENAPI.replace("submitVideoGeneration:", "ghostOp:", 1)
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "openapi.yaml"
            spec.write_text(bad, encoding="utf-8")
            with self.assertRaisesRegex(oauth_export.OAuthResourceError, "unknown operationIds"):
                oauth_export.run(str(spec), "check", Path(tmp) / "out")

    def test_rejects_scope_outside_namespace(self):
        bad = SINGLE_OPENAPI.replace("name: zimaos:ai:read", "name: zimaos:other:read", 1)
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "openapi.yaml"
            spec.write_text(bad, encoding="utf-8")
            with self.assertRaisesRegex(oauth_export.OAuthResourceError, "outside namespace"):
                oauth_export.run(str(spec), "check", Path(tmp) / "out")

    def test_rejects_application_default_true(self):
        bad = SINGLE_OPENAPI.replace("requires_consent: true\n      application_available: true\n      application_default: false", "requires_consent: false\n      application_available: true\n      application_default: true", 1)
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "openapi.yaml"
            spec.write_text(bad, encoding="utf-8")
            with self.assertRaisesRegex(oauth_export.OAuthResourceError, "application_default"):
                oauth_export.run(str(spec), "check", Path(tmp) / "out")

    def test_rejects_duplicate_audience_across_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = root / "a.yaml"
            b = root / "b.yaml"
            a.write_text(SINGLE_OPENAPI, encoding="utf-8")
            b.write_text(SINGLE_OPENAPI, encoding="utf-8")
            with self.assertRaisesRegex(oauth_export.OAuthResourceError, "duplicate audience"):
                oauth_export.run(f"{a}\n{b}", "check", root / "out")

    def test_verify_files_catches_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = root / "openapi.yaml"
            spec.write_text(SINGLE_OPENAPI, encoding="utf-8")
            out_dir = root / "resources.d"
            files = oauth_export.run(str(spec), "export", out_dir)
            files[0].write_text("{}\n", encoding="utf-8")
            with self.assertRaisesRegex(oauth_export.OAuthResourceError, "drifted"):
                oauth_export.run(str(spec), "check", out_dir, verify_files=True)


if __name__ == "__main__":
    unittest.main()
