# Adapter maintenance

Maintainer-facing contracts for the Matrix adapter distribution: packaging
provenance, ownership boundaries, offline diagnostics, test tiers, fake smoke
sources, coordinated CI, and the adapter contract. The
[README](../../README.md) keeps the operator journey; this page holds the
material behind it.

## Packaging and provenance

This distribution registers the `medre.adapters` entry point and retains the
import namespace `medre.adapters.matrix`. Its original adapter source history
was extracted from MEDRE commit `e59c29dd31a95860d1cdbc19e531896616627a68`;
Git author and committer identities remain preserved. Runtime configuration and
adapter discovery do not depend on this repository's distribution name.

## Ownership and imports

This distribution owns Matrix's transport implementation, configuration models,
runtime wrapper, fake adapter, native addressing behavior, SDK requirements,
and protocol/SDK tests. MEDRE core owns generic events, routing, lifecycle,
storage, evidence, configuration orchestration, and installed-package discovery.

| Surface         | Adapter-owned import                                       |
| --------------- | ---------------------------------------------------------- |
| Config models   | `medre.config.adapters.matrix`                             |
| Runtime wrapper | `medre.config.adapters.matrix_runtime.MatrixRuntimeConfig` |
| SDK-free fake   | `medre.adapters.fakes.matrix.FakeMatrixAdapter`            |

Import the runtime wrapper from this distribution directly. Core has no named
wrapper compatibility bridge or transport SDK extras. The supported MEDRE
interface range and native SDK pins are declared in this project's
`pyproject.toml`. Use a compatible released core, or the exact qualified
core revision for development and native qualification.
Community adapter authors can use their own distribution names, import packages,
and hosting sources with the same `medre.adapters` entry-point contract.

MEDRE-authored adapter source is [MIT-licensed](../../LICENSE). This grant does
not relicense installed dependencies. Their license terms still apply to any
combined deployment or redistribution. See [dependency license notes](../../DEPENDENCY_LICENSES.md).

## Offline samples and diagnostics

This distribution contributes native fake values and an opaque conversation
address to `medre config sample`. Core includes only installed contributors;
a single contributor gets two fake instances for offline routing. Native
packet simulation methods remain adapter-specific. Run-session canonical
callback injection uses `AdapterContract.publish_inbound(event)`.

`medre adapters check --config bridge.yaml` distinguishes missing distributions
from broken/conflicting entry points. Basic CLI help and unrelated healthy
providers remain available when another provider fails discovery.

Matrix configures the core-owned `medre adapter matrix` parser. Optional CLI
registration failures are reported as `broken CLI contribution` without
disabling generic help, preflight, healthy commands, or runtime discovery.

Stopped-state maintenance derives this adapter's capture inventory from a
provider-owned declaration shipped in this distribution; the durable store and
token sidecar are declared honestly rather than guessed. See the
[stopped-state declaration contract](../spec/stopped-state.md).

## Tests

Protocol and SDK contract tests live in this repository with adapter-owned
helpers. Cross-adapter routing and lifecycle tests remain in MEDRE. Run the
tests through the locked uv core environment described in
[contributing](../../CONTRIBUTING.md). That workflow supports arbitrary core and
provider checkouts, including forks, without a separate manually configured
virtual environment. Select SDK, service, hardware, local integration and soak
tiers explicitly. Re-run the SDK-free sync before claiming an SDK-free proof.

## Fake smoke sources

The fake provides a synchronous `make_event(text=..., event_kind=...)` returning
a canonical event with its own adapter instance ID. After installing all
providers referenced by a fake bridge config, exercise a source with:

```bash
medre smoke --config bridge.yaml --source-adapter ADAPTER_ID --json
```

Use the configured instance ID, which may differ from the transport name. Each
normal smoke tests one source; inspect `source_candidates` and
`coverage_scope: single_source` in its report. Eligible sources must have started
and provide the helper. A pass requires delivery for every matched configured
route target, including targets unavailable after construction or startup.
Factory errors fail the smoke and trigger runtime cleanup. The result proves
fake direct-pipeline behavior; native callbacks and recipient delivery have
separate qualification tiers.

