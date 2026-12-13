# ADR-013 Native Personal Health companion

**Status** Implemented locally, pending Apple device verification and release approval.

The owner chose a native iPhone and iPad app and a containerized backend that can move to another host later. Use one SwiftUI app playground targeting both devices and a versioned HTTPS API backed by the encrypted SQLite store. Keep app reads and Apple Health ingestion behind independent credentials. The read response exposes dashboards and workout counts. It excludes clinical documents, raw Apple archives, and location traces.

The container defaults to loopback, with an explicit HTTPS configuration for a network connection. An Apple device pairs to a user-configured HTTPS origin and keeps the successful pairing in its local Keychain. The AI recap uses Apple Foundation Models on supported devices with a narrow input based on step trends. New read projections can be added to versioned API responses as the app grows.

The existing local receiver and dashboard remain available during testing. Reverting the app build or stopping the new container does not modify the legacy data path. A production deployment, migration, and App Store release each require owner approval.
