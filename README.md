# IceWhaleTech reusable workflows

This repository contains shared GitHub Actions workflows used by IceWhaleTech
service repositories.

## OpenAPI SDK Builder

The OpenAPI SDK workflows run the versioned Builder image
`ghcr.io/icewhaletech/openapi-sdk-builder:0.1.0`. Service repositories own
their OpenAPI documents, `openapi-sdk.yaml`, package version, and release
trigger. The shared workflows own generation, compilation, packaging, and npm
publishing behavior.

### Check an SDK

The caller repository must have Read access under the Builder package's
**Manage Actions access** settings.

```yaml
name: Check OpenAPI SDK

on:
  pull_request:
    paths:
      - "api/**/*.yaml"
      - openapi-sdk.yaml
  push:
    branches:
      - main
    paths:
      - "api/**/*.yaml"
      - openapi-sdk.yaml

jobs:
  check:
    permissions:
      contents: read
      packages: read
    uses: IceWhaleTech/github/.github/workflows/openapi_sdk_check.yml@openapi-sdk-v1.0.2
    with:
      config-path: openapi-sdk.yaml
```

### Publish an SDK

The npm package's trusted publisher must name the caller repository and caller
workflow file. npm validates the caller (for example, `npm.yaml`), not
`openapi_sdk_release.yml`. Both the caller and reusable workflow must grant
`id-token: write`.

```yaml
name: Publish npm

on:
  push:
    tags:
      - "v*.*.*"
  workflow_dispatch:
    inputs:
      version:
        description: Semver package version
        required: true
        type: string

jobs:
  publish:
    permissions:
      contents: read
      packages: read
      id-token: write
    uses: IceWhaleTech/github/.github/workflows/openapi_sdk_release.yml@openapi-sdk-v1.0.2
    with:
      config-path: openapi-sdk.yaml
      version: ${{ inputs.version || github.ref_name }}
```

`version` may start with `v`; the Builder removes it before creating the npm
package. `npm-tag` defaults to `latest`.

Repositories whose OpenAPI documents live in Git submodules can pass
`checkout-submodules: true`. If those submodules are private, also pass the
existing `API_TOKEN_GITHUB` secret:

```yaml
    with:
      checkout-submodules: true
    secrets:
      API_TOKEN_GITHUB: ${{ secrets.API_TOKEN_GITHUB }}
```

Callers should pin these workflows to a release tag such as
`@openapi-sdk-v1.0.2` (or a full commit SHA), rather than `@main`.

## Publish RAW application packages to e2e

Use the immutable `raw-publish-v1.0.0` tag (or full commit SHA). The publisher
imports and verifies a package; device installation is a separate platform action.

Create a repository-scoped credential in **Application artifacts → CI publishing**.
Set Actions Variable `E2E_PLATFORM_URL` and Secret `E2E_RAW_PUBLISH_TOKEN` in the
calling repository, or authorize it to use organization values. The caller owns
network reachability. The runner needs Python 3; local builds also use Git to
record the actual checkout commit.

Add this step at the end of the job that builds the RAW file:

```yaml
- name: Publish RAW to e2e
  id: e2e
  uses: IceWhaleTech/github/actions/publish-raw@raw-publish-v1.0.0
  with:
    platform-url: ${{ vars.E2E_PLATFORM_URL }}
    publish-token: ${{ secrets.E2E_RAW_PUBLISH_TOKEN }}
    package-path: dist/folio.raw
    # meta-path: dist/folio.raw.meta.json (optional zimaos-raw-pack sidecar; forwards Ed25519 signature)
    # source-commit: actual 40-character build commit (defaults to checkout HEAD)
    # source-ref: refs/tags/v1.2.3 (defaults to github.ref)
    # expected-version: 1.2.3 (optional exact package version assertion)
```

Choose one transport; both are supported by `raw-publish-v1.0.0`:

| Input | Package transfer | Checksum |
| --- | --- | --- |
| `package-path` | The GitHub runner streams its local RAW file to e2e | Computed from the local file |
| `package-url` | The runner sends metadata; e2e downloads the URL itself | Supply the RAW file SHA-256 |

### Submit a download URL from the current job

The same composite Action accepts a URL instead of a local path. The example
expects the build/release steps to set `RAW_PACKAGE_URL` and `RAW_SHA256`:

