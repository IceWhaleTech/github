#!/usr/bin/env python3
"""Publish a ZimaOS native .raw release to the ZimaOS Developer Center API."""
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

APP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
RELEASE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
VALID_CHANNELS = ("dev", "beta", "stable", "auto")
MAX_ICON_BYTES = 2 * 1024 * 1024
UNSQUASHFS_TIMEOUT = 30
SVG_PREFIXES = ("<svg", "<?xml", "<!doctype svg", "<!--")
MODULES_PREFIX = "usr/share/casaos/www/modules/"
LOCALE_TAG_RE = re.compile(r"^([A-Za-z]{2,3})(?:-([A-Za-z]{4}))?(?:-([A-Za-z]{2}|[0-9]{3}))?$")
MAX_CHANGELOG_LOCALES = 32
MAX_CHANGELOG_ENTRY_CHARS = 65536
MAX_CHANGELOG_TOTAL_CHARS = 524288


class PublishError(Exception):
    def __init__(self, message, status_code=None, error_code=""):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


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
            code = ""
            try:
                err_body = json.loads(err.read(1 << 20).decode("utf-8", errors="replace"))
                if isinstance(err_body, dict):
                    code = str(err_body.get("error") or err_body.get("code") or "")
                    msg = str(err_body.get("message") or "")
                    if code and msg:
                        detail = f"{code}: {msg}"
                    elif msg or code:
                        detail = str(msg or code)
            except (ValueError, AttributeError):
                pass
            err.close()
            raise PublishError(
                f"HTTP {err.code} on {method} {path}: {self.safe(detail)}",
                status_code=err.code,
                error_code=code,
            ) from None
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


def write_summary(
    app_id,
    version,
    channel,
    release_id,
    status,
    passed,
    report,
    uploaded,
    icon_status="skipped",
    icon_url="",
    icon_reason="",
    idempotent_skip=False,
    changelog_locales=None,
):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    checks = report.get("checks", []) if isinstance(report, dict) else []
    icon_line = f"`{icon_status}`"
    if icon_url:
        icon_line += f" ({icon_url})"
    elif icon_reason:
        icon_line += f" ({icon_reason})"
    locales_line = ""
    if changelog_locales:
        locales_line = "- Changelog locales: " + ", ".join(f"`{loc}`" for loc in changelog_locales) + "\n"
    with open(summary_path, "a", encoding="utf-8") as stream:
        stream.write(
            f"### ZimaOS Developer Center Release\n\n"
            f"- App: `{app_id}` `v{version}` (`{channel}`)\n"
            f"- Release ID: `{release_id}`\n"
            f"- Status: `{status}` | Admission passed: `{str(passed).lower()}`"
            + (" | Idempotent skip: `true`" if idempotent_skip else "")
            + f"\n- Icon sync: {icon_line}\n"
            + locales_line
        )
        if uploaded:
            stream.write("- Artifacts:\n")
            for arch, digest, size in uploaded:
                stream.write(f"  - `{arch}`: `{digest}` ({size} bytes)\n")
        if checks:
            stream.write("\n" + format_checks_table(checks) + "\n")


def resolve_channel(channel, version):
    if channel != "auto":
        return channel
    without_build = version.split("+", 1)[0]
    prerelease = without_build.split("-", 1)[1].lower() if "-" in without_build else without_build.lower()
    if "alpha" in prerelease or "dev" in prerelease:
        return "dev"
    return "beta"


def normalize_locale_key(raw):
    if not isinstance(raw, str) or not raw:
        return None
    if any(ch.isspace() for ch in raw) or "/" in raw or "\\" in raw or ".." in raw or "\x00" in raw:
        return None
    candidate = raw.replace("_", "-")
    match = LOCALE_TAG_RE.fullmatch(candidate)
    if not match:
        return None
    lang, script, region = match.groups()
    parts = [lang.lower()]
    if script:
        parts.append(script[0].upper() + script[1:].lower())
    if region:
        parts.append(region.upper())
    return "-".join(parts)


