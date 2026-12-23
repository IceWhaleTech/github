#!/usr/bin/env python3
"""Validate and pack ZimaOS native .raw modules using zpkg pack."""
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request

NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}$")
ARCH_MAP = {
    "amd64": "amd64",
    "x86_64": "amd64",
    "x86-64": "amd64",
    "arm64": "arm64",
    "aarch64": "arm64",
}

DEFAULT_ZPKG_VERSION = "zpkg-v2.0.0-alpha1"
DEFAULT_RAW_PACK_VERSION = DEFAULT_ZPKG_VERSION
DEFAULT_PREBUILT_BASE_URL = (
    "https://casaos.oss-cn-shanghai.aliyuncs.com/IceWhaleTech/ZimaOS-AppManagement"
    f"/releases/download/{DEFAULT_ZPKG_VERSION}"
)
DEFAULT_PREBUILT_BINARIES = {
    ("linux", "amd64"): (
        f"{DEFAULT_PREBUILT_BASE_URL}/linux-amd64-zpkg-v2.0.0-alpha1",
        "fbd14dddc74bd65058ae8c47edc595f4ec2a2882e392a88ec9337a8d52b2dcf4",
    ),
    ("linux", "arm64"): (
        f"{DEFAULT_PREBUILT_BASE_URL}/linux-arm64-zpkg-v2.0.0-alpha1",
        "61683930d6ba49e6e9b5099318f5f5c5fceff5b6bf5e2545fca965c99b06e573",
    ),
    ("darwin", "arm64"): (
        f"{DEFAULT_PREBUILT_BASE_URL}/darwin-arm64-zpkg-v2.0.0-alpha1",
        "9ae23b1b9a399db5776814a2823a5ea883bff3f4acde029f65cec9cf81c8e29f",
    ),
}


def uses_pack_subcommand(binary_path):
    """Return True for unified zpkg binaries (`zpkg pack ...`), False for legacy `zimaos-raw-pack`."""
    return "zimaos-raw-pack" not in Path(binary_path).name.lower()


class PackError(Exception):
    pass


class SafeAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow HTTP(S) redirects while stripping Authorization on cross-host hops."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is None:
            return None
        old_host = urllib.parse.urlsplit(req.full_url).hostname
        new_parts = urllib.parse.urlsplit(next_req.full_url)
        if new_parts.scheme not in ("http", "https"):
            raise PackError("Refusing redirect to non-HTTP(S) URL")
        if new_parts.hostname != old_host:
            next_req.remove_header("Authorization")
            next_req.unredirected_hdrs.pop("Authorization", None)
        return next_req


def value(name, default=""):
    return os.environ.get("INPUT_" + name.upper().replace("-", "_"), default).strip()


def raw_value(name):
    return os.environ.get("INPUT_" + name.upper().replace("-", "_"), "")


def parse_bool(name, default=False):
    raw = value(name)
    if not raw:
        return default
    lowered = raw.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    raise PackError(f"{name} must be 'true' or 'false'")


def collect_secrets():
    secrets = []
    for key_name in ("signing-key", "github-token"):
        raw = raw_value(key_name)
        if not raw:
            continue
        stripped = raw.strip()
        if stripped:
            secrets.append(stripped)
        for line in stripped.splitlines():
            part = line.strip()
            if len(part) >= 8 and not part.startswith("-----"):
                secrets.append(part)
    return secrets


def redact(text, secrets=None):
    out = str(text)
    for secret in secrets if secrets is not None else collect_secrets():
        if secret:
            out = out.replace(secret, "[redacted]")
    return out


def sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def is_within(base_dir, target_path):
    base = os.path.realpath(base_dir)
    target = os.path.realpath(target_path)
    return target == base or target.startswith(base + os.sep)


