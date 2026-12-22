#!/usr/bin/env python3
"""Verify signed ZimaOS native .raw modules and prepare OSS, Developers, GitHub, and E2E metadata."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import urllib.parse

APP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?$")
PRERELEASE_RE = re.compile(r"-(alpha|beta|rc|dev|pre)\b|-(alpha|beta|rc)[0-9]|-", re.IGNORECASE)
VALID_ARCHES = ("amd64", "arm64")
VALID_CHANGELOG_FALLBACKS = ("none", "git")
SQUASHFS_MAGICS = (b"hsqs", b"sqsh")

DEFAULT_R2_PRIMARY_BASE = "https://dl-apac.zimaos.com"
DEFAULT_R2_MIRROR_BASES = (
    "https://dl-enam.zimaos.com",
    "https://dl-oc.zimaos.com",
    "https://dl-weur.zimaos.com",
    "https://dl-eeur.zimaos.com",
    "https://dl-wnam.zimaos.com",
)


class PrepareError(RuntimeError):
    """Raised when native module verification or release preparation fails."""


def _get(env: dict[str, str], name: str, default: str = "") -> str:
    return env.get("INPUT_" + name.upper().replace("-", "_"), default).strip()


def _get_raw(env: dict[str, str], name: str) -> str:
    return env.get("INPUT_" + name.upper().replace("-", "_"), "")


def _parse_bool(raw: str, name: str, default: bool = False) -> bool:
    val = raw.strip().lower()
    if not val:
        return default
    if val in ("true", "1", "yes"):
        return True
    if val in ("false", "0", "no"):
        return False
    raise PrepareError(f"{name} must be 'true' or 'false' (got {raw!r})")


def _validate_base_url(raw: str, name: str) -> str:
    candidate = raw.strip()
    if any(ch.isspace() for ch in candidate):
        raise PrepareError(f"{name} must not contain whitespace: {candidate!r}")
    parsed = urllib.parse.urlsplit(candidate)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise PrepareError(f"{name} must be a valid HTTP(S) base URL without credentials, query, or fragment")
    return candidate.rstrip("/")


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_arches(raw: str) -> list[str]:
    arches: list[str] = []
    for item in (raw or "amd64,arm64").split(","):
        arch = item.strip().lower()
        if not arch:
            continue
        if arch not in VALID_ARCHES:
            raise PrepareError(f"Unsupported architecture {arch!r} in arches (expected amd64 and/or arm64)")
        if arch not in arches:
            arches.append(arch)
    if not arches:
        raise PrepareError("arches must specify at least one architecture (amd64 and/or arm64)")
    return arches


def verify_raw_artifact(raw_path: Path, app_id: str, arch: str, expected_version: str) -> dict[str, object]:
    if not raw_path.is_file() or raw_path.stat().st_size <= 0:
        raise PrepareError(f"Missing or empty {arch} RAW artifact: {raw_path}")

    with raw_path.open("rb") as stream:
        magic = stream.read(4)
    if magic not in SQUASHFS_MAGICS:
        raise PrepareError(
            f"{raw_path} is not a valid SquashFS image (bad magic header {magic!r})"
        )

    meta_path = Path(f"{raw_path}.meta.json")
    if not meta_path.is_file() or meta_path.stat().st_size <= 0:
        raise PrepareError(f"Missing or empty {arch} RAW metadata sidecar: {meta_path}")

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PrepareError(f"Invalid JSON in {meta_path}: {exc}") from None
    if not isinstance(meta, dict):
        raise PrepareError(f"{meta_path} must contain a JSON object")

    if meta.get("signed") is not True:
        raise PrepareError(f"{meta_path}: signed must be true")
    sig = meta.get("signature")
    if not isinstance(sig, str) or not sig.strip():
        raise PrepareError(f"{meta_path}: signature must be a non-empty string")

    meta_name = meta.get("name")
    if meta_name is not None and str(meta_name) != app_id:
        raise PrepareError(f"{meta_path}: unexpected name {meta_name!r} != {app_id!r}")
    meta_arch = meta.get("arch")
    if meta_arch is not None and str(meta_arch).lower() != arch:
        raise PrepareError(f"{meta_path}: unexpected arch {meta_arch!r} != {arch!r}")
    meta_ver = meta.get("version")
    if meta_ver is not None and str(meta_ver).lstrip("vV") != expected_version:
        raise PrepareError(f"{meta_path}: unexpected version {meta_ver!r} != {expected_version!r}")

    actual_sha = file_sha256(raw_path)
    meta_sha = str(meta.get("sha256", "")).strip().lower()
    if meta_sha != actual_sha:
        raise PrepareError(f"{meta_path}: sha256 mismatch (meta={meta_sha!r}, file={actual_sha!r})")

    return {
        "raw_path": raw_path,
        "meta_path": meta_path,
        "sha256": actual_sha,
        "signature": sig.strip(),
        "size_bytes": raw_path.stat().st_size,
    }


def _run_git(args: list[str], cwd: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def generate_git_notes(cwd: Path) -> str:
    prev_tag = _run_git(["describe", "--tags", "--abbrev=0", "HEAD^"], cwd)
    log_range = [f"{prev_tag}..HEAD"] if prev_tag else []
    text = _run_git(
        ["log", "--no-merges", "--max-count=50", "--pretty=format:- %s (%h)", *log_range],
        cwd,
    )
    if not text:
        text = _run_git(
            ["log", "--max-count=20", "--pretty=format:- %s (%h)", *log_range],
            cwd,
        )
    return text.strip()


def _extract_primary_text_from_i18n(raw_json: str, label: str) -> str:
    try:
        parsed = json.loads(raw_json)
    except ValueError as exc:
        raise PrepareError(f"{label} contains invalid JSON: {exc}") from None
    if not isinstance(parsed, dict) or not parsed:
        raise PrepareError(f"{label} must be a non-empty JSON object")
    for key in ("en", "en-US", "zh-CN", "zh"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for val in parsed.values():
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def resolve_release_notes(
    *,
    cwd: Path,
    release_tag: str,
    version: str,
    changelog_inline: str,
    changelog_file: str,
    changelog_i18n_json: str,
    changelog_fallback: str,
) -> tuple[str, str]:
    """Return (resolved_changelog_file_for_developers, plain_markdown_notes)."""
    provided = [
        name
        for name, val in (
            ("changelog", changelog_inline),
            ("changelog-file", changelog_file),
            ("changelog-i18n-json", changelog_i18n_json),
        )
        if val
    ]
    if len(provided) > 1:
        raise PrepareError(
            f"Provide at most one of changelog, changelog-file, or changelog-i18n-json (got: {', '.join(provided)})"
        )

    if changelog_i18n_json:
        return "", _extract_primary_text_from_i18n(changelog_i18n_json, "changelog-i18n-json")

    if changelog_inline:
        return "", changelog_inline.strip()

    candidate_file: Path | None = None
    explicit = False
    if changelog_file:
        p = Path(changelog_file)
        candidate_file = p if p.is_absolute() else cwd / p
        explicit = True
    else:
        probe_names = [f"{release_tag}.md"]
        v_tag = f"v{version}.md"
        if v_tag not in probe_names:
            probe_names.append(v_tag)
        for fname in probe_names:
            probe = cwd / "docs" / "releases" / fname
            if probe.is_file():
                candidate_file = probe
                break

    if candidate_file is not None:
        if not candidate_file.is_file():
            if changelog_fallback == "git":
                print(
                    f"changelog-file not found ({candidate_file}); falling back to git commit log",
                    flush=True,
                )
                return "", generate_git_notes(cwd)
            raise PrepareError(f"changelog-file is not a regular file: {candidate_file}")
        raw_text = candidate_file.read_text(encoding="utf-8")
        if candidate_file.suffix.lower() == ".json":
            plain = _extract_primary_text_from_i18n(raw_text, str(candidate_file))
            return str(candidate_file), plain
        plain = raw_text.strip()
        if not plain and changelog_fallback == "git":
            return "", generate_git_notes(cwd)
        return str(candidate_file), plain

    if not explicit and changelog_fallback == "git":
        return "", generate_git_notes(cwd)

    return "", ""


def write_github_outputs(outputs: dict[str, str], github_output: str | None = None) -> None:
    out_path = github_output if github_output is not None else os.environ.get("GITHUB_OUTPUT", "")
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8") as stream:
        for key, val in outputs.items():
            text = str(val)
            if "\n" in text or "\r" in text:
                delim = f"__EOF_{secrets.token_hex(8)}__"
                while delim in text:
                    delim = f"__EOF_{secrets.token_hex(8)}__"
                stream.write(f"{key}<<{delim}\n{text}\n{delim}\n")
            else:
                stream.write(f"{key}={text}\n")


def prepare_release(env: dict[str, str] | None = None, cwd: Path | None = None) -> dict[str, str]:
    src = os.environ if env is None else env
    base_dir = (cwd if cwd is not None else Path.cwd()).resolve()

    app_id = _get(src, "app-id").lower()
    if not APP_ID_RE.fullmatch(app_id):
        raise PrepareError(f"Invalid app-id: {app_id!r}")

    raw_version = _get(src, "version")
    version = raw_version.lstrip("vV")
    if not version or not VERSION_RE.fullmatch(version):
        raise PrepareError(f"Invalid version: {raw_version!r} (expected SemVer X.Y.Z[-prerelease])")

    release_tag = _get(src, "release-tag")
    if not release_tag:
        gh_ref = src.get("GITHUB_REF", "").strip()
        gh_ref_name = src.get("GITHUB_REF_NAME", "").strip()
        if gh_ref.startswith("refs/tags/") and gh_ref_name:
            release_tag = gh_ref_name
        else:
            release_tag = raw_version if raw_version.startswith(("v", "V")) else f"v{version}"
    if any(ch.isspace() for ch in release_tag) or "/" in release_tag or ".." in release_tag:
        raise PrepareError(f"Invalid release-tag: {release_tag!r}")

    artifact_version = _get(src, "artifact-version") or release_tag
    if any(ch.isspace() for ch in artifact_version) or "/" in artifact_version or ".." in artifact_version:
        raise PrepareError(f"Invalid artifact-version: {artifact_version!r}")

    dist_in = _get(src, "dist-dir", "dist") or "dist"
    dist_dir = Path(dist_in)
    if not dist_dir.is_absolute():
        dist_dir = base_dir / dist_dir
    if not dist_dir.is_dir():
        raise PrepareError(f"dist-dir does not exist or is not a directory: {dist_dir}")

    arches = parse_arches(_get(src, "arches", "amd64,arm64"))
    changelog_fallback = _get(src, "changelog-fallback", "git").lower() or "git"
    if changelog_fallback not in VALID_CHANGELOG_FALLBACKS:
        raise PrepareError(f"Invalid changelog-fallback {changelog_fallback!r} (expected none or git)")

    oss_enabled = _parse_bool(_get(src, "oss-enabled", "false"), "oss-enabled", default=False)
    oss_region = _get(src, "oss-region", "oss-cn-shanghai") or "oss-cn-shanghai"
    oss_bucket = _get(src, "oss-bucket", "casaos") or "casaos"
    oss_project_path = (_get(src, "oss-project-path") or src.get("GITHUB_REPOSITORY", "").strip()).strip("/")
    oss_base_url_in = _get(src, "oss-base-url")

    oss_base_url = ""
    if oss_base_url_in:
        oss_base_url = _validate_base_url(oss_base_url_in, "oss-base-url")
    elif oss_enabled:
        if not oss_project_path or ".." in oss_project_path.split("/"):
            raise PrepareError(
                "oss-project-path (or GITHUB_REPOSITORY) is required when Aliyun OSS upload is enabled"
            )
        oss_base_url = _validate_base_url(
            f"https://{oss_bucket}.{oss_region}.aliyuncs.com/{oss_project_path}/releases/download/{release_tag}",
            "oss-base-url",
        )

    r2_primary = _validate_base_url(
        _get(src, "r2-primary-base", DEFAULT_R2_PRIMARY_BASE) or DEFAULT_R2_PRIMARY_BASE,
        "r2-primary-base",
    )
    r2_mirrors_raw = _get(src, "r2-mirror-bases", ",".join(DEFAULT_R2_MIRROR_BASES))
    r2_mirrors = [
        _validate_base_url(item, "r2-mirror-bases")
        for item in r2_mirrors_raw.split(",")
        if item.strip()
    ]

    # Verify all requested .raw + .raw.meta.json files
    artifacts: dict[str, dict[str, object]] = {}
    for arch in arches:
        override = _get(src, f"{arch}-raw")
        if override:
            p = Path(override)
            raw_path = p if p.is_absolute() else base_dir / p
        else:
            raw_path = dist_dir / f"linux-{arch}-{app_id}-{artifact_version}.raw"
        artifacts[arch] = verify_raw_artifact(raw_path, app_id, arch, version)
        print(
            f"Verified {raw_path.name} "
            f"({artifacts[arch]['size_bytes']} bytes, sha256={str(artifacts[arch]['sha256'])[:12]}..., signed=true)",
            flush=True,
        )

    # Extra files to include in checksums.txt and OSS upload
    extra_files: list[Path] = []
    for line in _get_raw(src, "oss-extra-files").splitlines():
        item = line.strip()
        if not item:
            continue
        p = Path(item)
        resolved = p if p.is_absolute() else base_dir / p
        if not resolved.is_file() or resolved.stat().st_size <= 0:
            raise PrepareError(f"oss-extra-files entry not found or empty: {item}")
        extra_files.append(resolved)

    # Collect deterministic file map for checksums.txt and OSS assets
    release_files_by_name: dict[str, Path] = {}
    for arch in arches:
        for key in ("raw_path", "meta_path"):
            fpath = artifacts[arch][key]
            assert isinstance(fpath, Path)
            if fpath.name in release_files_by_name and release_files_by_name[fpath.name].resolve() != fpath.resolve():
                raise PrepareError(f"Duplicate release filename: {fpath.name}")
            release_files_by_name[fpath.name] = fpath
    for fpath in extra_files:
        if fpath.name in release_files_by_name and release_files_by_name[fpath.name].resolve() != fpath.resolve():
            raise PrepareError(f"Duplicate release filename in oss-extra-files: {fpath.name}")
        release_files_by_name[fpath.name] = fpath

    # Generate checksums.txt
    checksums_in = _get(src, "checksums-file")
    checksums_path = (
        (Path(checksums_in) if Path(checksums_in).is_absolute() else base_dir / checksums_in)
        if checksums_in
        else dist_dir / "checksums.txt"
    )
    checksums_lines = []
    for fname in sorted(release_files_by_name.keys()):
        fpath = release_files_by_name[fname]
        digest = file_sha256(fpath)
        checksums_lines.append(f"{digest}  {fname}")
    checksums_text = "\n".join(checksums_lines) + "\n"
    checksums_path.parent.mkdir(parents=True, exist_ok=True)
    checksums_path.write_text(checksums_text, encoding="utf-8")

    # Generate builtin-downloads.json & external_mirrors_json
    downloads: dict[str, dict[str, object]] = {}
    external_mirrors: dict[str, list[str]] = {}
    for arch in arches:
        art = artifacts[arch]
        raw_path = art["raw_path"]
        assert isinstance(raw_path, Path)
        r2_rel = f"/modules/{app_id}/{version}/{app_id}-{version}-{arch}.raw"
        mirrors: list[str] = []
        if oss_base_url:
            oss_url = f"{oss_base_url}/{raw_path.name}"
            mirrors.append(oss_url)
            external_mirrors[arch] = [oss_url]
        mirrors.extend(base + r2_rel for base in r2_mirrors)
        downloads[arch] = {
            "url": r2_primary + r2_rel,
            "mirrors": mirrors,
            "sha256": art["sha256"],
            "signature": art["signature"],
        }

    downloads_in = _get(src, "downloads-file")
    downloads_path = (
        (Path(downloads_in) if Path(downloads_in).is_absolute() else base_dir / downloads_in)
        if downloads_in
        else dist_dir / "builtin-downloads.json"
    )
    downloads_path.parent.mkdir(parents=True, exist_ok=True)
    downloads_path.write_text(json.dumps(downloads, indent=2) + "\n", encoding="utf-8")

    external_mirrors_json = json.dumps(external_mirrors, separators=(",", ":")) if external_mirrors else ""

    # Build OSS assets mapping for IceWhaleTech/oss-action (relative POSIX paths for fast-glob compatibility)
    def _oss_local_path(p: Path) -> str:
        try:
            return p.resolve().relative_to(base_dir).as_posix()
        except ValueError:
            return str(p)

    oss_assets_lines: list[str] = []
    if oss_enabled:
        if not oss_project_path or ".." in oss_project_path.split("/"):
            raise PrepareError("oss-project-path (or GITHUB_REPOSITORY) is required when OSS upload is enabled")
        remote_prefix = f"/{oss_project_path}/releases/download/{release_tag}"
        oss_assets_lines.append(f"{_oss_local_path(checksums_path)}:{remote_prefix}/{checksums_path.name}")
        for fname in sorted(release_files_by_name.keys()):
            fpath = release_files_by_name[fname]
            oss_assets_lines.append(f"{_oss_local_path(fpath)}:{remote_prefix}/{fname}")

    # Resolve release notes for Developers, GitHub Release, and E2E
    resolved_changelog_file, plain_notes = resolve_release_notes(
        cwd=base_dir,
        release_tag=release_tag,
        version=version,
        changelog_inline=_get_raw(src, "changelog").strip(),
        changelog_file=_get(src, "changelog-file"),
        changelog_i18n_json=_get_raw(src, "changelog-i18n-json").strip(),
        changelog_fallback=changelog_fallback,
    )

    plain_notes_path = dist_dir / ".release-notes-plain.md"
    effective_plain = plain_notes or f"Release {release_tag}"
    plain_notes_path.write_text(effective_plain + "\n", encoding="utf-8")

    gh_notes_path = dist_dir / ".release-notes-github.md"
    gh_notes = (
        effective_plain
        + "\n\n## Checksums\n\n```text\n"
        + checksums_text.rstrip("\n")
        + "\n```\n"
    )
    gh_notes_path.write_text(gh_notes, encoding="utf-8")

    is_prerelease = "true" if "-" in version.split("+", 1)[0] else "false"
    e2e_package = _get(src, "e2e-package") or app_id.replace("_", "-")
    gh_title = _get(src, "github-release-title") or release_tag

    outputs = {
        "version": version,
        "release_tag": release_tag,
        "checksums_path": str(checksums_path),
        "downloads_path": str(downloads_path),
        "external_mirrors_json": external_mirrors_json,
        "oss_assets": "\n".join(oss_assets_lines),
        "amd64_raw": str(artifacts["amd64"]["raw_path"]) if "amd64" in artifacts else "",
        "amd64_meta": str(artifacts["amd64"]["meta_path"]) if "amd64" in artifacts else "",
        "arm64_raw": str(artifacts["arm64"]["raw_path"]) if "arm64" in artifacts else "",
        "arm64_meta": str(artifacts["arm64"]["meta_path"]) if "arm64" in artifacts else "",
        "resolved_changelog_file": resolved_changelog_file,
        "e2e_notes_file": str(plain_notes_path),
        "github_notes_path": str(gh_notes_path),
        "github_release_title": gh_title,
        "e2e_package": e2e_package,
        "is_prerelease": is_prerelease,
    }
    write_github_outputs(outputs, github_output=src.get("GITHUB_OUTPUT"))
    return outputs


def main() -> int:
    try:
        prepare_release()
        return 0
    except PrepareError as exc:
        print(f"::error::Native module release preparation failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
