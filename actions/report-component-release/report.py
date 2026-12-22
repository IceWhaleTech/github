#!/usr/bin/env python3
"""Report a component release to ZimaOS E2E (/api/os-builds/component-releases)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

PRERELEASE_RE = re.compile(r"-(alpha|beta|rc|dev|pre)\b|-(alpha|beta|rc)[0-9]", re.IGNORECASE)
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
VALID_DOWNLOAD_ARCHES = ("amd64", "arm64")
MAX_NOTES_BYTES = 128 * 1024


class ReportError(RuntimeError):
    """Raised when reporting fails due to invalid inputs or platform errors."""


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def parse_bool(value: str, name: str, *, allow_auto: bool = False, version: str = "") -> bool:
    norm = value.strip().lower()
    if norm in ("true", "1", "yes"):
        return True
    if norm in ("false", "0", "no", ""):
        return False
    if allow_auto and norm == "auto":
        return bool(PRERELEASE_RE.search(version))
    raise ReportError(f"invalid boolean for {name}: {value!r}")


def parse_positive_int(value: str, name: str, minimum: int = 1, maximum: int = 600) -> int:
    try:
        parsed = int(value.strip())
    except ValueError as exc:
        raise ReportError(f"invalid integer for {name}: {value!r}") from exc
    if parsed < minimum or parsed > maximum:
        raise ReportError(f"{name} must be between {minimum} and {maximum}, got {parsed}")
    return parsed


def validate_platform_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    if not url:
        raise ReportError("platform-url is required (e.g. vars.E2E_PLATFORM_URL)")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ReportError(f"platform-url must be a valid http(s) URL: {raw!r}")
    return url


def run_git(args: list[str], cwd: str | None = None) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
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


def _validate_http_url(raw: Any, label: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ReportError(f"{label} must be a non-empty http(s) URL string")
    candidate = raw.strip()
    if any(ch.isspace() for ch in candidate):
        raise ReportError(f"{label} must not contain whitespace: {candidate!r}")
    parsed = urllib.parse.urlsplit(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ReportError(f"{label} must be a valid http(s) URL: {candidate!r}")
    return candidate


def load_downloads_file(downloads_file: str, cwd: str | None = None) -> dict[str, dict[str, Any]]:
    base = Path(cwd) if cwd else Path.cwd()
    raw_path = Path(downloads_file)
    path = raw_path if raw_path.is_absolute() else base / raw_path
    if not path.is_file() or path.stat().st_size <= 0:
        raise ReportError(f"downloads-file not found or empty: {downloads_file}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ReportError(f"downloads-file contains invalid JSON ({downloads_file}): {exc}") from None
    if not isinstance(data, dict) or not data:
        raise ReportError(f"downloads-file must be a non-empty JSON object keyed by amd64/arm64: {downloads_file}")

    cleaned: dict[str, dict[str, Any]] = {}
    for arch, entry in data.items():
        if arch not in VALID_DOWNLOAD_ARCHES:
            raise ReportError(
                f"downloads-file contains unsupported architecture {arch!r} (expected amd64 or arm64)"
            )
        if not isinstance(entry, dict):
            raise ReportError(f"downloads-file[{arch!r}] must be a JSON object")
        url = _validate_http_url(entry.get("url"), f"downloads-file[{arch!r}].url")
        raw_sha = entry.get("sha256")
        if not isinstance(raw_sha, str) or not SHA256_RE.fullmatch(raw_sha.strip()):
            raise ReportError(f"downloads-file[{arch!r}].sha256 must be a 64-character hex string")
        raw_sig = entry.get("signature")
        if not isinstance(raw_sig, str) or not raw_sig.strip():
            raise ReportError(f"downloads-file[{arch!r}].signature must be a non-empty string")

        cleaned_entry: dict[str, Any] = {
            "url": url,
            "sha256": raw_sha.strip().lower(),
            "signature": raw_sig.strip(),
        }
        mirrors = entry.get("mirrors")
        if mirrors is not None:
            if not isinstance(mirrors, list):
                raise ReportError(f"downloads-file[{arch!r}].mirrors must be a list of http(s) URLs")
            cleaned_entry["mirrors"] = [
                _validate_http_url(item, f"downloads-file[{arch!r}].mirrors[{idx}]")
                for idx, item in enumerate(mirrors)
            ]
        cleaned[arch] = cleaned_entry
    return cleaned


def resolve_release_notes(notes_file: str, inline_notes: str, version: str, cwd: str | None = None) -> str:
    base = Path(cwd) if cwd else Path.cwd()
    candidates: list[Path] = []
    if notes_file:
        p = Path(notes_file)
        candidates.append(p if p.is_absolute() else base / p)
    elif version:
        candidates.append(base / "docs" / "releases" / f"{version}.md")

    for path in candidates:
        if path.is_file():
            content = path.read_text(encoding="utf-8", errors="replace").strip()
            if content:
                return _truncate_notes(content)
        elif notes_file:
            raise ReportError(f"release-notes-file not found: {notes_file}")

    if inline_notes:
        return _truncate_notes(inline_notes)

    commit_msg = run_git(["log", "-1", "--pretty=%B"], cwd=cwd)
    return _truncate_notes(commit_msg)


def _truncate_notes(text: str) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= MAX_NOTES_BYTES:
        return text
    return encoded[:MAX_NOTES_BYTES].decode("utf-8", errors="ignore").rstrip() + "\n...(truncated)"


def _parse_remote_branches(raw: str) -> list[str]:
    branches: list[str] = []
    for line in raw.splitlines():
        item = line.strip()
        if not item or "->" in item:
            continue
        if item.startswith("origin/"):
            item = item[len("origin/") :]
        if item and item not in branches:
            branches.append(item)
    return branches


def derive_source_branch(version: str, cwd: str | None = None) -> str:
    """Derive source branch for a tag commit without hardcoding in workflows.

    1. Prefer a unique remote branch whose tip points directly at HEAD.
    2. Otherwise, prefer a unique remote branch containing HEAD.
    3. If ambiguous or detached without remote refs, fall back to the tag/version.
    """
    for flag in ("--points-at", "--contains"):
        raw = run_git(["branch", "-r", flag, "HEAD"], cwd=cwd)
        matches = _parse_remote_branches(raw)
        if len(matches) == 1:
            return matches[0]
    return version


def derive_compare_url(server_url: str, repo: str, version: str, cwd: str | None = None) -> str:
    if not (server_url and repo and version):
        return ""
    prev = run_git(["describe", "--tags", "--abbrev=0", f"{version}^"], cwd=cwd)
    if not prev or prev == version:
        return ""
    return f"{server_url.rstrip('/')}/{repo}/compare/{prev}...{version}"


def build_payload(env: dict[str, str] | None = None, cwd: str | None = None) -> tuple[str, str, dict[str, Any]]:
    src = os.environ if env is None else env
    get = lambda k, d="": src.get(k, d).strip()

    platform_url = validate_platform_url(get("INPUT_PLATFORM_URL"))
    token = get("INPUT_PUBLISH_TOKEN")
    if not token:
        raise ReportError("publish-token is required (e.g. secrets.E2E_OS_COMPONENT_TOKEN)")

    repo = get("INPUT_REPO") or get("GITHUB_REPOSITORY")
    package = get("INPUT_PACKAGE")
    version = get("INPUT_VERSION") or get("GITHUB_REF_NAME")
    if not version:
        raise ReportError("version is required (or run on a git tag with GITHUB_REF_NAME)")
    if not repo and not package:
        raise ReportError("either repo (GITHUB_REPOSITORY) or package must be provided")

    server_url = get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    run_id = get("GITHUB_RUN_ID")

    title = get("INPUT_TITLE") or version
    notes = resolve_release_notes(
        get("INPUT_RELEASE_NOTES_FILE"),
        src.get("INPUT_RELEASE_NOTES", "").strip(),
        version,
        cwd=cwd,
    )
    release_url = get("INPUT_RELEASE_URL")
    if not release_url and repo:
        release_url = f"{server_url}/{repo}/releases/tag/{version}"

    compare_url = get("INPUT_COMPARE_URL")
    if not compare_url and repo:
        compare_url = derive_compare_url(server_url, repo, version, cwd=cwd)

    workflow_url = get("INPUT_WORKFLOW_URL")
    if not workflow_url and repo and run_id:
        workflow_url = f"{server_url}/{repo}/actions/runs/{run_id}"

    author = get("INPUT_AUTHOR") or get("GITHUB_ACTOR")
    source_branch = get("INPUT_SOURCE_BRANCH") or derive_source_branch(version, cwd=cwd)
    source_ref = get("INPUT_SOURCE_REF") or get("GITHUB_SHA")
    prerelease = parse_bool(get("INPUT_PRERELEASE", "auto"), "prerelease", allow_auto=True, version=version)
    immediate = parse_bool(get("INPUT_IMMEDIATE", "false"), "immediate")
    record_only = parse_bool(get("INPUT_RECORD_ONLY", "false"), "record-only")

    payload: dict[str, Any] = {
        "repo": repo,
        "version": version,
        "title": title,
        "release_notes": notes,
        "release_url": release_url,
        "compare_url": compare_url,
        "workflow_url": workflow_url,
        "author": author,
        "source_branch": source_branch,
        "source_ref": source_ref,
        "prerelease": prerelease,
        "immediate": immediate,
        "record_only": record_only,
    }
    if package:
        payload["package"] = package
    recipe_id = get("INPUT_RECIPE_ID")
    if recipe_id:
        payload["recipe_id"] = recipe_id
    downloads_file = get("INPUT_DOWNLOADS_FILE")
    if downloads_file:
        payload["downloads"] = load_downloads_file(downloads_file, cwd=cwd)

    return platform_url, token, payload


def post_component_release(
    platform_url: str,
    token: str,
    payload: dict[str, Any],
    *,
    retries: int = 3,
    retry_delay: int = 3,
    timeout: int = 30,
) -> dict[str, Any]:
    endpoint = f"{platform_url.rstrip('/')}/api/os-builds/component-releases"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "icewhale-report-component-release/1.0",
    }

    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace").strip()
            exc.close()
            if exc.code >= 500 and attempt < retries:
                last_err = ReportError(f"HTTP {exc.code}: {err_body}")
            else:
                raise ReportError(f"platform rejected component release (HTTP {exc.code}): {err_body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = ReportError(f"network error posting to {endpoint}: {exc}")
            if attempt >= retries:
                raise last_err from exc
        time.sleep(retry_delay * attempt)

    raise last_err or ReportError("failed to report component release")


def write_outputs(result: dict[str, Any], output_file: str | None = None) -> dict[str, str]:
    release = result.get("release") or {}
    bumps = result.get("bumps") or []
    jobs = result.get("jobs") or []
    job = result.get("job")
    job_ids = [str(j.get("id", "")) for j in jobs if isinstance(j, dict) and j.get("id")]
    if isinstance(job, dict) and job.get("id") and str(job["id"]) not in job_ids:
        job_ids.append(str(job["id"]))

    outputs = {
        "release-id": str(release.get("id", "")),
        "ignored": "true" if result.get("ignored") else "false",
        "ignore-reason": str(result.get("ignore_reason", "")),
        "deduplicated": "true" if result.get("deduplicated") else "false",
        "bump-count": str(len(bumps)),
        "job-ids": ",".join(job_ids),
    }

    target = output_file if output_file is not None else os.environ.get("GITHUB_OUTPUT", "")
    if target:
        with open(target, "a", encoding="utf-8") as fh:
            for key, value in outputs.items():
                clean = value.replace("\r", " ").replace("\n", " ")
                fh.write(f"{key}={clean}\n")
    return outputs


def main() -> int:
    try:
        platform_url, token, payload = build_payload()
        print(f"::add-mask::{token}", flush=True)
        retries = parse_positive_int(_env("INPUT_RETRIES", "3"), "retries", minimum=1, maximum=10)
        retry_delay = parse_positive_int(_env("INPUT_RETRY_DELAY", "3"), "retry-delay", minimum=1, maximum=60)
        timeout = parse_positive_int(_env("INPUT_TIMEOUT", "30"), "timeout", minimum=5, maximum=300)

        result = post_component_release(
            platform_url,
            token,
            payload,
            retries=retries,
            retry_delay=retry_delay,
            timeout=timeout,
        )
        outputs = write_outputs(result)
        print(
            "Reported component release to ZimaOS E2E: "
            f"repo={payload.get('repo')} version={payload.get('version')} "
            f"release_id={outputs['release-id']} bumps={outputs['bump-count']} "
            f"ignored={outputs['ignored']} deduplicated={outputs['deduplicated']}"
        )
        if outputs["ignore-reason"]:
            print(f"Note: {outputs['ignore-reason']}")
        return 0
    except ReportError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
