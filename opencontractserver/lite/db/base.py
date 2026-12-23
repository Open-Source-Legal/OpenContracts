"""Database wrapper for the lite run profile's SQLite backend."""

from __future__ import annotations

from django.db.backends.sqlite3.base import DatabaseWrapper as SQLiteDatabaseWrapper
from django.db.backends.sqlite3.features import (
    DatabaseFeatures as SQLiteDatabaseFeatures,
)

from .functions import register_functions
from .schema import DatabaseSchemaEditor


class DatabaseFeatures(SQLiteDatabaseFeatures):
    supports_json_field_contains = True  # ``functions.json_contains``


class DatabaseWrapper(SQLiteDatabaseWrapper):
    features_class = DatabaseFeatures
    SchemaEditorClass = DatabaseSchemaEditor

    def get_new_connection(self, conn_params):
        connection = super().get_new_connection(conn_params)
        register_functions(connection)
        return connection
