# Native Personal Health delivery report

Base `58bef77`, integrated local working tree. Commits, hosted verification, deployment, and publication are pending.

## Acceptance criteria and evidence

- The native SwiftUI package targets iPhone and iPad. It opens with synthetic data and pairs with a user-configured HTTPS origin using an independent reader credential.
- The portable Docker service supports a minimal dashboard response and optional Apple Health Auto Export ingestion, with distinct credentials. Its default host listener is loopback. The optional TLS configuration requires an explicit bind address and certificate.
- The iOS 26 Foundation Models path is opt-in and writes a short step trend recap from an aggregate observation. Device support and run-time generation still need Apple hardware verification.

## Verification

| Command | Exit | Evidence |
|---|---|---|
| `uv run --locked pytest -q` | 0 | 262 passed, including mobile auth isolation, replay, key mismatch, and ambiguous totals |
| `uv run --locked ruff check src tests scripts/create_local_settings.py scripts/verify_slice.py scripts/run_local_sync.py scripts/init_mobile_health.py` | 0 | Python lint |
| `uv run --locked ruff check --select S src/api scripts/init_mobile_health.py` | 0 | Python security lint |
| `uv run --locked python -B scripts/validate_framework.py` and `uv run --locked pip-audit --strict` | 0 | Agent definitions and locked Python dependency audit |
| `docker compose -f compose.mobile-health.yaml -p <synthetic-project> up --build -d --wait` | 0 | Isolated synthetic health, authorization, upload, replay, and dashboard checks |
| Compose with `-f compose.mobile-health.tls.yaml` and an ephemeral CA | 0 | Authorized test over validated TLS and rejection with an unknown CA |
| `uv run --no-project --with tree-sitter --with tree-sitter-swift python -B -` with the static package checker | 0 | Four Swift files parsed, plist valid, iPhone and iPad declared, ZIP verified |

## Independent QA, security and code review

QA verified unit tests, Compose rendering, credentials bootstrap, and native source structure. Security reviewed transport and credentials. Code review found a risk of writes under a mismatched database key. The service now verifies an authenticated store marker at startup and checks existing protected rows before creating a marker for an older store. The reviewer reproduced the original risk with synthetic records and verified that the fix preserves the original store. Connection changes and retries were also corrected after review. Mobile projection rejects totals whose point samples leave their overlap ambiguous.

## Gate decisions and next steps

Apple SDK compilation, iPad and iPhone runtime checks, and Apple Intelligence behavior are still unverified. The first device check is to unpack `PersonalHealth.swiftpm`, select **Run App** in Swift Playgrounds on iPad, and review sample mode. A separate approval is required for making the backend reachable over Wi-Fi, moving any existing records, and submission to App Store Connect. [Architecture and setup](../architecture/NATIVE_HEALTH.md)
