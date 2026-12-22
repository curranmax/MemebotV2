from __future__ import annotations

from collections.abc import Sequence

from discord import app_commands

from .collections import (
    ACTIVE_SCHEMAS,
    PLANNED_TV_SHOWS_SCHEMA,
    PLANNED_VIDEO_GAMES_SCHEMA,
    RESTAURANTS_SCHEMA,
)
from .discord_commands import build_collection_command_group
from .schema import CollectionSchema, DatabaseError, FieldMode, FieldSpec, FieldType
from .store import AsyncCollectionStore, Record, SQLiteCollectionStore


class DatabaseManager:
    """Manages SQLite-backed collections and their auto-generated Discord command groups."""

    def __init__(
        self,
        db_path: str = "data/databases.db",
        schemas: Sequence[CollectionSchema] = ACTIVE_SCHEMAS,
    ):
        self.db_path = db_path
        self.stores: dict[str, AsyncCollectionStore] = {}
        for schema in schemas:
            if schema.name in self.stores:
                raise ValueError(f'Duplicate collection name "{schema.name}".')
            sync_store = SQLiteCollectionStore(schema, db_path=db_path)
            self.stores[schema.name] = AsyncCollectionStore(sync_store)

    def get_store(self, name: str) -> AsyncCollectionStore:
        return self.stores[name]

    def getDiscordCommands(self) -> list[app_commands.Group]:
        return [build_collection_command_group(store) for store in self.stores.values()]

    def close(self) -> None:
        for store in self.stores.values():
            store.close()


__all__ = [
    "ACTIVE_SCHEMAS",
    "AsyncCollectionStore",
    "CollectionSchema",
    "DatabaseError",
    "DatabaseManager",
    "FieldMode",
    "FieldSpec",
    "FieldType",
    "PLANNED_TV_SHOWS_SCHEMA",
    "PLANNED_VIDEO_GAMES_SCHEMA",
    "RESTAURANTS_SCHEMA",
    "Record",
    "SQLiteCollectionStore",
    "build_collection_command_group",
]