def normalize_changelog_i18n(raw_map):
    if not isinstance(raw_map, dict):
        raise PublishError("changelog-i18n payload must be a JSON object mapping BCP-47 locales to strings")
    normalized = {}
    total_chars = 0
    for raw_key, raw_val in raw_map.items():
        if not isinstance(raw_key, str):
            raise PublishError("changelog-i18n locale keys must be strings")
        locale = normalize_locale_key(raw_key)
        if not locale:
            raise PublishError(f"Invalid BCP-47 changelog locale key: {raw_key!r}")
        if locale in normalized:
            raise PublishError(f"Duplicate changelog locale key after normalization: {raw_key!r} -> {locale!r}")
        if not isinstance(raw_val, str) or not raw_val.strip():
            raise PublishError(f"Changelog entry for locale {locale!r} must be a non-empty string")
        text = raw_val.strip()
        if len(text) > MAX_CHANGELOG_ENTRY_CHARS:
            raise PublishError(
                f"Changelog entry for locale {locale!r} exceeds {MAX_CHANGELOG_ENTRY_CHARS} character limit"
            )
        total_chars += len(text)
        normalized[locale] = text
    if not normalized:
        raise PublishError("changelog-i18n must contain at least one non-empty locale entry")
    if len(normalized) > MAX_CHANGELOG_LOCALES:
        raise PublishError(f"changelog-i18n exceeds maximum of {MAX_CHANGELOG_LOCALES} locales")
    if total_chars > MAX_CHANGELOG_TOTAL_CHARS:
        raise PublishError(f"changelog-i18n exceeds total {MAX_CHANGELOG_TOTAL_CHARS} character limit")
    return dict(sorted(normalized.items()))


def _backfill_legacy_changelogs(i18n_map):
    changelog = i18n_map.get("en") or i18n_map.get("en-US") or next(iter(i18n_map.values()), "")
    changelog_zh = i18n_map.get("zh-CN") or i18n_map.get("zh-Hans") or i18n_map.get("zh") or ""
    return changelog, changelog_zh


def resolve_changelogs(changelog_inline, changelog_file_in, changelog_i18n_json_in, default_locale_in):
    provided = [
        name
        for name, val in (
            ("changelog", changelog_inline),
            ("changelog-file", changelog_file_in),
            ("changelog-i18n-json", changelog_i18n_json_in),
        )
        if val
    ]
    if len(provided) > 1:
        raise PublishError(
            "Provide at most one of changelog, changelog-file, or changelog-i18n-json "
            f"(got: {', '.join(provided)})"
        )

    default_locale = normalize_locale_key(default_locale_in or "en")
    if not default_locale:
        raise PublishError(f"Invalid default-changelog-locale: {default_locale_in!r}")

    if changelog_i18n_json_in:
        try:
            parsed = json.loads(changelog_i18n_json_in)
        except ValueError as err:
            raise PublishError(f"changelog-i18n-json contains invalid JSON: {err}") from None
        i18n = normalize_changelog_i18n(parsed)
        changelog, changelog_zh = _backfill_legacy_changelogs(i18n)
        return changelog, changelog_zh, i18n, list(i18n.keys())

    if changelog_file_in:
        path = Path(changelog_file_in)
        if not path.is_file():
            raise PublishError(f"changelog-file is not a regular file: {path}")
        try:
            raw_text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as err:
            raise PublishError(f"changelog-file must be valid UTF-8: {err}") from None

        if path.suffix.lower() == ".json":
            try:
                parsed = json.loads(raw_text)
            except ValueError as err:
                raise PublishError(f"changelog-file JSON is invalid: {err}") from None
            i18n = normalize_changelog_i18n(parsed)
            changelog, changelog_zh = _backfill_legacy_changelogs(i18n)
            return changelog, changelog_zh, i18n, list(i18n.keys())

        base_text = raw_text.strip()
        raw_entries = {}
        if base_text:
            raw_entries[default_locale] = base_text

        prefix = f"{path.stem}."
        suffix = path.suffix
        siblings_found = False
        for sibling in sorted(path.parent.iterdir(), key=lambda item: item.name):
            if sibling == path or not sibling.is_file():
                continue
            name = sibling.name
            if not name.startswith(prefix):
                continue
            if suffix:
                if not name.endswith(suffix):
                    continue
                locale_part = name[len(prefix):-len(suffix)]
            else:
                locale_part = name[len(prefix):]
            if not locale_part or "." in locale_part:
                continue
            locale = normalize_locale_key(locale_part)
            if not locale:
                continue
            try:
                sib_text = sibling.read_text(encoding="utf-8").strip()
            except UnicodeDecodeError as err:
                raise PublishError(f"Sibling changelog file must be valid UTF-8 ({sibling.name}): {err}") from None
            if not sib_text:
                continue
            if locale in raw_entries:
                raise PublishError(
                    f"Conflicting changelog locale {locale!r} from sibling file {sibling.name}"
                )
            raw_entries[locale] = sib_text
            siblings_found = True

        if not raw_entries:
            return "", "", None, []
        if not siblings_found and default_locale == "en":
            return base_text, "", None, ["en"]
        i18n = normalize_changelog_i18n(raw_entries)
        changelog, changelog_zh = _backfill_legacy_changelogs(i18n)
        return changelog, changelog_zh, i18n, list(i18n.keys())

    if changelog_inline:
        if default_locale == "en":
            return changelog_inline, "", None, ["en"]
        i18n = normalize_changelog_i18n({default_locale: changelog_inline})
        changelog, changelog_zh = _backfill_legacy_changelogs(i18n)
        return changelog, changelog_zh, i18n, list(i18n.keys())

    return "", "", None, []


