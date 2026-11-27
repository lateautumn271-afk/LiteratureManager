"""Authoritative product database layer (plan 5.2)."""

from .database import Database, DatabaseError, schema_sql

__all__ = ["Database", "DatabaseError", "schema_sql"]
