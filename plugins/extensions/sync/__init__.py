"""Optional cloud state sync extension package (`plugins/extensions/sync/`).

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

from core.extensions import register_sync_provider

from . import engine as _engine
from .engine import (
    PRE_SYNC_BACKUP_FILENAME,
    SYNC_ACTIVE_BACKEND_KEY,
    SYNC_HOST_ID_KEY,
    SYNC_LAST_STATE_KEY,
    apply_remote_snapshot,
    assert_no_secret_config_keys,
    backup_db_pre_sync,
    configure_sync_backend,
    export_snapshot,
    export_snapshot_to_file,
    get_sync_active_backend,
    get_sync_last_state,
    get_sync_status,
    import_snapshot_from_file,
    list_sync_backends,
    probe_sync,
    pull_sync,
    push_sync,
    set_sync_last_state,
    sync_now,
)
from .envelope import (
    ENVELOPE_VERSION,
    MIN_READER_ENVELOPE_VERSION,
    SyncEnvelopeError,
    SyncIntegrityError,
    SyncVersionError,
    build_envelope,
    canonical_json_bytes,
    compute_payload_sha256,
    compute_text_sha256,
    portable_decision_view,
    portable_inbox_view,
    portable_instance_view,
    portable_task_view,
    sanitize_inbox_meta,
    sanitize_summary_path,
    validate_envelope,
)
from .merge import merge_snapshots


def register_sync_extension() -> None:
    """Register the cloud sync engine provider with Layer 1 `core.extensions`."""
    register_sync_provider(_engine)


register_sync_extension()

__all__ = [
    "ENVELOPE_VERSION",
    "MIN_READER_ENVELOPE_VERSION",
    "PRE_SYNC_BACKUP_FILENAME",
    "SYNC_ACTIVE_BACKEND_KEY",
    "SYNC_HOST_ID_KEY",
    "SYNC_LAST_STATE_KEY",
    "SyncEnvelopeError",
    "SyncIntegrityError",
    "SyncVersionError",
    "apply_remote_snapshot",
    "assert_no_secret_config_keys",
    "backup_db_pre_sync",
    "build_envelope",
    "canonical_json_bytes",
    "compute_payload_sha256",
    "compute_text_sha256",
    "configure_sync_backend",
    "export_snapshot",
    "export_snapshot_to_file",
    "get_sync_active_backend",
    "get_sync_last_state",
    "get_sync_status",
    "import_snapshot_from_file",
    "list_sync_backends",
    "merge_snapshots",
    "portable_decision_view",
    "portable_inbox_view",
    "portable_instance_view",
    "portable_task_view",
    "probe_sync",
    "pull_sync",
    "push_sync",
    "register_sync_extension",
    "sanitize_inbox_meta",
    "sanitize_summary_path",
    "set_sync_last_state",
    "sync_now",
    "validate_envelope",
]