def parse_external_mirrors(raw_json):
    if not raw_json:
        return None
    try:
        parsed = json.loads(raw_json)
    except ValueError as err:
        raise PublishError(f"external-mirrors-json contains invalid JSON: {err}") from None
    if not isinstance(parsed, dict):
        raise PublishError("external-mirrors-json must be a JSON object mapping arch to URL lists")
    cleaned = {}
    for arch, urls in parsed.items():
        if not isinstance(arch, str) or not arch.strip() or any(ch.isspace() for ch in arch.strip()):
            raise PublishError(f"Invalid architecture key in external-mirrors-json: {arch!r}")
        if not isinstance(urls, list) or not urls:
            raise PublishError(f"external-mirrors-json[{arch!r}] must be a non-empty list of URLs")
        cleaned_urls = []
        for item in urls:
            if not isinstance(item, str) or not item.strip():
                raise PublishError(f"Invalid mirror URL in external-mirrors-json[{arch!r}]")
            candidate = item.strip()
            if any(ch.isspace() for ch in candidate):
                raise PublishError(f"Mirror URL must not contain whitespace: {candidate!r}")
            split = urllib.parse.urlsplit(candidate)
            if split.scheme not in ("http", "https") or not split.netloc:
                raise PublishError(f"Mirror URL must be http(s)://: {candidate!r}")
            cleaned_urls.append(candidate)
        cleaned[arch.strip()] = cleaned_urls
    return cleaned or None


def lookup_existing_release(client, app_id, version, channel):
    detail = client.request_json("GET", f"/api/v1/apps/{urllib.parse.quote(app_id, safe='')}")
    releases = detail.get("releases") if isinstance(detail, dict) else None
    if not isinstance(releases, list):
        raise PublishError("Developer Center returned invalid app release list during 409 recovery")
    for rel in releases:
        if not isinstance(rel, dict):
            continue
        if str(rel.get("version", "")) == version and str(rel.get("channel", "")).lower() == channel:
            return rel
    raise PublishError(
        f"Release {app_id} v{version} ({channel}) already exists (409), "
        "but no matching release was returned by Developer Center"
    )


def detect_icon_mime(data, filename_hint=""):
    if not data:
        raise PublishError("Icon file is empty")
    if len(data) > MAX_ICON_BYTES:
        raise PublishError(f"Icon file exceeds {MAX_ICON_BYTES} bytes limit ({len(data)} bytes)")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    try:
        text = data.decode("utf-8").lstrip("\ufeff \t\r\n").lower()
    except UnicodeDecodeError:
        text = ""
    if text and "<svg" in text and "</svg>" in text and text.startswith(SVG_PREFIXES):
        return "image/svg+xml"
    ext = Path(filename_hint).suffix.lower() if filename_hint else ""
    raise PublishError(
        f"Unsupported or invalid icon format ({ext or 'unknown'}); expected PNG, WebP, JPEG, or SVG"
    )


