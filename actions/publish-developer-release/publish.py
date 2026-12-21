#!/usr/bin/env python3
"""Publish a ZimaOS native .raw release to the ZimaOS Developer Center API."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

APP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
RELEASE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
VALID_CHANNELS = ("dev", "beta", "stable")


class PublishError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise PublishError("Developer Center redirects are not allowed; configure the final developers-url")


class Client:
    def __init__(self, base_url, token, timeout=120):
        parsed = urllib.parse.urlsplit(base_url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise PublishError("developers-url must be an HTTP(S) base URL without credentials, query, or fragment")
        if not token or any(ch in token for ch in "\r\n"):
            raise PublishError("publish-token is missing or invalid")
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.opener = urllib.request.build_opener(NoRedirect)

    def safe(self, message):
        return str(message).replace(self.token, "[redacted]")[:1500]

    def request_json(self, method, path, body=None, headers=None):
        req_headers = {
            "Authorization": "Bearer " + self.token,
            "Accept": "application/json",
            "User-Agent": "IceWhaleTech-publish-developer-release/1.0",
            **(headers or {}),
        }
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=req_headers)
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read(4 << 20)
                if not raw:
                    return {}
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as err:
            detail = "Request rejected"
            try:
                err_body = json.loads(err.read(1 << 20).decode("utf-8", errors="replace"))
                if isinstance(err_body, dict):
                    code = err_body.get("error") or err_body.get("code") or ""
                    msg = err_body.get("message") or ""
                    if code and msg:
                        detail = f"{code}: {msg}"
                    elif msg or code:
                        detail = str(msg or code)
            except (ValueError, AttributeError):
                pass
            err.close()
            raise PublishError(f"HTTP {err.code} on {method} {path}: {self.safe(detail)}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            raise PublishError(f"Request failed on {method} {path}: " + self.safe(err)) from None
        except (ValueError, TypeError):
            raise PublishError(f"Developer Center returned invalid JSON on {method} {path}") from None


def value(name, default=""):
    return os.environ.get("INPUT_" + name.upper().replace("-", "_"), default).strip()


def raw_value(name):
    return os.environ.get("INPUT_" + name.upper().replace("-", "_"), "")


def parse_bool(name, default=True):
    raw = value(name)
    if not raw:
        return default
    lowered = raw.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    raise PublishError(f"{name} must be 'true' or 'false'")


def sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def emit(outputs):
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8") as stream:
        for k, v in outputs.items():
            text = str(v)
            if "\n" in text or "\r" in text:
                raise PublishError(f"Invalid multiline output for {k}")
            stream.write(f"{k}={text}\n")


def format_checks_table(checks):
    if not checks:
        return "(no admission checks reported)"
    lines = ["| Layer | Check | Status | Message |", "| --- | --- | --- | --- |"]
    for chk in checks:
        layer = str(chk.get("layer", "-")).replace("|", "\\|")
        code = str(chk.get("code") or chk.get("name") or chk.get("id") or "-").replace("|", "\\|")
        status = str(chk.get("status", "-")).replace("|", "\\|")
        msg = str(chk.get("message", "")).replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {layer} | `{code}` | {status} | {msg} |")
    return "\n".join(lines)


def write_summary(app_id, version, channel, release_id, status, passed, report, uploaded):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    checks = report.get("checks", []) if isinstance(report, dict) else []
    with open(summary_path, "a", encoding="utf-8") as stream:
        stream.write(
            f"### ZimaOS Developer Center Release\n\n"
            f"- App: `{app_id}` `v{version}` (`{channel}`)\n"
            f"- Release ID: `{release_id}`\n"
            f"- Status: `{status}` | Admission passed: `{str(passed).lower()}`\n"
        )
        if uploaded:
            stream.write("- Artifacts:\n")
            for arch, digest, size in uploaded:
                stream.write(f"  - `{arch}`: `{digest}` ({size} bytes)\n")
        if checks:
            stream.write("\n" + format_checks_table(checks) + "\n")


def main():
    developers_url = value("developers-url")
    publish_token = raw_value("publish-token").strip()
    app_id = value("app-id").lower()
    version = value("version").lstrip("vV")
    channel = value("channel", "dev").lower()
    manifest_in = value("manifest-path")
    amd64_in = value("amd64-raw")
    arm64_in = value("arm64-raw")
    min_os_version = value("min-os-version")
    changelog = raw_value("changelog").strip()
    submit = parse_bool("submit", True)

    timeout_raw = value("timeout", "120")
    try:
        timeout = int(timeout_raw)
    except ValueError:
        raise PublishError("timeout must be an integer number of seconds") from None
    if not 1 <= timeout <= 1800:
        raise PublishError("timeout must be between 1 and 1800 seconds")

    if not APP_ID_RE.fullmatch(app_id):
        raise PublishError(f"Invalid app-id: {app_id!r}")
    if not version or any(ch.isspace() for ch in version):
        raise PublishError("version is required and must not contain whitespace")
    if channel not in VALID_CHANNELS:
        raise PublishError(f"Invalid channel {channel!r} (expected dev, beta, or stable)")
    if not manifest_in:
        raise PublishError("manifest-path is required")

    manifest_path = Path(manifest_in)
    if not manifest_path.is_file():
        raise PublishError(f"manifest-path is not a regular file: {manifest_path}")
    try:
        manifest_obj = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as err:
        raise PublishError(f"manifest-path contains invalid JSON: {err}") from None
    if not isinstance(manifest_obj, dict):
        raise PublishError("manifest-path must contain a JSON object")

    artifact_files = []
    if amd64_in:
        p = Path(amd64_in)
        if not p.is_file() or p.stat().st_size == 0:
            raise PublishError(f"amd64-raw must be a non-empty regular file: {p}")
        artifact_files.append(("amd64", p))
    if arm64_in:
        p = Path(arm64_in)
        if not p.is_file() or p.stat().st_size == 0:
            raise PublishError(f"arm64-raw must be a non-empty regular file: {p}")
        artifact_files.append(("arm64", p))
    if not artifact_files:
        raise PublishError("Provide at least one of amd64-raw or arm64-raw")

    client = Client(developers_url, publish_token, timeout=timeout)

    # 1. Create draft release
    create_body = {
        "version": version,
        "channel": channel,
        "payload": {"manifest": manifest_obj},
    }
    if min_os_version:
        create_body["min_os_version"] = min_os_version
    if changelog:
        create_body["changelog"] = changelog

    created = client.request_json(
        "POST",
        f"/api/v1/apps/{urllib.parse.quote(app_id, safe='')}/releases",
        body=json.dumps(create_body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    release = created.get("release") if isinstance(created, dict) else None
    release_id = release.get("id", "") if isinstance(release, dict) else ""
    status = str(release.get("status", "draft")) if isinstance(release, dict) else "draft"
    if not isinstance(release_id, str) or not RELEASE_ID_RE.fullmatch(release_id):
        raise PublishError("Developer Center returned an invalid release ID")
    print(f"Created release {release_id} for {app_id} v{version} ({channel})", flush=True)

    # 2. Upload artifacts
    uploaded = []
    for arch, art_path in artifact_files:
        local_sha = sha256_file(art_path)
        size_bytes = art_path.stat().st_size
        with art_path.open("rb") as stream:
            art_resp = client.request_json(
                "PUT",
                f"/api/v1/releases/{release_id}/artifacts/{arch}",
                body=stream,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(size_bytes),
                },
            )
        art_info = art_resp.get("artifact") if isinstance(art_resp, dict) else None
        remote_sha = str(art_info.get("sha256", "")).lower() if isinstance(art_info, dict) else ""
        if remote_sha and remote_sha != local_sha:
            raise PublishError(
                f"Uploaded {arch} artifact SHA-256 mismatch: local {local_sha}, remote {remote_sha}"
            )
        uploaded.append((arch, local_sha, size_bytes))
        print(f"Uploaded {arch} artifact ({size_bytes} bytes, sha256={local_sha})", flush=True)

    # 3. Run automated 5-layer admission validation
    val_resp = client.request_json("POST", f"/api/v1/releases/{release_id}/validate")
    report = val_resp.get("report") if isinstance(val_resp, dict) else None
    if not isinstance(report, dict):
        raise PublishError("Developer Center returned invalid admission report")

    passed = bool(report.get("passed"))
    checks = report.get("checks") if isinstance(report.get("checks"), list) else []
    table = format_checks_table(checks)
    print(f"Admission report ({report.get('risk_level', 'unknown')} risk): passed={passed}", flush=True)
    print(table, flush=True)

    if not passed:
        emit({"release-id": release_id, "status": status, "admission-passed": "false"})
        write_summary(app_id, version, channel, release_id, status, False, report, uploaded)
        failed_checks = [
            f"[{c.get('layer', '-')}] {c.get('code') or c.get('name') or '-'}: {c.get('message', '')}"
            for c in checks
            if isinstance(c, dict) and c.get("status") == "fail"
        ]
        detail = "; ".join(failed_checks) or str(report.get("summary") or "admission checks failed")
        raise PublishError(f"Admission validation failed for {release_id}: {client.safe(detail)}")

    # 4. Submit for admin review & Ed25519 notarization (when submit=true)
    if submit:
        sub_resp = client.request_json("POST", f"/api/v1/releases/{release_id}/submit")
        sub_rel = sub_resp.get("release") if isinstance(sub_resp, dict) else None
        if isinstance(sub_rel, dict) and sub_rel.get("status"):
            status = str(sub_rel["status"])
        else:
            status = "pending_review"
        print(f"Submitted release {release_id} for review (status={status})", flush=True)

    emit({"release-id": release_id, "status": status, "admission-passed": "true"})
    write_summary(app_id, version, channel, release_id, status, True, report, uploaded)


if __name__ == "__main__":
    try:
        main()
    except PublishError as error:
        token = raw_value("publish-token").strip()
        msg = str(error).replace(token, "[redacted]") if token else str(error)
        print("Developer release publication failed: " + msg, file=sys.stderr)
        sys.exit(1)
