"""Legacy migration: snapshot, sanitise, reconcile."""

from .legacy import MigrationError, migrate_legacy, split_config

__all__ = ["MigrationError", "migrate_legacy", "split_config"]