def extract_manifest_icon_decl(manifest_obj):
    entries = manifest_obj.get("entries")
    if isinstance(entries, dict):
        main_entry = entries.get("main")
        if isinstance(main_entry, dict):
            icon = main_entry.get("icon")
            if isinstance(icon, str) and icon.strip():
                return icon.strip()
        for key in sorted(k for k in entries.keys() if isinstance(k, str)):
            entry = entries[key]
            if isinstance(entry, dict):
                icon = entry.get("icon")
                if isinstance(icon, str) and icon.strip():
                    return icon.strip()
    ui = manifest_obj.get("ui")
    if isinstance(ui, dict):
        icon = ui.get("icon")
        if isinstance(icon, str) and icon.strip():
            return icon.strip()
    return ""


def _normalize_squashfs_rel(raw_rel):
    if not raw_rel or "\x00" in raw_rel or "\\" in raw_rel or raw_rel.startswith("/"):
        raise PublishError(f"Invalid relative icon path in manifest: {raw_rel!r}")
    if ".." in raw_rel.split("/"):
        raise PublishError(f"Path traversal is not allowed in manifest icon path: {raw_rel!r}")
    norm = posixpath.normpath(raw_rel)
    if norm in ("", ".", "..") or norm.startswith("../") or norm.startswith("/") or ".." in norm.split("/"):
        raise PublishError(f"Path traversal is not allowed in manifest icon path: {raw_rel!r}")
    return norm


def resolve_squashfs_icon_path(icon_decl, app_id):
    decl = icon_decl.strip()
    if not decl:
        return None
    lower = decl.lower()
    if lower.startswith("http://") or lower.startswith("https://"):
        print(f"Skipping automatic icon extraction for external icon URL: {decl}", flush=True)
        return None
    if decl.startswith("content:/"):
        rel = _normalize_squashfs_rel(decl[len("content:/"):])
        if rel == MODULES_PREFIX.rstrip("/"):
            raise PublishError(f"Invalid modules icon path in manifest: {decl!r}")
        if rel.startswith(MODULES_PREFIX):
            return rel
        return f"{MODULES_PREFIX}{app_id}/{rel}"
    if decl.startswith("/modules/"):
        after = decl[len("/modules/"):]
        if "/" not in after:
            raise PublishError(f"Invalid /modules icon path in manifest: {decl!r}")
        pkg, raw_rel = after.split("/", 1)
        if not APP_ID_RE.fullmatch(pkg):
            raise PublishError(f"Invalid package ID in manifest icon path: {pkg!r}")
        rel = _normalize_squashfs_rel(raw_rel)
        return f"{MODULES_PREFIX}{pkg}/{rel}"
    if ".." in decl.split("/") or "\\" in decl or "\x00" in decl:
        raise PublishError(f"Unsafe icon path in manifest: {decl!r}")
    print(f"Warning: unsupported manifest icon declaration {decl!r}; skipping automatic icon extraction", flush=True)
    return None


def extract_icon_from_raw(artifact_files, squashfs_path):
    unsquashfs = shutil.which("unsquashfs")
    if not unsquashfs:
        print("Warning: unsquashfs is not installed; skipping automatic icon extraction", flush=True)
        return None
    for arch, raw_path in artifact_files:
        try:
            proc = subprocess.run(
                [unsquashfs, "-cat", str(raw_path), squashfs_path],
                capture_output=True,
                timeout=UNSQUASHFS_TIMEOUT,
            )
        except (subprocess.TimeoutExpired, OSError) as err:
            print(
                f"Warning: failed running unsquashfs on {arch} artifact for {squashfs_path!r}: {err}",
                flush=True,
            )
            continue
        if proc.returncode == 0 and proc.stdout:
            icon_mime = detect_icon_mime(proc.stdout, squashfs_path)
            return proc.stdout, icon_mime, f"{arch}:{squashfs_path}"
    print(f"Warning: icon {squashfs_path!r} was not found in .raw artifacts; skipping icon sync", flush=True)
    return None


