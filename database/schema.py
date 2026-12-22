from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math
import re
import typing


class DatabaseError(Exception):
    """User-facing error raised for validation, lookup, or storage issues."""


class FieldType(str, Enum):
    STR = "str"
    INT = "int"
    FLOAT = "float"
    BOOL = "bool"
    URL = "url"
    ENUM = "enum"


class FieldMode(str, Enum):
    REQUIRED = "required"
    OPTIONAL = "optional"
    REPEATED = "repeated"


CLEAR_SENTINELS = frozenset({"clear", "-"})

_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_COMMAND_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_RESERVED_FIELD_NAMES = frozenset({
    "id",
    "key_norm",
    "sort_by",
    "sort_order",
    "ephemeral",
    "count",
    "clear_fields",
})

_NUMERIC_OP_RE = re.compile(r"^\s*(<=|>=|!=|=|<|>)\s*(-?\d+(?:\.\d+)?)\s*$")
_NUMERIC_RANGE_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)\s*$")
_NUMERIC_EXACT_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*$")


def is_clear_sentinel(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.strip().casefold() in CLEAR_SENTINELS


def parse_discord_list(raw: str, separator: str = ",") -> list[str]:
    """Parse a separator-delimited list, stripping whitespace and dropping empties/dupes."""
    seen: set[str] = set()
    result: list[str] = []
    for part in raw.split(separator):
        cleaned = part.strip()
        if not cleaned:
            continue
        norm = cleaned.casefold()
        if norm not in seen:
            seen.add(norm)
            result.append(cleaned)
    return result


def parse_incremental_list(raw: str, separator: str = ",") -> tuple[str, list[str], list[str]]:
    """Parse a repeated-field update string.

    Returns a tuple of ``(mode, additions_or_values, removals)`` where ``mode`` is:
    - ``"clear"`` when the input is ``"clear"`` or ``"-"``
    - ``"incremental"`` when every token starts with ``+`` or ``-``
    - ``"replace"`` when no token starts with ``+`` or ``-``
    """
    if is_clear_sentinel(raw):
        return "clear", [], []

    tokens = [part.strip() for part in raw.split(separator) if part.strip()]
    if not tokens:
        return "clear", [], []

    prefixed = [t[0] in ("+", "-") for t in tokens]
    if all(prefixed):
        additions: list[str] = []
        removals: list[str] = []
        for token in tokens:
            prefix = token[0]
            value = token[1:].strip()
            if not value:
                raise DatabaseError(
                    f'Invalid list modifier "{token}". Expected "+value" or "-value".'
                )
            if prefix == "+":
                additions.append(value)
            else:
                removals.append(value)
        return "incremental", additions, removals

    if any(prefixed):
        raise DatabaseError(
            'Do not mix "+value"/"-value" modifiers with plain values in the same update. '
            'Either prefix every item with "+"/"-" to edit incrementally, or omit prefixes to replace the list.'
        )

    return "replace", parse_discord_list(raw, separator=separator), []


@dataclass(frozen=True)
class NumericFilter:
    """Parsed numeric query filter supporting exact, comparison, and inclusive range matching."""

    op: str  # "=", "!=", "<", "<=", ">", ">=", "range"
    value: int | float
    upper: int | float | None = None

    def describe(self) -> str:
        if self.op == "range":
            return f"{self.value}-{self.upper}"
        if self.op == "=":
            return f"{self.value}"
        return f"{self.op}{self.value}"


def _parse_number(text: str, is_int: bool) -> int | float:
    if is_int:
        if "." in text:
            raise DatabaseError(f'Expected a whole number, got "{text}".')
        return int(text)
    val = float(text)
    if not math.isfinite(val):
        raise DatabaseError(f'Invalid number "{text}".')
    return val


def parse_numeric_filter(raw: str, is_int: bool) -> NumericFilter:
    """Parse a compact numeric filter string such as '8', '>=8', '<=30', or '2-4'."""
    text = raw.strip()
    if not text:
        raise DatabaseError("Numeric filter cannot be empty.")

    match = _NUMERIC_OP_RE.match(text)
    if match:
        op, num_str = match.groups()
        return NumericFilter(op=op, value=_parse_number(num_str, is_int))

    match = _NUMERIC_RANGE_RE.match(text)
    if match:
        low_str, high_str = match.groups()
        low = _parse_number(low_str, is_int)
        high = _parse_number(high_str, is_int)
        if low > high:
            raise DatabaseError(f'Invalid range "{text}": lower bound {low} is greater than upper bound {high}.')
        return NumericFilter(op="range", value=low, upper=high)

    match = _NUMERIC_EXACT_RE.match(text)
    if match:
        return NumericFilter(op="=", value=_parse_number(match.group(1), is_int))

    raise DatabaseError(
        f'Invalid numeric filter "{raw}". Accepted formats: exact (8), comparison (>=8, <=5, >7, <10, !=3), or range (2-4).'
    )


@dataclass(frozen=True)
class FieldSpec:
    name: str
    field_type: FieldType
    mode: FieldMode
    description: str
    enum_name: str | None = None
    default_enum_values: tuple[str, ...] = ()
    display_name: str | None = None
    queryable: bool = True
    sortable: bool = False
    min_value: int | float | None = None
    max_value: int | float | None = None

    def __post_init__(self) -> None:
        if not _IDENTIFIER_RE.match(self.name):
            raise ValueError(
                f'Field name "{self.name}" must be lowercase snake_case starting with a letter.'
            )
        if self.name in _RESERVED_FIELD_NAMES:
            raise ValueError(f'Field name "{self.name}" is reserved.')
        if self.field_type == FieldType.ENUM:
            if not self.enum_name or not _IDENTIFIER_RE.match(self.enum_name):
                raise ValueError(
                    f'Enum field "{self.name}" must specify a valid snake_case enum_name.'
                )
        else:
            if self.enum_name is not None:
                raise ValueError(
                    f'Field "{self.name}" specifies enum_name="{self.enum_name}" but its type is {self.field_type.value}.'
                )
            if self.default_enum_values:
                raise ValueError(
                    f'Field "{self.name}" specifies default_enum_values but is not an enum field.'
                )
        if self.sortable and self.mode == FieldMode.REPEATED:
            raise ValueError(f'Repeated field "{self.name}" cannot be sortable.')
        if (self.min_value is not None or self.max_value is not None) and self.field_type not in (
            FieldType.INT,
            FieldType.FLOAT,
        ):
            raise ValueError(
                f'Field "{self.name}" sets min_value/max_value but is not INT or FLOAT.'
            )
        if (
            self.min_value is not None
            and self.max_value is not None
            and self.min_value > self.max_value
        ):
            raise ValueError(f'Field "{self.name}" has min_value > max_value.')

    @property
    def label(self) -> str:
        return self.display_name or self.name.replace("_", " ").title()

    @property
    def sql_type(self) -> str:
        if self.field_type in (FieldType.INT, FieldType.BOOL):
            return "INTEGER"
        if self.field_type == FieldType.FLOAT:
            return "REAL"
        return "TEXT"

    def validate(self, value: typing.Any, enum_values: list[str] | None = None) -> typing.Any:
        """Validate and normalize a field value, raising DatabaseError on failure."""
        if value is None:
            if self.mode == FieldMode.OPTIONAL:
                return None
            if self.mode == FieldMode.REPEATED:
                return []
            raise DatabaseError(f'Field "{self.label}" is required.')

        if self.mode == FieldMode.REPEATED:
            if not isinstance(value, (list, tuple)):
                raise DatabaseError(f'Field "{self.label}" must be a list of values.')
            seen: set[typing.Any] = set()
            cleaned_list: list[typing.Any] = []
            for item in value:
                cleaned = self._validate_scalar(item, enum_values)
                dedupe_key = cleaned.casefold() if isinstance(cleaned, str) else cleaned
                if dedupe_key not in seen:
                    seen.add(dedupe_key)
                    cleaned_list.append(cleaned)
            return cleaned_list

        return self._validate_scalar(value, enum_values)

    def _validate_scalar(self, value: typing.Any, enum_values: list[str] | None) -> typing.Any:
        if self.field_type == FieldType.INT:
            if isinstance(value, bool) or not isinstance(value, int):
                raise DatabaseError(f'Field "{self.label}" must be an integer, got {value!r}.')
            self._check_bounds(value)
            return value

        if self.field_type == FieldType.FLOAT:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise DatabaseError(f'Field "{self.label}" must be a number, got {value!r}.')
            fval = float(value)
            if not math.isfinite(fval):
                raise DatabaseError(f'Field "{self.label}" must be a finite number.')
            self._check_bounds(fval)
            return fval

        if self.field_type == FieldType.BOOL:
            if not isinstance(value, bool):
                raise DatabaseError(f'Field "{self.label}" must be true or false, got {value!r}.')
            return value

        if self.field_type == FieldType.STR:
            if not isinstance(value, str):
                raise DatabaseError(f'Field "{self.label}" must be text.')
            cleaned = value.strip()
            if not cleaned:
                raise DatabaseError(f'Field "{self.label}" cannot be empty.')
            return cleaned

        if self.field_type == FieldType.URL:
            if not isinstance(value, str):
                raise DatabaseError(f'Field "{self.label}" must be a URL string.')
            cleaned = value.strip()
            if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
                raise DatabaseError(
                    f'Field "{self.label}" must start with "http://" or "https://".'
                )
            return cleaned

        if self.field_type == FieldType.ENUM:
            if not isinstance(value, str):
                raise DatabaseError(f'Field "{self.label}" must be a string.')
            if enum_values is None:
                raise DatabaseError(f'Unknown enum "{self.enum_name}" for field "{self.label}".')
            cleaned = value.strip()
            lookup = {ev.casefold(): ev for ev in enum_values}
            canonical = lookup.get(cleaned.casefold())
            if canonical is None:
                if enum_values:
                    preview = ", ".join(f'"{v}"' for v in enum_values[:15])
                    if len(enum_values) > 15:
                        preview += f", ... ({len(enum_values)} total)"
                    raise DatabaseError(
                        f'Invalid value "{cleaned}" for "{self.label}". '
                        f'Valid values: {preview}. Use `enum add` to register a new value.'
                    )
                raise DatabaseError(
                    f'Invalid value "{cleaned}" for "{self.label}" (enum "{self.enum_name}" currently has no values). '
                    f'Use `enum add` first.'
                )
            return canonical

        raise DatabaseError(f'Unsupported field type "{self.field_type}".')

    def _check_bounds(self, value: int | float) -> None:
        if self.min_value is not None and value < self.min_value:
            raise DatabaseError(f'Field "{self.label}" must be at least {self.min_value}.')
        if self.max_value is not None and value > self.max_value:
            raise DatabaseError(f'Field "{self.label}" must be at most {self.max_value}.')


@dataclass(frozen=True)
class CollectionSchema:
    name: str
    command_name: str
    singular_name: str
    plural_name: str
    description: str
    key_field: str
    fields: tuple[FieldSpec, ...]
    title_url_field: str | None = None
    embed_color: int = 0x5865F2

    _field_map: dict[str, FieldSpec] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not _IDENTIFIER_RE.match(self.name):
            raise ValueError(
                f'Collection name "{self.name}" must be lowercase snake_case starting with a letter.'
            )
        if not _COMMAND_NAME_RE.match(self.command_name):
            raise ValueError(
                f'Command name "{self.command_name}" must be 1-32 lowercase alphanumeric/hyphen/underscore chars.'
            )
        field_map: dict[str, FieldSpec] = {}
        for spec in self.fields:
            if spec.name in field_map:
                raise ValueError(f'Duplicate field name "{spec.name}" in collection "{self.name}".')
            field_map[spec.name] = spec

        if self.key_field not in field_map:
            raise ValueError(f'key_field "{self.key_field}" not found in fields of "{self.name}".')
        key_spec = field_map[self.key_field]
        if key_spec.field_type != FieldType.STR or key_spec.mode != FieldMode.REQUIRED:
            raise ValueError(
                f'key_field "{self.key_field}" must be a REQUIRED STR field.'
            )

        if self.title_url_field is not None:
            if self.title_url_field not in field_map:
                raise ValueError(
                    f'title_url_field "{self.title_url_field}" not found in fields of "{self.name}".'
                )
            if field_map[self.title_url_field].field_type != FieldType.URL:
                raise ValueError(
                    f'title_url_field "{self.title_url_field}" must have FieldType.URL.'
                )

        object.__setattr__(self, "_field_map", field_map)

    @property
    def field_map(self) -> dict[str, FieldSpec]:
        return self._field_map

    @property
    def scalar_fields(self) -> tuple[FieldSpec, ...]:
        return tuple(f for f in self.fields if f.mode != FieldMode.REPEATED)

    @property
    def repeated_fields(self) -> tuple[FieldSpec, ...]:
        return tuple(f for f in self.fields if f.mode == FieldMode.REPEATED)

    @property
    def enum_fields(self) -> tuple[FieldSpec, ...]:
        return tuple(f for f in self.fields if f.field_type == FieldType.ENUM)

    @property
    def queryable_fields(self) -> tuple[FieldSpec, ...]:
        return tuple(f for f in self.fields if f.queryable)

    @property
    def sortable_fields(self) -> tuple[FieldSpec, ...]:
        return tuple(f for f in self.fields if f.sortable)

    @property
    def clearable_fields(self) -> tuple[FieldSpec, ...]:
        return tuple(
            f for f in self.fields if f.mode in (FieldMode.OPTIONAL, FieldMode.REPEATED)
        )

    @property
    def has_enums(self) -> bool:
        return bool(self.enum_fields)

    @property
    def enum_names(self) -> tuple[str, ...]:
        seen: list[str] = []
        for spec in self.enum_fields:
            assert spec.enum_name is not None
            if spec.enum_name not in seen:
                seen.append(spec.enum_name)
        return tuple(seen)

    def default_enum_values_by_name(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {name: [] for name in self.enum_names}
        for spec in self.enum_fields:
            assert spec.enum_name is not None
            existing = {v.casefold() for v in result[spec.enum_name]}
            for val in spec.default_enum_values:
                cleaned = val.strip()
                if cleaned and cleaned.casefold() not in existing:
                    result[spec.enum_name].append(cleaned)
                    existing.add(cleaned.casefold())
        return result

    def fields_using_enum(self, enum_name: str) -> tuple[FieldSpec, ...]:
        return tuple(f for f in self.enum_fields if f.enum_name == enum_name)

    def normalize_key(self, key_value: str) -> str:
        return key_value.strip().casefold()