```yaml
- name: Import published RAW download URL
  id: e2e
  uses: IceWhaleTech/github/actions/publish-raw@raw-publish-v1.0.0
  with:
    platform-url: ${{ vars.E2E_PLATFORM_URL }}
    publish-token: ${{ secrets.E2E_RAW_PUBLISH_TOKEN }}
    package-url: ${{ env.RAW_PACKAGE_URL }}
    sha256: ${{ env.RAW_SHA256 }}
    filename: folio.raw
    source-commit: ${{ github.sha }} # Must identify the actual built commit
```

Omit `package-path` in URL mode. The URL may point to an existing GitHub Release,
object store or other HTTP(S) download endpoint that e2e can access. RAW bytes do
not pass through this Action. e2e downloads to a temporary file, verifies the
checksum and package metadata, writes the package to its configured artifact
storage (typically local RustFS), and reads it back to verify the stored bytes.
The Action waits for that process to finish. Later downloads/deployments use the
managed copy; a saved source URL alone is not considered an imported artifact.

### Submit a URL from a separate reusable-workflow job

No Actions artifact upload is needed. A caller with a build job that outputs the
URL and checksum can instead use the URL-only reusable workflow:

```yaml
jobs:
  publish-e2e:
    needs: build
    permissions:
      contents: read
    uses: IceWhaleTech/github/.github/workflows/raw_artifact_publish.yml@raw-publish-v1.0.0
    with:
      package-url: ${{ needs.build.outputs.raw-url }}
      sha256: ${{ needs.build.outputs.raw-sha256 }}
      source-commit: ${{ needs.build.outputs.source-commit }}
      source-ref: ${{ needs.build.outputs.source-ref }}
      filename: folio.raw
      # platform-url defaults to caller vars.E2E_PLATFORM_URL
      # runs-on: '["self-hosted", "Linux", "X64", "my-network"]'
    secrets:
      E2E_RAW_PUBLISH_TOKEN: ${{ secrets.E2E_RAW_PUBLISH_TOKEN }}
```

`build` is caller-defined and must output the actual source commit/ref and package
checksum. The platform must be able to download the URL; private GitHub web URLs
are not direct download links. Signed URLs must last through ingestion. An import
source does not become a managed replica and is not deleted when the platform
artifact is deleted.

The Action accepts exactly one of `package-path` / `package-url`. URL mode requires
`sha256`; local files are streamed and hashed automatically. Optional `meta-path`
forwards a `zimaos-raw-pack` `.raw.meta.json` sidecar (`schema_version`, `sha256`,
`signature`, `signed`, and module metadata) into `payload.meta` /
`X-E2E-RAW-Metadata` for end-to-end provenance and Ed25519 verification on e2e. `filename` preserves
the original download name. The package manifest is authoritative for its version;
git tags are recorded separately. The Action returns `task-id`, `sha256`, verified
`artifact-id` and `artifact-url`, and writes a step summary. The reusable workflow
returns task and artifact outputs. Import failures and timeouts fail the job;
timeouts leave the platform task running and preserve its ID. Default wait is
1800 seconds (`wait-timeout` input).

Same repository/run/attempt/SHA/filename reuses the original task. Changed build
metadata under that identity is rejected. Distinct attempts retain provenance
while deduplicating bytes. Failed imports require a new GitHub run attempt, rather
than silently creating another task. Credentials cannot delete packages, access
settings, or deploy to devices. Rotate the Secret before revoking the old token.

Use credentials only in trusted branches/tags or protected manual jobs. Do not
expose them to untrusted PRs/forks or execute their code using `pull_request_target`.
Local mock-HTTP tests run without credentials or external services. The package's
Action and reusable workflow share the same immutable `raw-publish-v*` release tag;
merge and pass checks before tagging, and never move existing tags. Real service
integration requires caller configuration after isolated acceptance.

## OAuth Resource Drop-In Catalog

Service repositories maintain only their OpenAPI `x-zima-resource` (single
audience) or `x-zima-resources` (multiple audiences) declarations. The shared
Action validates the declaration against `ZimaOS-UserService`'s drop-in schema
on PRs and exports `/usr/share/casaos/oauth/resources.d/*.json` with `0755`/`0644`
permissions at release packaging time — eliminating hand-maintained JSON copies
in each service repository.

### Validate on pull requests