def prepare_icon(icon_path_in, sync_icon, manifest_obj, app_id, artifact_files):
    if not sync_icon:
        print("Icon sync disabled (sync-icon=false); skipping.", flush=True)
        return None, "skipped", "disabled"
    if icon_path_in:
        p = Path(icon_path_in)
        if not p.is_file():
            raise PublishError(f"icon-path is not a regular file: {p}")
        size = p.stat().st_size
        if size == 0:
            raise PublishError(f"icon-path is empty: {p}")
        if size > MAX_ICON_BYTES:
            raise PublishError(f"icon-path exceeds {MAX_ICON_BYTES} bytes limit ({size} bytes): {p}")
        data = p.read_bytes()
        mime = detect_icon_mime(data, p.name)
        return (data, mime, str(p)), "pending", ""
    decl = extract_manifest_icon_decl(manifest_obj)
    if not decl:
        print("Warning: no local icon declared in manifest; skipping automatic icon sync", flush=True)
        return None, "skipped", "no manifest icon"
    squashfs_path = resolve_squashfs_icon_path(decl, app_id)
    if not squashfs_path:
        return None, "skipped", "external or non-local icon"
    extracted = extract_icon_from_raw(artifact_files, squashfs_path)
    if not extracted:
        return None, "skipped", "not extracted from .raw"
    return extracted, "pending", ""