def _validate_tar_member(member, dest_root):
    raw_name = member.name
    if not raw_name or "\x00" in raw_name:
        raise PackError("Archive contains empty or null path")
    if raw_name.startswith("/") or raw_name.startswith("\\"):
        raise PackError(f"Archive member has absolute path: {raw_name}")
    posix_parts = PurePosixPath(raw_name.replace("\\", "/")).parts
    if any(part == ".." for part in posix_parts):
        raise PackError(f"Archive member attempts path traversal: {raw_name}")
    if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
        raise PackError(f"Archive contains unsupported special file: {raw_name}")

    target_abs = os.path.normpath(os.path.join(dest_root, *posix_parts))
    if not (target_abs == dest_root or target_abs.startswith(dest_root + os.sep)):
        raise PackError(f"Archive member escapes extraction directory: {raw_name}")

    if member.issym() or member.islnk():
        link = member.linkname
        if not link or "\x00" in link:
            raise PackError(f"Archive link has empty target: {raw_name}")
        if os.path.isabs(link) or link.startswith("\\"):
            raise PackError(f"Archive link has absolute target: {raw_name} -> {link}")
        base_for_link = dest_root if member.islnk() else os.path.dirname(target_abs)
        resolved_link = os.path.normpath(os.path.join(base_for_link, link))
        if not (resolved_link == dest_root or resolved_link.startswith(dest_root + os.sep)):
            raise PackError(f"Archive link escapes extraction directory: {raw_name} -> {link}")


def extract_archive_sysroot(archive_path, extract_dir):
    archive = Path(archive_path)
    if not archive.is_file():
        raise PackError(f"archive does not exist or is not a regular file: {archive}")
    dest_root = os.path.realpath(extract_dir)
    try:
        with tarfile.open(archive, "r:*") as tf:
            members = tf.getmembers()
            for member in members:
                _validate_tar_member(member, dest_root)
            for member in members:
                if member.isdir():
                    target = os.path.normpath(os.path.join(dest_root, member.name))
                    os.makedirs(target, exist_ok=True)
                elif member.isfile():
                    target = os.path.normpath(os.path.join(dest_root, member.name))
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    src = tf.extractfile(member)
                    if src is None:
                        continue
                    with src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    mode = member.mode & 0o777
                    if mode:
                        os.chmod(target, mode)
                elif member.issym():
                    target = os.path.normpath(os.path.join(dest_root, member.name))
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    if os.path.lexists(target):
                        os.unlink(target)
                    os.symlink(member.linkname, target)
                elif member.islnk():
                    target = os.path.normpath(os.path.join(dest_root, member.name))
                    link_target = os.path.normpath(os.path.join(dest_root, member.linkname))
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    if os.path.lexists(target):
                        os.unlink(target)
                    os.link(link_target, target)
    except tarfile.TarError as err:
        raise PackError(f"Failed to read archive {archive}: {err}") from None

    return locate_sysroot(Path(dest_root))


def locate_sysroot(root):
    candidates = [root / "build" / "sysroot"]
    top_entries = [p for p in root.iterdir() if p.name not in (".", "..")]
    top_dirs = [p for p in top_entries if p.is_dir()]
    if len(top_dirs) == 1:
        candidates.append(top_dirs[0] / "build" / "sysroot")
    candidates.append(root)
    if len(top_dirs) == 1:
        candidates.append(top_dirs[0])

    for cand in candidates:
        if cand.is_dir() and ((cand / "usr").is_dir() or (cand / "opt").is_dir()):
            return cand
    raise PackError("Archive does not contain a valid sysroot (expected build/sysroot, usr/, or opt/)")