```yaml
name: Check OAuth Resources

on:
  pull_request:
    paths:
      - "api/**/openapi.yaml"
  push:
    branches:
      - main
    paths:
      - "api/**/openapi.yaml"

jobs:
  check:
    permissions:
      contents: read
    uses: IceWhaleTech/github/.github/workflows/oauth_resource_check.yml@oauth-resources-v1.0.0
    with:
      openapi: api/ai_gateway/openapi.yaml
```

### Export during release packaging

Add `/build/sysroot/usr/share/casaos/oauth/resources.d/` to `.gitignore` so
exported files never dirty the Git tree, then run the composite Action before
packaging (GoReleaser or custom tar packaging):

```yaml
- name: Export OAuth drop-in resource definitions
  uses: IceWhaleTech/github/actions/oauth-resources@oauth-resources-v1.0.0
  with:
    openapi: api/agent_management/openapi.yaml
    mode: export
```

Output filenames are derived deterministically from each `audience` (for
example, `urn:zimaos:ai` → `zimaos-ai.json`, `urn:zimaos:media` →
`zimaos-media.json`, `urn:zimaos:agent` → `zimaos-agent.json`). Pin callers to
an immutable release tag such as `@oauth-resources-v1.0.0`.

## Pack ZimaOS RAW Modules & Publish to Developer Center

Two stdlib-only composite Actions standardize ZimaOS 2.0 native `.raw` module
verification, SquashFS packaging, Ed25519 signing, and submission to
`developers.zimaos.com`:

### 1. Validate a `.raw` module on pull requests (`raw_pack_check.yml`)

No signing key is required for PR checks (`verify-only: 'true'`). Defaults to the
`icewhale-linux-amd64` ARC runner (override via `runs-on` if needed) and
automatically downloads the pinned `raw-pack-v0.1.0` binary from OSS with
SHA-256 verification:

```yaml
jobs:
  verify-raw:
    permissions:
      contents: read
    uses: IceWhaleTech/github/.github/workflows/raw_pack_check.yml@pack-raw-v1.0.0
    with:
      sysroot: build/sysroot
      name: zimaos_insights
      version: 0.1.0-pr
      arch: amd64
      sysext-level: '2'
      # runs-on: icewhale-linux-amd64 (default; set e.g. ubuntu-latest if needed)
```

### 2. Pack and sign a `.raw` module (`actions/pack-raw`)

Accepts either `sysroot` or a GoReleaser `.tar.gz` `archive` (rejecting tar
path traversal and escaping symlinks). By default it automatically downloads,
SHA-256-verifies, and caches (in `RUNNER_TOOL_CACHE` when available) the pinned
`raw-pack-v0.1.0` binary for the host runner (`linux/amd64`, `linux/arm64`,
`darwin/arm64`) with zero boilerplate. Override binary resolution if needed via
`binary-url` + `binary-sha256` (OSS or authenticated GitHub Release),
`binary-path`, or `source-ref` (source build from `source-repo`):

```yaml
- name: Pack and sign RAW module
  id: pack
  uses: IceWhaleTech/github/actions/pack-raw@pack-raw-v1.0.0
  with:
    sysroot: build/sysroot
    name: zimaos_insights
    version: ${{ github.ref_name }}
    arch: amd64
    sysext-level: '2'
    signing-key: ${{ secrets.ZIMAOS_MODULE_SIGNING_KEY }}
```

Set `unsigned: 'true'` for local/dev CI builds without `signing-key`.

### 3. Submit a release to ZimaOS Developer Center (`actions/publish-developer-release`)

Creates a draft release, uploads `amd64`/`arm64` `.raw` artifacts with SHA-256
verification, runs 5-layer automated admission checks, and submits for admin
Ed25519 notarization and R2 channel publication:

```yaml
- name: Publish to ZimaOS Developer Center
  uses: IceWhaleTech/github/actions/publish-developer-release@pack-raw-v1.0.0
  with:
    developers-url: https://developers.zimaos.com
    publish-token: ${{ secrets.ZIMAOS_DEVELOPERS_TOKEN }}
    app-id: zimaos_insights
    version: ${{ github.ref_name }}
    channel: beta
    manifest-path: build/sysroot/usr/share/casaos/modules/zimaos_insights.json
    amd64-raw: ${{ steps.pack.outputs.raw-path }}
```