## Coordinated CI

The repository CI installs MEDRE core and this adapter. Its fake job omits
native SDK dependencies. The base and E2EE requirements in `pyproject.toml`
define the supported mindroom-nio range for users.

For regular SDK checks, Renovate proposes patch updates to
[`sdk-constraints.txt`](../../.github/ci/sdk-constraints.txt). Review the
resolved version in the job summary and the SDK contract results before
merging. The daily schedule resolves the range without that constraint to
catch new patches early. The separate Python 3.13 floor job always selects
the declared minimum. Change the minimum only when the adapter needs it.
When adopting a new SDK series, review both requirements and the CI
constraint together.

CI resolves MEDRE `main` once per run by default. Keep the repository Actions variable
`MEDRE_CORE_REF` unset so pull-request checks retain that baseline. Qualify a
candidate pair with a one-run dispatch and a full core commit SHA:

```bash
gh workflow run test.yml --ref ADAPTER_BRANCH -f core_ref=FULL_CORE_COMMIT_SHA
gh workflow run test.yml --ref ADAPTER_BRANCH -f core_ref=FULL_CORE_COMMIT_SHA -f sdk_ref=FULL_SDK_COMMIT_SHA
```

Record both revisions with the result. The candidate run does not replace the
adapter PR's checks against core `main`. Follow the
[coordinated-change policy](https://github.com/jeremiah-k/medre/blob/main/docs/dev/coordinated-changes.md)
for dependency order and merged compatibility pins.

A manual `sdk_ref` selects a full commit from `jeremiah-k/mindroom-nio` for
installed-SDK jobs. The candidate is installed within the locked core constraints;
its package version must satisfy the adapter's declared dependency. CI checks
package consistency and installed-source provenance, and records the exact SDK
commit. The candidate bypasses the reviewed patch constraint. Candidate-source runs qualify
an experiment; they do not change deployment dependencies or compatibility pins.

Core's compatibility matrix tests each selected adapter at the exact commit
recorded in its manifest, along with cross-adapter behavior. In a coordinated
checkout containing the selected sibling repos, run from MEDRE:

```bash
python scripts/ci/adapter_matrix.py --check-local
# Once all adapter changes are committed:
python scripts/ci/adapter_matrix.py --sync-local
```

The helper validates clean sibling checkouts and their entry points, and compares
Python distribution names using normalized case/separator spelling. Synchronizing
updates the manifest atomically without fetching or installing packages. Review
the manifest diff, merge adapter commits into their default branches first, then publish
the core pin update and run `python scripts/ci/adapter_matrix.py --check-merged`. A failed write preserves the original manifest and cleans up the temporary
file. Deployment projects should separately lock their chosen complete
package graph.

Standalone CI records the exact core and adapter SHAs tested against its
configured core baseline. MEDRE core CI qualifies the pinned compatibility
pair; a standalone green result does not qualify another core revision.
SDK qualification extras come from the selected core compatibility manifest,
while SDK versions remain authoritative in this adapter's package metadata.

## Adapter contract and quality

The [registration reference](https://github.com/jeremiah-k/medre/blob/main/docs/dev/adapter-registration.md)
documents every hook, its loading phase, and the minimal fake constructor/event
calls. Shared native-metadata helpers are public under `medre.adapters.metadata`.
Conformance tests use `medre.testing`; SDK pin checks read this distribution's
installed metadata while this repository chooses its SDK qualification extras.
The fake constructor and explicit-keyword event factory are checked in the
SDK-free tier. Native schemas and validated examples live in `docs/schemas` here.

Python policy is declared in pyproject.toml. Local work and CI use the same
committed Trunk launcher and pinned tools for all-file checks, alongside the
fake/native qualification tiers.
The native adapter package includes its own `py.typed` marker.