def sync_app_icon(client, app_id, pending_icon):
    icon_bytes, icon_mime, source = pending_icon
    resp = client.request_json(
        "POST",
        f"/api/v1/apps/{urllib.parse.quote(app_id, safe='')}/icon",
        body=icon_bytes,
        headers={
            "Content-Type": icon_mime,
            "Content-Length": str(len(icon_bytes)),
        },
    )
    if not isinstance(resp, dict):
        raise PublishError("Developer Center returned invalid JSON on icon upload")
    raw_icon_url = str(resp.get("icon_url", "")).strip()
    icon_url = client.safe(raw_icon_url) if raw_icon_url else ""
    unchanged = bool(resp.get("unchanged"))
    icon_status = "unchanged" if unchanged else "synced"
    print(
        f"Icon {icon_status} from {source} ({icon_mime}, {len(icon_bytes)} bytes)"
        + (f": {icon_url}" if icon_url else ""),
        flush=True,
    )
    return icon_status, icon_url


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
    changelog_inline = raw_value("changelog").strip()
    changelog_file_in = value("changelog-file")
    changelog_i18n_json_in = raw_value("changelog-i18n-json").strip()
    default_changelog_locale_in = value("default-changelog-locale", "en")
    external_mirrors_in = raw_value("external-mirrors-json").strip()
    submit = parse_bool("submit", True)
    icon_path_in = value("icon-path")
    sync_icon = parse_bool("sync-icon", True)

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
        raise PublishError(f"Invalid channel {channel!r} (expected dev, beta, stable, or auto)")
    channel = resolve_channel(channel, version)
    changelog, changelog_zh, changelog_i18n, changelog_locales = resolve_changelogs(
        changelog_inline,
        changelog_file_in,
        changelog_i18n_json_in,
        default_changelog_locale_in,
    )
    external_mirrors = parse_external_mirrors(external_mirrors_in)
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

    pending_icon, icon_status, icon_reason = prepare_icon(
        icon_path_in, sync_icon, manifest_obj, app_id, artifact_files
    )

    client = Client(developers_url, publish_token, timeout=timeout)

    # 1. Create draft release (with 409 release_exists idempotent lookup)
    create_body = {
        "version": version,
        "channel": channel,
        "payload": {"manifest": manifest_obj},
    }
    if min_os_version:
        create_body["min_os_version"] = min_os_version
    if changelog:
        create_body["changelog"] = changelog
    if changelog_zh:
        create_body["changelog_zh"] = changelog_zh
    if changelog_i18n is not None:
        create_body["changelog_i18n"] = changelog_i18n
    if external_mirrors is not None:
        create_body["external_mirrors"] = external_mirrors
    if changelog_locales:
        print(f"Changelog locales: {', '.join(changelog_locales)}", flush=True)

    try:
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
    except PublishError as err:
        if err.status_code != 409 or err.error_code not in ("", "release_exists"):
            raise
        existing = lookup_existing_release(client, app_id, version, channel)
        release_id = existing.get("id", "")
        status = str(existing.get("status", ""))
        if not isinstance(release_id, str) or not RELEASE_ID_RE.fullmatch(release_id):
            raise PublishError("Developer Center returned an invalid existing release ID") from None
        if status in ("published", "pending_review"):
            icon_url = ""
            if pending_icon is not None:
                icon_status, icon_url = sync_app_icon(client, app_id, pending_icon)
            print(
                f"Release {release_id} for {app_id} v{version} ({channel}) already has status={status}; "
                "skipping release upload and submit",
                flush=True,
            )
            emit(
                {
                    "release-id": release_id,
                    "status": status,
                    "admission-passed": "true",
                    "icon-url": icon_url,
                    "idempotent-skip": "true",
                }
            )
            write_summary(
                app_id,
                version,
                channel,
                release_id,
                status,
                True,
                existing.get("latest_admission_report") or {},
                [],
                icon_status=icon_status,
                icon_url=icon_url,
                icon_reason=icon_reason,
                idempotent_skip=True,
                changelog_locales=changelog_locales,
            )
            return
        if status not in ("draft", "rejected"):
            raise PublishError(
                f"Existing release {release_id} for {app_id} v{version} ({channel}) "
                f"has non-editable status {status!r}"
            ) from None
        print(f"Reusing existing {status} release {release_id} for {app_id} v{version} ({channel})", flush=True)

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
        emit(
            {
                "release-id": release_id,
                "status": status,
                "admission-passed": "false",
                "icon-url": "",
                "idempotent-skip": "false",
            }
        )
        write_summary(
            app_id,
            version,
            channel,
            release_id,
            status,
            False,
            report,
            uploaded,
            icon_status="skipped",
            icon_url="",
            icon_reason="admission failed",
            changelog_locales=changelog_locales,
        )
        failed_checks = [
            f"[{c.get('layer', '-')}] {c.get('code') or c.get('name') or '-'}: {c.get('message', '')}"
            for c in checks
            if isinstance(c, dict) and c.get("status") == "fail"
        ]
        detail = "; ".join(failed_checks) or str(report.get("summary") or "admission checks failed")
        raise PublishError(f"Admission validation failed for {release_id}: {client.safe(detail)}")

    # 3b. Sync app icon after admission validation passes and before final submit
    icon_url = ""
    if pending_icon is not None:
        icon_status, icon_url = sync_app_icon(client, app_id, pending_icon)

    # 4. Submit for admin review & Ed25519 notarization (when submit=true)
    if submit:
        sub_resp = client.request_json("POST", f"/api/v1/releases/{release_id}/submit")
        sub_rel = sub_resp.get("release") if isinstance(sub_resp, dict) else None
        if isinstance(sub_rel, dict) and sub_rel.get("status"):
            status = str(sub_rel["status"])
        else:
            status = "pending_review"
        print(f"Submitted release {release_id} for review (status={status})", flush=True)

    emit(
        {
            "release-id": release_id,
            "status": status,
            "admission-passed": "true",
            "icon-url": icon_url,
            "idempotent-skip": "false",
        }
    )
    write_summary(
        app_id,
        version,
        channel,
        release_id,
        status,
        True,
        report,
        uploaded,
        icon_status=icon_status,
        icon_url=icon_url,
        icon_reason=icon_reason,
        changelog_locales=changelog_locales,
    )


if __name__ == "__main__":
    try:
        main()
    except PublishError as error:
        token = raw_value("publish-token").strip()
        msg = str(error).replace(token, "[redacted]") if token else str(error)
        print("Developer release publication failed: " + msg, file=sys.stderr)
        sys.exit(1)
