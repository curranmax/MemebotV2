from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
import sqlite3
import typing

from .schema import (
    CollectionSchema,
    DatabaseError,
    FieldMode,
    FieldSpec,
    FieldType,
    NumericFilter,
    parse_numeric_filter,
)


@dataclass
class Record:
    id: int
    fields: dict[str, typing.Any]

    def key(self, schema: CollectionSchema) -> str:
        return self.fields[schema.key_field]


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SQLiteCollectionStore:
    """Synchronous SQLite storage engine for a single CollectionSchema."""

    def __init__(self, schema: CollectionSchema, db_path: str = "data/databases.db"):
        self.schema = schema
        self.db_path = db_path

        if db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)

        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")

        self._initialize_schema()

    def close(self) -> None:
        self._conn.close()

    @property
    def _table(self) -> str:
        return self.schema.name

    def _initialize_schema(self) -> None:
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS enum_values (
                    collection TEXT NOT NULL,
                    enum_name TEXT NOT NULL,
                    value TEXT NOT NULL,
                    value_norm TEXT NOT NULL,
                    PRIMARY KEY (collection, enum_name, value_norm)
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS initialized_enums (
                    collection TEXT NOT NULL,
                    enum_name TEXT NOT NULL,
                    PRIMARY KEY (collection, enum_name)
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS record_list_values (
                    collection TEXT NOT NULL,
                    record_id INTEGER NOT NULL,
                    field_name TEXT NOT NULL,
                    value TEXT NOT NULL,
                    value_norm TEXT NOT NULL,
                    PRIMARY KEY (collection, record_id, field_name, value_norm)
                )
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_record_list_lookup
                ON record_list_values (collection, field_name, value_norm)
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_record_list_record
                ON record_list_values (collection, record_id)
                """
            )

            # Create per-collection table for scalar fields
            col_defs = [
                "id INTEGER PRIMARY KEY AUTOINCREMENT",
                "key_norm TEXT NOT NULL UNIQUE",
            ]
            for spec in self.schema.scalar_fields:
                not_null = " NOT NULL" if spec.mode == FieldMode.REQUIRED else ""
                col_defs.append(f"{spec.name} {spec.sql_type}{not_null}")

            self._conn.execute(
                f"CREATE TABLE IF NOT EXISTS {self._table} ({', '.join(col_defs)})"
            )

            # Reconcile any newly added scalar columns (auto-migration for optional fields)
            existing_cols = {
                row["name"]
                for row in self._conn.execute(f"PRAGMA table_info({self._table})").fetchall()
            }
            for spec in self.schema.scalar_fields:
                if spec.name not in existing_cols:
                    if spec.mode == FieldMode.REQUIRED:
                        row_count = self._conn.execute(
                            f"SELECT COUNT(*) FROM {self._table}"
                        ).fetchone()[0]
                        if row_count > 0:
                            raise DatabaseError(
                                f'Cannot auto-migrate new required column "{spec.name}" on non-empty table "{self._table}".'
                            )
                    self._conn.execute(
                        f"ALTER TABLE {self._table} ADD COLUMN {spec.name} {spec.sql_type}"
                    )

            # Seed default enum values once per (collection, enum_name)
            for enum_name, defaults in self.schema.default_enum_values_by_name().items():
                already_init = self._conn.execute(
                    "SELECT 1 FROM initialized_enums WHERE collection = ? AND enum_name = ?",
                    (self.schema.name, enum_name),
                ).fetchone()
                if already_init is None:
                    for val in defaults:
                        self._conn.execute(
                            """
                            INSERT OR IGNORE INTO enum_values (collection, enum_name, value, value_norm)
                            VALUES (?, ?, ?, ?)
                            """,
                            (self.schema.name, enum_name, val, val.casefold()),
                        )
                    self._conn.execute(
                        "INSERT INTO initialized_enums (collection, enum_name) VALUES (?, ?)",
                        (self.schema.name, enum_name),
                    )

    # ------------------------------------------------------------------
    # Enum operations
    # ------------------------------------------------------------------

    def _require_enum_name(self, enum_name: str) -> str:
        lookup = {name.casefold(): name for name in self.schema.enum_names}
        canonical = lookup.get(enum_name.strip().casefold())
        if canonical is None:
            valid = ", ".join(self.schema.enum_names) or "none"
            raise DatabaseError(
                f'Unknown enum "{enum_name}". Available enums: {valid}.'
            )
        return canonical

    def list_enum_values(self, enum_name: str) -> list[str]:
        canonical = self._require_enum_name(enum_name)
        rows = self._conn.execute(
            """
            SELECT value FROM enum_values
            WHERE collection = ? AND enum_name = ?
            ORDER BY value_norm ASC
            """,
            (self.schema.name, canonical),
        ).fetchall()
        return [row["value"] for row in rows]

    def list_all_enums(self) -> dict[str, list[str]]:
        return {name: self.list_enum_values(name) for name in self.schema.enum_names}

    def add_enum_value(self, enum_name: str, value: str) -> str:
        canonical_enum = self._require_enum_name(enum_name)
        cleaned = value.strip()
        if not cleaned:
            raise DatabaseError("Enum value cannot be empty.")
        if "," in cleaned:
            raise DatabaseError('Enum values cannot contain commas (",").')

        existing = self._conn.execute(
            """
            SELECT value FROM enum_values
            WHERE collection = ? AND enum_name = ? AND value_norm = ?
            """,
            (self.schema.name, canonical_enum, cleaned.casefold()),
        ).fetchone()
        if existing is not None:
            raise DatabaseError(
                f'Value "{existing["value"]}" already exists in enum "{canonical_enum}".'
            )

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO enum_values (collection, enum_name, value, value_norm)
                VALUES (?, ?, ?, ?)
                """,
                (self.schema.name, canonical_enum, cleaned, cleaned.casefold()),
            )
        return cleaned

    def remove_enum_value(self, enum_name: str, value: str) -> tuple[str, int]:
        """Remove an enum value and clean up references. Returns (canonical_value, affected_record_count)."""
        canonical_enum = self._require_enum_name(enum_name)
        cleaned = value.strip()
        row = self._conn.execute(
            """
            SELECT value, value_norm FROM enum_values
            WHERE collection = ? AND enum_name = ? AND value_norm = ?
            """,
            (self.schema.name, canonical_enum, cleaned.casefold()),
        ).fetchone()
        if row is None:
            raise DatabaseError(f'Value "{cleaned}" is not in enum "{canonical_enum}".')

        canonical_val = row["value"]
        val_norm = row["value_norm"]
        fields_using = self.schema.fields_using_enum(canonical_enum)

        # Refuse deletion if any REQUIRED scalar enum field still uses this value
        for spec in fields_using:
            if spec.mode == FieldMode.REQUIRED:
                blocking = self._conn.execute(
                    f"SELECT {self.schema.key_field} FROM {self._table} WHERE {spec.name} = ?",
                    (canonical_val,),
                ).fetchall()
                if blocking:
                    names = ", ".join(f'"{r[0]}"' for r in blocking[:5])
                    more = f" (+{len(blocking) - 5} more)" if len(blocking) > 5 else ""
                    raise DatabaseError(
                        f'Cannot remove "{canonical_val}" from "{canonical_enum}" because '
                        f'required field "{spec.label}" uses it on: {names}{more}. '
                        f'Update or rename those records first.'
                    )

        affected_ids: set[int] = set()
        with self._conn:
            for spec in fields_using:
                if spec.mode == FieldMode.OPTIONAL:
                    rows = self._conn.execute(
                        f"SELECT id FROM {self._table} WHERE {spec.name} = ?",
                        (canonical_val,),
                    ).fetchall()
                    affected_ids.update(r["id"] for r in rows)
                    self._conn.execute(
                        f"UPDATE {self._table} SET {spec.name} = NULL WHERE {spec.name} = ?",
                        (canonical_val,),
                    )
                elif spec.mode == FieldMode.REPEATED:
                    rows = self._conn.execute(
                        """
                        SELECT record_id FROM record_list_values
                        WHERE collection = ? AND field_name = ? AND value_norm = ?
                        """,
                        (self.schema.name, spec.name, val_norm),
                    ).fetchall()
                    affected_ids.update(r["record_id"] for r in rows)
                    self._conn.execute(
                        """
                        DELETE FROM record_list_values
                        WHERE collection = ? AND field_name = ? AND value_norm = ?
                        """,
                        (self.schema.name, spec.name, val_norm),
                    )

            self._conn.execute(
                """
                DELETE FROM enum_values
                WHERE collection = ? AND enum_name = ? AND value_norm = ?
                """,
                (self.schema.name, canonical_enum, val_norm),
            )

        return canonical_val, len(affected_ids)

    def rename_enum_value(
        self, enum_name: str, old_value: str, new_value: str
    ) -> tuple[str, str, int]:
        """Rename an enum value across enum_values and all referencing records."""
        canonical_enum = self._require_enum_name(enum_name)
        old_cleaned = old_value.strip()
        new_cleaned = new_value.strip()

        if not new_cleaned:
            raise DatabaseError("New enum value cannot be empty.")
        if "," in new_cleaned:
            raise DatabaseError('Enum values cannot contain commas (",").')

        old_row = self._conn.execute(
            """
            SELECT value, value_norm FROM enum_values
            WHERE collection = ? AND enum_name = ? AND value_norm = ?
            """,
            (self.schema.name, canonical_enum, old_cleaned.casefold()),
        ).fetchone()
        if old_row is None:
            raise DatabaseError(f'Value "{old_cleaned}" is not in enum "{canonical_enum}".')

        old_canonical = old_row["value"]
        old_norm = old_row["value_norm"]
        new_norm = new_cleaned.casefold()

        if new_norm != old_norm:
            collision = self._conn.execute(
                """
                SELECT value FROM enum_values
                WHERE collection = ? AND enum_name = ? AND value_norm = ?
                """,
                (self.schema.name, canonical_enum, new_norm),
            ).fetchone()
            if collision is not None:
                raise DatabaseError(
                    f'Value "{collision["value"]}" already exists in enum "{canonical_enum}".'
                )
        elif new_cleaned == old_canonical:
            raise DatabaseError(f'New value "{new_cleaned}" is identical to the existing value.')

        fields_using = self.schema.fields_using_enum(canonical_enum)
        affected_ids: set[int] = set()

        with self._conn:
            self._conn.execute(
                """
                UPDATE enum_values
                SET value = ?, value_norm = ?
                WHERE collection = ? AND enum_name = ? AND value_norm = ?
                """,
                (new_cleaned, new_norm, self.schema.name, canonical_enum, old_norm),
            )

            for spec in fields_using:
                if spec.mode in (FieldMode.REQUIRED, FieldMode.OPTIONAL):
                    rows = self._conn.execute(
                        f"SELECT id FROM {self._table} WHERE {spec.name} = ?",
                        (old_canonical,),
                    ).fetchall()
                    affected_ids.update(r["id"] for r in rows)
                    self._conn.execute(
                        f"UPDATE {self._table} SET {spec.name} = ? WHERE {spec.name} = ?",
                        (new_cleaned, old_canonical),
                    )
                elif spec.mode == FieldMode.REPEATED:
                    rows = self._conn.execute(
                        """
                        SELECT record_id FROM record_list_values
                        WHERE collection = ? AND field_name = ? AND value_norm = ?
                        """,
                        (self.schema.name, spec.name, old_norm),
                    ).fetchall()
                    affected_ids.update(r["record_id"] for r in rows)
                    self._conn.execute(
                        """
                        UPDATE record_list_values
                        SET value = ?, value_norm = ?
                        WHERE collection = ? AND field_name = ? AND value_norm = ?
                        """,
                        (new_cleaned, new_norm, self.schema.name, spec.name, old_norm),
                    )

        return old_canonical, new_cleaned, len(affected_ids)

    # ------------------------------------------------------------------
    # Record helpers
    # ------------------------------------------------------------------

    def _to_sql_scalar(self, spec: FieldSpec, value: typing.Any) -> typing.Any:
        if value is None:
            return None
        if spec.field_type == FieldType.BOOL:
            return 1 if value else 0
        return value

    def _from_sql_scalar(self, spec: FieldSpec, value: typing.Any) -> typing.Any:
        if value is None:
            return None
        if spec.field_type == FieldType.BOOL:
            return bool(value)
        if spec.field_type == FieldType.INT:
            return int(value)
        if spec.field_type == FieldType.FLOAT:
            return float(value)
        return value

    def _hydrate_records(self, rows: list[sqlite3.Row]) -> list[Record]:
        if not rows:
            return []

        record_ids = [row["id"] for row in rows]
        repeated_map: dict[int, dict[str, list[str]]] = {
            rid: {spec.name: [] for spec in self.schema.repeated_fields}
            for rid in record_ids
        }

        if self.schema.repeated_fields:
            placeholders = ", ".join("?" for _ in record_ids)
            list_rows = self._conn.execute(
                f"""
                SELECT record_id, field_name, value
                FROM record_list_values
                WHERE collection = ? AND record_id IN ({placeholders})
                ORDER BY value_norm ASC
                """,
                [self.schema.name, *record_ids],
            ).fetchall()
            for lrow in list_rows:
                fname = lrow["field_name"]
                if fname in repeated_map[lrow["record_id"]]:
                    repeated_map[lrow["record_id"]][fname].append(lrow["value"])

        records: list[Record] = []
        for row in rows:
            rid = row["id"]
            fields_dict: dict[str, typing.Any] = {}
            for spec in self.schema.fields:
                if spec.mode == FieldMode.REPEATED:
                    fields_dict[spec.name] = repeated_map[rid][spec.name]
                else:
                    fields_dict[spec.name] = self._from_sql_scalar(spec, row[spec.name])
            records.append(Record(id=rid, fields=fields_dict))
        return records

    def _validate_all_fields(self, raw_fields: dict[str, typing.Any]) -> dict[str, typing.Any]:
        unknown = set(raw_fields.keys()) - set(self.schema.field_map.keys())
        if unknown:
            raise DatabaseError(f'Unknown field(s): {", ".join(sorted(unknown))}.')

        enum_cache = self.list_all_enums()
        cleaned: dict[str, typing.Any] = {}
        for spec in self.schema.fields:
            raw_val = raw_fields.get(spec.name, None)
            enum_vals = enum_cache[spec.enum_name] if spec.enum_name is not None else None
            cleaned[spec.name] = spec.validate(raw_val, enum_vals)
        return cleaned

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    def add_record(self, fields: dict[str, typing.Any]) -> Record:
        cleaned = self._validate_all_fields(fields)
        key_val = cleaned[self.schema.key_field]
        key_norm = self.schema.normalize_key(key_val)

        existing = self._conn.execute(
            f"SELECT {self.schema.key_field} FROM {self._table} WHERE key_norm = ?",
            (key_norm,),
        ).fetchone()
        if existing is not None:
            raise DatabaseError(
                f'A {self.schema.singular_name} named "{existing[0]}" already exists.'
            )

        scalar_names = [spec.name for spec in self.schema.scalar_fields]
        cols = ["key_norm", *scalar_names]
        vals = [key_norm, *(self._to_sql_scalar(spec, cleaned[spec.name]) for spec in self.schema.scalar_fields)]
        placeholders = ", ".join("?" for _ in cols)

        with self._conn:
            cursor = self._conn.execute(
                f"INSERT INTO {self._table} ({', '.join(cols)}) VALUES ({placeholders})",
                vals,
            )
            record_id = cursor.lastrowid
            assert record_id is not None

            for spec in self.schema.repeated_fields:
                for item in cleaned[spec.name]:
                    item_str = str(item)
                    self._conn.execute(
                        """
                        INSERT INTO record_list_values (collection, record_id, field_name, value, value_norm)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (self.schema.name, record_id, spec.name, item_str, item_str.casefold()),
                    )

        return Record(id=record_id, fields=cleaned)

    def get_record(self, key_value: str) -> Record | None:
        key_norm = self.schema.normalize_key(key_value)
        row = self._conn.execute(
            f"SELECT * FROM {self._table} WHERE key_norm = ?",
            (key_norm,),
        ).fetchone()
        if row is None:
            return None
        return self._hydrate_records([row])[0]

    def update_record(
        self,
        key_value: str,
        updates: dict[str, typing.Any] | None = None,
        repeated_ops: dict[str, tuple[str, list[str], list[str]]] | None = None,
    ) -> Record:
        existing = self.get_record(key_value)
        if existing is None:
            raise DatabaseError(
                f'No {self.schema.singular_name} named "{key_value.strip()}" was found.'
            )

        updates = dict(updates or {})
        repeated_ops = dict(repeated_ops or {})

        unknown = (set(updates.keys()) | set(repeated_ops.keys())) - set(self.schema.field_map.keys())
        if unknown:
            raise DatabaseError(f'Unknown field(s): {", ".join(sorted(unknown))}.')

        enum_cache = self.list_all_enums()
        merged = dict(existing.fields)

        # Apply direct updates
        for fname, val in updates.items():
            merged[fname] = val

        # Apply repeated-field operations (replace / incremental / clear)
        for fname, (mode, additions, removals) in repeated_ops.items():
            spec = self.schema.field_map[fname]
            if spec.mode != FieldMode.REPEATED:
                raise DatabaseError(f'Field "{spec.label}" is not a repeated field.')
            enum_vals = enum_cache[spec.enum_name] if spec.enum_name is not None else None

            if mode == "clear":
                merged[fname] = []
            elif mode == "replace":
                merged[fname] = spec.validate(additions, enum_vals)
            elif mode == "incremental":
                current_items = list(merged[fname])
                # Validate additions & removals up front so typos fail cleanly
                validated_adds = spec.validate(additions, enum_vals)
                validated_rems = spec.validate(removals, enum_vals)
                rem_norms = {str(v).casefold() for v in validated_rems}
                kept = [v for v in current_items if str(v).casefold() not in rem_norms]
                existing_norms = {str(v).casefold() for v in kept}
                for item in validated_adds:
                    if str(item).casefold() not in existing_norms:
                        kept.append(item)
                        existing_norms.add(str(item).casefold())
                merged[fname] = kept
            else:
                raise DatabaseError(f'Unknown repeated update mode "{mode}".')

        cleaned = self._validate_all_fields(merged)
        new_key_norm = self.schema.normalize_key(cleaned[self.schema.key_field])
        old_key_norm = self.schema.normalize_key(existing.fields[self.schema.key_field])

        if new_key_norm != old_key_norm:
            collision = self._conn.execute(
                f"SELECT {self.schema.key_field} FROM {self._table} WHERE key_norm = ?",
                (new_key_norm,),
            ).fetchone()
            if collision is not None:
                raise DatabaseError(
                    f'A {self.schema.singular_name} named "{collision[0]}" already exists.'
                )

        set_clauses = ["key_norm = ?"]
        params: list[typing.Any] = [new_key_norm]
        for spec in self.schema.scalar_fields:
            set_clauses.append(f"{spec.name} = ?")
            params.append(self._to_sql_scalar(spec, cleaned[spec.name]))
        params.append(existing.id)

        with self._conn:
            self._conn.execute(
                f"UPDATE {self._table} SET {', '.join(set_clauses)} WHERE id = ?",
                params,
            )
            if self.schema.repeated_fields:
                self._conn.execute(
                    "DELETE FROM record_list_values WHERE collection = ? AND record_id = ?",
                    (self.schema.name, existing.id),
                )
                for spec in self.schema.repeated_fields:
                    for item in cleaned[spec.name]:
                        item_str = str(item)
                        self._conn.execute(
                            """
                            INSERT INTO record_list_values (collection, record_id, field_name, value, value_norm)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (self.schema.name, existing.id, spec.name, item_str, item_str.casefold()),
                        )

        return self.get_record(cleaned[self.schema.key_field]) or Record(id=existing.id, fields=cleaned)

    def remove_record(self, key_value: str) -> Record:
        existing = self.get_record(key_value)
        if existing is None:
            raise DatabaseError(
                f'No {self.schema.singular_name} named "{key_value.strip()}" was found.'
            )
        with self._conn:
            self._conn.execute(
                "DELETE FROM record_list_values WHERE collection = ? AND record_id = ?",
                (self.schema.name, existing.id),
            )
            self._conn.execute(
                f"DELETE FROM {self._table} WHERE id = ?",
                (existing.id,),
            )
        return existing

    # ------------------------------------------------------------------
    # Querying & autocomplete helpers
    # ------------------------------------------------------------------

    def query(
        self,
        filters: dict[str, typing.Any] | None = None,
        sort_by: str | None = None,
        sort_desc: bool = False,
    ) -> list[Record]:
        where_clauses: list[str] = []
        params: list[typing.Any] = []
        enum_cache: dict[str, list[str]] | None = None

        for fname, raw_filter in (filters or {}).items():
            if raw_filter is None:
                continue
            if fname not in self.schema.field_map:
                raise DatabaseError(f'Unknown query field "{fname}".')
            spec = self.schema.field_map[fname]

            if spec.mode == FieldMode.REPEATED:
                values = raw_filter if isinstance(raw_filter, (list, tuple)) else [raw_filter]
                cleaned_vals = [str(v).strip() for v in values if str(v).strip()]
                if not cleaned_vals:
                    continue
                if spec.field_type == FieldType.ENUM:
                    if enum_cache is None:
                        enum_cache = self.list_all_enums()
                    assert spec.enum_name is not None
                    cleaned_vals = spec.validate(cleaned_vals, enum_cache[spec.enum_name])
                norms = [v.casefold() for v in cleaned_vals]
                placeholders = ", ".join("?" for _ in norms)
                where_clauses.append(
                    f"""
                    EXISTS (
                        SELECT 1 FROM record_list_values rlv
                        WHERE rlv.collection = ?
                          AND rlv.record_id = t.id
                          AND rlv.field_name = ?
                          AND rlv.value_norm IN ({placeholders})
                    )
                    """
                )
                params.extend([self.schema.name, spec.name, *norms])

            elif spec.field_type == FieldType.ENUM:
                values = raw_filter if isinstance(raw_filter, (list, tuple)) else [raw_filter]
                cleaned_vals = [str(v).strip() for v in values if str(v).strip()]
                if not cleaned_vals:
                    continue
                if enum_cache is None:
                    enum_cache = self.list_all_enums()
                assert spec.enum_name is not None
                validated = [spec._validate_scalar(v, enum_cache[spec.enum_name]) for v in cleaned_vals]
                placeholders = ", ".join("?" for _ in validated)
                where_clauses.append(f"t.{spec.name} IN ({placeholders})")
                params.extend(validated)

            elif spec.field_type in (FieldType.STR, FieldType.URL):
                needle = str(raw_filter).strip()
                if not needle:
                    continue
                where_clauses.append(f"LOWER(t.{spec.name}) LIKE ? ESCAPE '\\'")
                params.append(f"%{_escape_like(needle.casefold())}%")

            elif spec.field_type == FieldType.BOOL:
                if not isinstance(raw_filter, bool):
                    raise DatabaseError(f'Filter for "{spec.label}" must be true or false.')
                where_clauses.append(f"t.{spec.name} = ?")
                params.append(1 if raw_filter else 0)

            elif spec.field_type in (FieldType.INT, FieldType.FLOAT):
                is_int = spec.field_type == FieldType.INT
                if isinstance(raw_filter, NumericFilter):
                    nf = raw_filter
                elif isinstance(raw_filter, (int, float)) and not isinstance(raw_filter, bool):
                    nf = NumericFilter(op="=", value=int(raw_filter) if is_int else float(raw_filter))
                elif isinstance(raw_filter, str):
                    nf = parse_numeric_filter(raw_filter, is_int=is_int)
                else:
                    raise DatabaseError(f'Invalid numeric filter for "{spec.label}".')

                if nf.op == "range":
                    where_clauses.append(f"t.{spec.name} BETWEEN ? AND ?")
                    params.extend([nf.value, nf.upper])
                else:
                    where_clauses.append(f"t.{spec.name} {nf.op} ?")
                    params.append(nf.value)

        sql = f"SELECT t.* FROM {self._table} t"
        if where_clauses:
            sql += " WHERE " + " AND ".join(where_clauses)

        if sort_by is not None:
            sortable_lookup = {f.name.casefold(): f for f in self.schema.sortable_fields}
            sort_spec = sortable_lookup.get(sort_by.strip().casefold())
            if sort_spec is None:
                valid = ", ".join(f.name for f in self.schema.sortable_fields) or "none"
                raise DatabaseError(
                    f'Cannot sort by "{sort_by}". Sortable fields: {valid}.'
                )
            direction = "DESC" if sort_desc else "ASC"
            if sort_spec.field_type in (FieldType.STR, FieldType.ENUM, FieldType.URL):
                sql += f" ORDER BY LOWER(t.{sort_spec.name}) {direction} NULLS LAST, t.key_norm ASC"
            else:
                sql += f" ORDER BY t.{sort_spec.name} {direction} NULLS LAST, t.key_norm ASC"
        else:
            sql += " ORDER BY t.key_norm ASC"

        rows = self._conn.execute(sql, params).fetchall()
        return self._hydrate_records(rows)

    def get_distinct_field_values(self, field_name: str) -> list[str]:
        if field_name not in self.schema.field_map:
            raise DatabaseError(f'Unknown field "{field_name}".')
        spec = self.schema.field_map[field_name]
        if spec.field_type == FieldType.ENUM:
            assert spec.enum_name is not None
            return self.list_enum_values(spec.enum_name)
        if spec.mode == FieldMode.REPEATED:
            rows = self._conn.execute(
                """
                SELECT DISTINCT value FROM record_list_values
                WHERE collection = ? AND field_name = ?
                ORDER BY value_norm ASC
                """,
                (self.schema.name, spec.name),
            ).fetchall()
            return [r["value"] for r in rows]
        rows = self._conn.execute(
            f"""
            SELECT DISTINCT {spec.name} FROM {self._table}
            WHERE {spec.name} IS NOT NULL
            ORDER BY LOWER({spec.name}) ASC
            """
        ).fetchall()
        return [str(r[0]) for r in rows]


class AsyncCollectionStore:
    """Async lock wrapper around SQLiteCollectionStore for Discord commands."""

    def __init__(self, store: SQLiteCollectionStore):
        self._store = store
        self._lock = asyncio.Lock()

    @property
    def schema(self) -> CollectionSchema:
        return self._store.schema

    def close(self) -> None:
        self._store.close()

    async def add_record(self, fields: dict[str, typing.Any]) -> Record:
        async with self._lock:
            return self._store.add_record(fields)

    async def get_record(self, key_value: str) -> Record | None:
        async with self._lock:
            return self._store.get_record(key_value)

    async def update_record(
        self,
        key_value: str,
        updates: dict[str, typing.Any] | None = None,
        repeated_ops: dict[str, tuple[str, list[str], list[str]]] | None = None,
    ) -> Record:
        async with self._lock:
            return self._store.update_record(key_value, updates=updates, repeated_ops=repeated_ops)

    async def remove_record(self, key_value: str) -> Record:
        async with self._lock:
            return self._store.remove_record(key_value)

    async def query(
        self,
        filters: dict[str, typing.Any] | None = None,
        sort_by: str | None = None,
        sort_desc: bool = False,
    ) -> list[Record]:
        async with self._lock:
            return self._store.query(filters=filters, sort_by=sort_by, sort_desc=sort_desc)

    async def list_enum_values(self, enum_name: str) -> list[str]:
        async with self._lock:
            return self._store.list_enum_values(enum_name)

    async def list_all_enums(self) -> dict[str, list[str]]:
        async with self._lock:
            return self._store.list_all_enums()

    async def add_enum_value(self, enum_name: str, value: str) -> str:
        async with self._lock:
            return self._store.add_enum_value(enum_name, value)

    async def remove_enum_value(self, enum_name: str, value: str) -> tuple[str, int]:
        async with self._lock:
            return self._store.remove_enum_value(enum_name, value)

    async def rename_enum_value(
        self, enum_name: str, old_value: str, new_value: str
    ) -> tuple[str, str, int]:
        async with self._lock:
            return self._store.rename_enum_value(enum_name, old_value, new_value)

    async def get_distinct_field_values(self, field_name: str) -> list[str]:
        async with self._lock:
            return self._store.get_distinct_field_values(field_name)
