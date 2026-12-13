"""PostgreSQL storage for the local companion (ADR-015, docs/architecture/LOCAL_STORAGE.md).

Modules are added by the STORAGE-* tasks. This package file stays free of imports so that each
module can be loaded on its own, for example ``python -m src.api.localdb.migrate``.
"""