def download_binary(binary_url, expected_sha256, dest_path, github_token="", secrets=None):
    parsed = urllib.parse.urlsplit(binary_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise PackError("binary-url must be an HTTP(S) URL without embedded credentials")
    if not SHA256_RE.fullmatch(expected_sha256):
        raise PackError("binary-sha256 must be a 64-character lowercase hex digest when binary-url is set")

    headers = {"User-Agent": "IceWhaleTech-pack-raw/1.0"}
    if github_token:
        headers["Authorization"] = "Bearer " + github_token
        if parsed.hostname == "api.github.com":
            headers["Accept"] = "application/octet-stream"

    req = urllib.request.Request(binary_url, headers=headers, method="GET")
    opener = urllib.request.build_opener(SafeAuthRedirectHandler)
    h = hashlib.sha256()
    try:
        with opener.open(req, timeout=120) as resp, open(dest_path, "wb") as out:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
                out.write(chunk)
    except urllib.error.HTTPError as err:
        err.close()
        if dest_path.exists():
            dest_path.unlink()
        raise PackError(f"Failed to download zpkg binary: HTTP {err.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        if dest_path.exists():
            dest_path.unlink()
        raise PackError("Failed to download zpkg binary: " + redact(err, secrets)) from None

    actual = h.hexdigest()
    if actual != expected_sha256:
        dest_path.unlink(missing_ok=True)
        raise PackError(
            f"Downloaded zpkg SHA-256 mismatch: expected {expected_sha256}, got {actual}"
        )

    os.chmod(dest_path, 0o755)
    return dest_path


def build_binary_from_source(source_repo, source_ref, tmp_root, github_token="", secrets=None):
    if not REPO_RE.fullmatch(source_repo) or source_repo.endswith(("/.", "/..")):
        raise PackError("source-repo must be a valid GitHub owner/repo")
    clone_dir = tmp_root / "src-zpkg"
    bin_path = tmp_root / "zpkg"

    repo_url = f"https://github.com/{source_repo}.git"
    env = dict(os.environ)
    if github_token:
        basic = base64.b64encode(f"x-access-token:{github_token}".encode()).decode()
        count = int(env.get("GIT_CONFIG_COUNT", "0") or "0")
        env["GIT_CONFIG_COUNT"] = str(count + 1)
        env[f"GIT_CONFIG_KEY_{count}"] = "http.https://github.com/.extraheader"
        env[f"GIT_CONFIG_VALUE_{count}"] = f"AUTHORIZATION: basic {basic}"

    clone_cmd = ["git", "clone", "--depth", "1"]
    if source_ref:
        clone_cmd.extend(["--branch", source_ref])
    clone_cmd.extend([repo_url, str(clone_dir)])

    res = subprocess.run(clone_cmd, capture_output=True, text=True, env=env)
    if res.returncode != 0 and source_ref:
        # Support full commit SHA refs that cannot be passed to `git clone --branch`.
        shutil.rmtree(clone_dir, ignore_errors=True)
        os.makedirs(clone_dir, exist_ok=True)
        steps = [
            ["git", "init", "-q"],
            ["git", "remote", "add", "origin", repo_url],
            ["git", "fetch", "--depth", "1", "origin", source_ref],
            ["git", "checkout", "-q", "FETCH_HEAD"],
        ]
        for step in steps:
            res = subprocess.run(step, cwd=clone_dir, capture_output=True, text=True, env=env)
            if res.returncode != 0:
                raise PackError("Failed to fetch source-repo: " + redact(res.stderr or res.stdout, secrets))
    elif res.returncode != 0:
        raise PackError("Failed to clone source-repo: " + redact(res.stderr or res.stdout, secrets))

    build_env = dict(os.environ)
    build_env["CGO_ENABLED"] = "0"
    if (clone_dir / "cmd" / "zpkg").is_dir():
        gen = subprocess.run(
            ["go", "generate", "./..."],
            cwd=clone_dir,
            capture_output=True,
            text=True,
            env=build_env,
        )
        if gen.returncode != 0:
            raise PackError("Failed to run go generate before building zpkg: " + redact(gen.stderr or gen.stdout, secrets))
        target_pkg = "./cmd/zpkg"
    else:
        bin_path = tmp_root / "zimaos-raw-pack"
        target_pkg = "./cmd/zimaos-raw-pack"

    build = subprocess.run(
        ["go", "build", "-trimpath", "-o", str(bin_path), target_pkg],
        cwd=clone_dir,
        capture_output=True,
        text=True,
        env=build_env,
    )
    if build.returncode != 0 or not bin_path.is_file():
        raise PackError(f"Failed to build {bin_path.name} from source: " + redact(build.stderr or build.stdout, secrets))
    os.chmod(bin_path, 0o755)
    return bin_path


def detect_host_platform():
    host_os = platform.system().lower()
    machine = platform.machine().lower()
    host_arch = ARCH_MAP.get(machine, machine)
    return host_os, host_arch


def resolve_default_prebuilt(tmp_root, secrets):
    host_os, host_arch = detect_host_platform()
    entry = DEFAULT_PREBUILT_BINARIES.get((host_os, host_arch))
    if not entry:
        return None
    url, expected_sha = entry

    tool_cache = os.environ.get("RUNNER_TOOL_CACHE", "").strip()
    cache_bin = None
    if tool_cache:
        cache_dir = Path(tool_cache) / "zpkg" / DEFAULT_ZPKG_VERSION / f"{host_os}-{host_arch}"
        cache_bin = cache_dir / "zpkg"
        if cache_bin.is_file():
            try:
                if sha256_file(cache_bin) == expected_sha:
                    if not os.access(cache_bin, os.X_OK):
                        os.chmod(cache_bin, 0o755)
                    return cache_bin
            except OSError:
                pass

    downloaded = download_binary(url, expected_sha, tmp_root / "zpkg", "", secrets)
    if cache_bin is not None:
        try:
            cache_bin.parent.mkdir(parents=True, exist_ok=True)
            tmp_cache = cache_bin.with_name(f".zpkg.tmp-{os.getpid()}")
            shutil.copy2(downloaded, tmp_cache)
            os.chmod(tmp_cache, 0o755)
            os.replace(tmp_cache, cache_bin)
            if sha256_file(cache_bin) == expected_sha:
                return cache_bin
        except OSError:
            pass
    return downloaded


def resolve_binary(tmp_root, secrets):
    binary_path = value("binary-path")
    binary_url = value("binary-url")
    binary_sha256 = value("binary-sha256").lower()
    github_token = raw_value("github-token").strip()
    source_repo = value("source-repo", "IceWhaleTech/ZimaOS-AppManagement")
    source_ref = value("source-ref")

    explicit_modes = sum(bool(x) for x in (binary_path, binary_url, source_ref))
    if explicit_modes > 1:
        raise PackError("Provide at most one of binary-path, binary-url, or source-ref")

    if binary_path:
        path = Path(binary_path)
        if not path.is_file():
            raise PackError(f"binary-path is not a regular file: {path}")
        if not os.access(path, os.X_OK):
            raise PackError(f"binary-path is not executable: {path}")
        return path

    if binary_url:
        if not binary_sha256:
            raise PackError("binary-sha256 is required when binary-url is provided")
        dest_name = "zimaos-raw-pack" if "zimaos-raw-pack" in urllib.parse.urlsplit(binary_url).path.lower() else "zpkg"
        return download_binary(binary_url, binary_sha256, tmp_root / dest_name, github_token, secrets)

    if source_ref:
        return build_binary_from_source(source_repo, source_ref, tmp_root, github_token, secrets)

    prebuilt = resolve_default_prebuilt(tmp_root, secrets)
    if prebuilt is not None:
        return prebuilt

    return build_binary_from_source(source_repo, "", tmp_root, github_token, secrets)


def write_secret_temp_file(directory, secret_text):
    key_path = Path(directory) / "signing.key"
    fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(secret_text)
    except Exception:
        secure_remove(key_path)
        raise
    mode = stat.S_IMODE(os.stat(key_path).st_mode)
    if mode != 0o600:
        os.chmod(key_path, 0o600)
    return key_path


def secure_remove(path):
    if not path:
        return
    p = Path(path)
    if not p.exists():
        return
    try:
        size = p.stat().st_size
        with p.open("r+b") as handle:
            handle.write(b"\x00" * size)
            handle.flush()
    except OSError:
        pass
    try:
        p.unlink()
    except OSError:
        pass


def emit(outputs):
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8") as stream:
        for k, v in outputs.items():
            text = str(v)
            if "\n" in text or "\r" in text:
                raise PackError(f"Invalid multiline output for {k}")
            stream.write(f"{k}={text}\n")


def main():
    secrets = collect_secrets()

    sysroot_in = value("sysroot")
    archive_in = value("archive")
    if bool(sysroot_in) == bool(archive_in):
        raise PackError("Provide exactly one of sysroot or archive")

    name = value("name")
    if not NAME_RE.fullmatch(name) or name in (".", ".."):
        raise PackError(f"Invalid module name: {name!r}")

    version = value("version").lstrip("vV")
    if not version or any(ch.isspace() for ch in version):
        raise PackError("version is required and must not contain whitespace")

    arch_raw = value("arch", "amd64").lower()
    if arch_raw not in ARCH_MAP:
        raise PackError(f"Invalid arch {arch_raw!r} (expected amd64 or arm64)")
    arch = ARCH_MAP[arch_raw]

    sysext_raw = value("sysext-level", "2")
    try:
        sysext_level = int(sysext_raw)
    except ValueError:
        raise PackError(f"Invalid sysext-level {sysext_raw!r}") from None
    if sysext_level <= 0:
        raise PackError("sysext-level must be a positive integer")

    verify_only = parse_bool("verify-only", False)
    unsigned = parse_bool("unsigned", False)
    set_version = parse_bool("set-version", False)
    signing_key = raw_value("signing-key").strip()

    if not verify_only and not unsigned and not signing_key:
        raise PackError("signing-key is required unless verify-only=true or unsigned=true")

    output_in = value("output")
    meta_out_in = value("meta-output")

    raw_out = Path(output_in) if output_in else Path("dist") / f"{name}-{version}-{arch}.raw"
    meta_out = Path(meta_out_in) if meta_out_in else Path(f"{raw_out}.meta.json")

    key_file = None
    with tempfile.TemporaryDirectory(prefix="zimaos-pack-raw-") as tmp:
        tmp_root = Path(tmp)
        try:
            if sysroot_in:
                sysroot_dir = Path(sysroot_in)
                if not sysroot_dir.is_dir():
                    raise PackError(f"sysroot is not a directory: {sysroot_dir}")
            else:
                extract_dir = tmp_root / "extracted"
                extract_dir.mkdir(mode=0o700)
                sysroot_dir = extract_archive_sysroot(archive_in, extract_dir)

            binary = resolve_binary(tmp_root, secrets)

            effective_meta_out = meta_out if (not verify_only or meta_out_in) else (tmp_root / "verify.meta.json")
            effective_meta_out.parent.mkdir(parents=True, exist_ok=True)

            cmd = [str(binary)]
            if uses_pack_subcommand(binary):
                cmd.append("pack")
            cmd.extend([
                "--sysroot",
                str(sysroot_dir),
                "--name",
                name,
                "--version",
                version,
                "--arch",
                arch,
                "--sysext-level",
                str(sysext_level),
                "--meta-out",
                str(effective_meta_out),
            ])
            if set_version:
                cmd.append("--set-version")

            if verify_only:
                cmd.append("--verify-only")
            else:
                raw_out.parent.mkdir(parents=True, exist_ok=True)
                cmd.extend(["--out", str(raw_out)])
                if signing_key:
                    key_file = write_secret_temp_file(tmp_root, signing_key)
                    cmd.extend(["--signing-key", str(key_file)])
                elif unsigned:
                    cmd.append("--unsigned")

            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.stdout:
                print(redact(proc.stdout.rstrip(), secrets))
            if proc.returncode != 0:
                detail = redact((proc.stderr or proc.stdout or "").strip(), secrets)
                raise PackError(f"zpkg pack exited with code {proc.returncode}: {detail}")

            meta = {}
            if effective_meta_out.is_file():
                try:
                    meta = json.loads(effective_meta_out.read_text(encoding="utf-8"))
                except ValueError as err:
                    raise PackError(f"zpkg pack wrote invalid metadata JSON: {err}") from None

            manifest_format = str(meta.get("manifest_format", ""))
            if verify_only:
                outputs = {
                    "raw-path": "",
                    "sha256": "",
                    "signature": "",
                    "meta-path": str(meta_out) if meta_out_in else "",
                    "size-bytes": "0",
                    "manifest-format": manifest_format,
                }
            else:
                if not raw_out.is_file():
                    raise PackError(f"Expected packed output file missing: {raw_out}")
                digest = str(meta.get("sha256") or sha256_file(raw_out)).lower()
                size_bytes = str(meta.get("size_bytes") or raw_out.stat().st_size)
                signature = str(meta.get("signature") or "")
                outputs = {
                    "raw-path": str(raw_out),
                    "sha256": digest,
                    "signature": signature,
                    "meta-path": str(meta_out),
                    "size-bytes": size_bytes,
                    "manifest-format": manifest_format,
                }

            emit(outputs)

            summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary_path:
                mode_label = "verify-only" if verify_only else ("signed" if outputs["signature"] else "unsigned")
                with open(summary_path, "a", encoding="utf-8") as stream:
                    stream.write(
                        f"### ZimaOS RAW Pack ({mode_label})\n\n"
                        f"- Module: `{name}` `v{version}` (`{arch}`, `SYSEXT_LEVEL={sysext_level}`)\n"
                        f"- Manifest format: `{manifest_format or 'unknown'}`\n"
                    )
                    if not verify_only:
                        stream.write(
                            f"- Artifact: `{outputs['raw-path']}` ({outputs['size-bytes']} bytes)\n"
                            f"- SHA-256: `{outputs['sha256']}`\n"
                        )
        finally:
            secure_remove(key_file)


if __name__ == "__main__":
    try:
        main()
    except PackError as error:
        print("RAW pack failed: " + redact(error), file=sys.stderr)
        sys.exit(1)
