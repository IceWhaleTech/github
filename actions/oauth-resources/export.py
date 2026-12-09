#!/usr/bin/env python3
"""Validate and export ZimaOS OAuth drop-in resource definitions from OpenAPI.

Supports both single-resource (`x-zima-resource`) and multi-resource
(`x-zima-resources`) top-level OpenAPI declarations. Validation mirrors
ZimaOS-UserService's drop-in loader (`service/oidc/resources.go`) so invalid
declarations fail in CI instead of being rejected on a device.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

RESERVED_OIDC_SCOPES = frozenset({"openid", "profile", "email", "offline_access"})
HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})
VALID_EFFECTS = frozenset({"read", "write"})
VALID_PATH_RELATIONS = frozenset({"read", "write", "delete"})
VALID_PATH_ACCESS = frozenset({"", "read", "none", "delete", "source"})
VALID_LEGACY_MODES = frozenset({"user", "application"})
MAX_DROPIN_BYTES = 262_144
FILENAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


class OAuthResourceError(ValueError):
    """Raised when an OpenAPI OAuth resource declaration is invalid."""


def valid_scope_name(scope: Any) -> bool:
    if not isinstance(scope, str) or not scope or len(scope) > 128:
        return False
    if scope in RESERVED_OIDC_SCOPES:
        return False
    for ch in scope:
        code = ord(ch)
        if code < 0x21 or code > 0x7E or ch in {'"', "\\"}:
            return False
    return True


def validate_localized_text(value: Any, field: str, max_len: int, required: bool = False) -> None:
    if value is None:
        if required:
            raise OAuthResourceError(f"{field} is required")
        return
    if not isinstance(value, dict):
        raise OAuthResourceError(f"{field} must be a localized string map")
    if required and not value:
        raise OAuthResourceError(f"{field} must not be empty")
    if len(value) > 32:
        raise OAuthResourceError(f"{field} exceeds 32 locales")
    for locale, text in value.items():
        if not isinstance(locale, str) or not locale or len(locale) > 32:
            raise OAuthResourceError(f"{field} has invalid locale key {locale!r}")
        if not isinstance(text, str) or len(text) > max_len or "\x00" in text or "\r" in text:
            raise OAuthResourceError(f"{field}[{locale!r}] has invalid text")


def audience_to_filename(audience: str) -> str:
    slug = audience.strip()
    if slug.lower().startswith("urn:"):
        slug = slug[4:]
    slug = slug.replace(":", "-").lower()
    if not FILENAME_RE.match(slug) or ".." in slug:
        raise OAuthResourceError(f"cannot derive safe drop-in filename from audience {audience!r}")
    return f"{slug}.json"


def extract_known_operations(source: dict[str, Any]) -> set[str]:
    known: set[str] = set()
    paths = source.get("paths")
    if not isinstance(paths, dict):
        return known
    for path_item in paths.values():
        if not isinstance(path_item, dict):
            continue
        for method, operation in path_item.items():
            if method in HTTP_METHODS and isinstance(operation, dict):
                op_id = operation.get("operationId")
                if isinstance(op_id, str) and op_id:
                    known.add(op_id)
    return known


def validate_resource(resource: Any, known_ops: set[str], source_label: str) -> tuple[str, dict[str, Any], set[str]]:
    if not isinstance(resource, dict):
        raise OAuthResourceError(f"{source_label}: resource declaration must be a mapping")

    schema_version = resource.get("schema_version", 1)
    if schema_version not in (0, 1):
        raise OAuthResourceError(f"{source_label}: unsupported schema_version {schema_version!r}")

    audience = resource.get("audience")
    if not isinstance(audience, str) or not audience.strip():
        raise OAuthResourceError(f"{source_label}: audience is required")
    parsed = urlsplit(audience)
    if not parsed.scheme or parsed.fragment or "@" in parsed.netloc:
        raise OAuthResourceError(f"{source_label}: audience {audience!r} must be an absolute URI without fragment or userinfo")

    namespace = resource.get("namespace")
    if not isinstance(namespace, str) or not namespace.strip():
        raise OAuthResourceError(f"{source_label} ({audience}): namespace is required")

    validate_localized_text(resource.get("title"), f"{source_label} ({audience}).title", 512, required=True)

    definitions = resource.get("definitions")
    if not isinstance(definitions, list) or not definitions:
        raise OAuthResourceError(f"{source_label} ({audience}): definitions must be a non-empty list")

    declared_scopes: set[str] = set()
    for idx, definition in enumerate(definitions):
        ctx = f"{source_label} ({audience}).definitions[{idx}]"
        if not isinstance(definition, dict):
            raise OAuthResourceError(f"{ctx} must be a mapping")
        name = definition.get("name")
        if not valid_scope_name(name):
            raise OAuthResourceError(f"{ctx}: invalid scope name {name!r}")
        if not name.startswith(namespace + ":"):
            raise OAuthResourceError(f"{ctx}: scope {name!r} is outside namespace {namespace!r}")
        if name in declared_scopes:
            raise OAuthResourceError(f"{ctx}: duplicate scope {name!r}")
        declared_scopes.add(name)

        effect = definition.get("effect", "")
        if effect and effect not in VALID_EFFECTS:
            raise OAuthResourceError(f"{ctx} ({name}): invalid effect {effect!r}")

        validate_localized_text(definition.get("title"), f"{ctx}.title", 512)
        validate_localized_text(definition.get("description"), f"{ctx}.description", 2048)
        validate_localized_text(definition.get("user_title"), f"{ctx}.user_title", 512)
        validate_localized_text(definition.get("user_description"), f"{ctx}.user_description", 2048)
        validate_localized_text(definition.get("affects"), f"{ctx}.affects", 512)

        requires_consent = bool(definition.get("requires_consent", False))
        application_default = bool(definition.get("application_default", False))
        if requires_consent and application_default:
            raise OAuthResourceError(f"{ctx} ({name}): requires_consent and application_default cannot both be true")
        if application_default:
            raise OAuthResourceError(f"{ctx} ({name}): drop-in resource scope cannot enable application_default")

        path_relations = definition.get("path_relations")
        if path_relations is not None:
            if not isinstance(path_relations, list) or len(path_relations) > 3:
                raise OAuthResourceError(f"{ctx} ({name}): invalid path_relations")
            seen_rel: set[str] = set()
            for rel in path_relations:
                if rel not in VALID_PATH_RELATIONS or rel in seen_rel:
                    raise OAuthResourceError(f"{ctx} ({name}): invalid or duplicate path_relation {rel!r}")
                seen_rel.add(rel)

        legacy_grants = definition.get("legacy_grants")
        if legacy_grants is not None:
            if not isinstance(legacy_grants, list):
                raise OAuthResourceError(f"{ctx} ({name}): legacy_grants must be a list")
            for legacy in legacy_grants:
                if not isinstance(legacy, dict):
                    raise OAuthResourceError(f"{ctx} ({name}): invalid legacy_grants item")
                l_scope = legacy.get("scope")
                l_mode = legacy.get("permission_mode")
                if not valid_scope_name(l_scope) or l_scope == name or l_mode not in VALID_LEGACY_MODES:
                    raise OAuthResourceError(f"{ctx} ({name}): invalid legacy grant {legacy!r}")

    # Second pass: validate requires_scopes now that declared_scopes is complete.
    for idx, definition in enumerate(definitions):
        name = definition["name"]
        ctx = f"{source_label} ({audience}).definitions[{idx}] ({name})"
        requires_scopes = definition.get("requires_scopes")
        if requires_scopes is not None:
            if not isinstance(requires_scopes, list) or len(requires_scopes) > 32:
                raise OAuthResourceError(f"{ctx}: invalid requires_scopes")
            seen_req: set[str] = set()
            for req in requires_scopes:
                if not valid_scope_name(req) or req == name or req in seen_req:
                    raise OAuthResourceError(f"{ctx}: invalid requires_scopes entry {req!r}")
                if req.startswith(namespace + ":") and req not in declared_scopes:
                    raise OAuthResourceError(f"{ctx}: requires_scopes entry {req!r} is not declared in {audience}")
                seen_req.add(req)

    # Validate explicit scopes list if present.
    extra_scopes = resource.get("scopes")
    if extra_scopes is not None:
        if not isinstance(extra_scopes, list):
            raise OAuthResourceError(f"{source_label} ({audience}): scopes must be a list")
        for scope in extra_scopes:
            if not valid_scope_name(scope) or not scope.startswith(namespace + ":"):
                raise OAuthResourceError(f"{source_label} ({audience}): invalid scope {scope!r}")
            declared_scopes.add(scope)

    operations = resource.get("operations")
    if operations is not None:
        if not isinstance(operations, dict):
            raise OAuthResourceError(f"{source_label} ({audience}): operations must be a mapping")
        missing_ops = sorted(set(operations.keys()) - known_ops)
        if missing_ops:
            raise OAuthResourceError(
                f"{source_label} ({audience}): unknown operationIds in operations: {missing_ops}"
            )
        for op_id, op in operations.items():
            op_ctx = f"{source_label} ({audience}).operations[{op_id!r}]"
            if not isinstance(op_id, str) or not op_id or len(op_id) > 128 or len(op_id.split()) != 1:
                raise OAuthResourceError(f"{op_ctx}: invalid operationId")
            if not isinstance(op, dict):
                raise OAuthResourceError(f"{op_ctx}: operation entry must be a mapping")
            req_scopes = op.get("required_scopes")
            if not isinstance(req_scopes, list) or not req_scopes:
                raise OAuthResourceError(f"{op_ctx}: required_scopes must be a non-empty list")
            for rs in req_scopes:
                if not valid_scope_name(rs):
                    raise OAuthResourceError(f"{op_ctx}: invalid required_scope {rs!r}")
                if rs.startswith(namespace + ":") and rs not in declared_scopes:
                    raise OAuthResourceError(f"{op_ctx}: required_scope {rs!r} is not declared in {audience}")
            if op.get("effect") not in VALID_EFFECTS:
                raise OAuthResourceError(f"{op_ctx}: effect must be 'read' or 'write'")
            path_access = op.get("path_access", "")
            if path_access not in VALID_PATH_ACCESS:
                raise OAuthResourceError(f"{op_ctx}: invalid path_access {path_access!r}")

    exported: dict[str, Any] = {"schema_version": 1}
    for key, value in resource.items():
        if key != "schema_version":
            exported[key] = value

    rendered = json.dumps(exported, ensure_ascii=False, indent=2) + "\n"
    if len(rendered.encode("utf-8")) > MAX_DROPIN_BYTES:
        raise OAuthResourceError(
            f"{source_label} ({audience}): exported JSON exceeds {MAX_DROPIN_BYTES} bytes"
        )

    filename = audience_to_filename(audience)
    return filename, exported, declared_scopes


def load_resources_from_openapi(openapi_path: Path) -> list[tuple[str, dict[str, Any], set[str]]]:
    try:
        raw_text = openapi_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise OAuthResourceError(f"failed to read {openapi_path}: {exc}") from exc

    source = yaml.safe_load(raw_text)
    if not isinstance(source, dict):
        raise OAuthResourceError(f"{openapi_path}: OpenAPI document must be a YAML mapping")

    has_single = "x-zima-resource" in source
    has_multi = "x-zima-resources" in source
    if has_single and has_multi:
        raise OAuthResourceError(f"{openapi_path}: declare either x-zima-resource or x-zima-resources, not both")
    if not has_single and not has_multi:
        raise OAuthResourceError(f"{openapi_path}: missing x-zima-resource or x-zima-resources declaration")

    raw_list: list[Any]
    if has_single:
        raw_list = [source["x-zima-resource"]]
    else:
        multi = source["x-zima-resources"]
        if not isinstance(multi, list) or not multi:
            raise OAuthResourceError(f"{openapi_path}: x-zima-resources must be a non-empty list")
        raw_list = multi

    known_ops = extract_known_operations(source)
    return [validate_resource(item, known_ops, str(openapi_path)) for item in raw_list]


def resolve_openapi_paths(raw_spec: str) -> list[Path]:
    tokens = [item.strip() for part in raw_spec.replace(",", "\n").splitlines() for item in [part] if item.strip()]
    if not tokens:
        tokens = ["api/**/openapi.yaml"]
    paths: list[Path] = []
    seen: set[Path] = set()
    for token in tokens:
        if any(ch in token for ch in "*?["):
            matched = sorted(Path(p) for p in glob.glob(token, recursive=True) if Path(p).is_file())
            if not matched:
                raise OAuthResourceError(f"no OpenAPI files matched pattern {token!r}")
            for path in matched:
                resolved = path.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    paths.append(path)
        else:
            path = Path(token)
            if not path.is_file():
                raise OAuthResourceError(f"OpenAPI file not found: {token}")
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                paths.append(path)
    return paths


def run(openapi_spec: str, mode: str, output_dir: Path, verify_files: bool = False) -> list[Path]:
    if mode not in ("check", "export"):
        raise OAuthResourceError(f"invalid mode {mode!r}; expected 'check' or 'export'")

    openapi_paths = resolve_openapi_paths(openapi_spec)

    all_resources: list[tuple[str, dict[str, Any]]] = []
    seen_audiences: dict[str, str] = {}
    seen_filenames: dict[str, str] = {}
    seen_scopes: dict[str, str] = {}

    for openapi_path in openapi_paths:
        for filename, exported, scopes in load_resources_from_openapi(openapi_path):
            audience = exported["audience"]
            if audience in seen_audiences:
                raise OAuthResourceError(
                    f"duplicate audience {audience!r} in {openapi_path} and {seen_audiences[audience]}"
                )
            seen_audiences[audience] = str(openapi_path)

            if filename in seen_filenames:
                raise OAuthResourceError(
                    f"conflicting output filename {filename!r} for {audience} and {seen_filenames[filename]}"
                )
            seen_filenames[filename] = audience

            for scope in scopes:
                if scope in seen_scopes:
                    raise OAuthResourceError(
                        f"duplicate scope {scope!r} claimed by {audience} and {seen_scopes[scope]}"
                    )
                seen_scopes[scope] = audience

            all_resources.append((filename, exported))

    written: list[Path] = []
    if mode == "export":
        output_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(output_dir, 0o755)
        for filename, exported in all_resources:
            target = output_dir / filename
            rendered = json.dumps(exported, ensure_ascii=False, indent=2) + "\n"
            target.write_text(rendered, encoding="utf-8")
            os.chmod(target, 0o644)
            written.append(target)
    elif verify_files:
        for filename, exported in all_resources:
            target = output_dir / filename
            rendered = json.dumps(exported, ensure_ascii=False, indent=2) + "\n"
            if not target.is_file():
                raise OAuthResourceError(f"missing committed drop-in file: {target}")
            if target.stat().st_mode & 0o022:
                raise OAuthResourceError(f"drop-in file must not be group/world writable: {target}")
            if target.read_text(encoding="utf-8") != rendered:
                raise OAuthResourceError(f"drop-in file {target} drifted from OpenAPI source")
            written.append(target)

    return written


def write_github_outputs(files: list[Path], count: int) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8") as fh:
        fh.write(f"files={json.dumps([str(p) for p in files])}\n")
        fh.write(f"count={count}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--openapi",
        default=os.environ.get("INPUT_OPENAPI", "api/**/openapi.yaml"),
        help="OpenAPI YAML path(s) or glob pattern(s)",
    )
    parser.add_argument(
        "--mode",
        default=os.environ.get("INPUT_MODE", "export"),
        choices=("check", "export"),
        help="check validates OpenAPI declarations; export also writes drop-in JSON files",
    )
    parser.add_argument(
        "--output-dir",
        default=os.environ.get("INPUT_OUTPUT_DIR", "build/sysroot/usr/share/casaos/oauth/resources.d"),
        help="Destination directory for exported drop-in JSON files",
    )
    parser.add_argument(
        "--verify-files",
        action="store_true",
        default=os.environ.get("INPUT_VERIFY_FILES", "false").strip().lower() == "true",
        help="In check mode, also verify pre-committed JSON files in output-dir match OpenAPI",
    )
    args = parser.parse_args(argv)

    try:
        files = run(args.openapi, args.mode, Path(args.output_dir), verify_files=args.verify_files)
    except OAuthResourceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    count = len(files) if args.mode == "export" or args.verify_files else sum(
        len(load_resources_from_openapi(p)) for p in resolve_openapi_paths(args.openapi)
    )
    write_github_outputs(files, count)
    if args.mode == "export":
        for path in files:
            print(f"exported {path}")
    else:
        print(f"validated {count} OAuth resource declaration(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
