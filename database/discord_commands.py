from __future__ import annotations

import inspect
import logging
import random
import typing

import discord
from discord import app_commands

from .autocomplete import AUTOCOMPLETE_LIMIT, CHOICE_MAX_LENGTH, rank_list, rank_single
from .schema import (
    CollectionSchema,
    DatabaseError,
    FieldMode,
    FieldSpec,
    FieldType,
    is_clear_sentinel,
    parse_discord_list,
    parse_incremental_list,
    parse_numeric_filter,
)
from .store import AsyncCollectionStore, Record

MAX_DESCRIPTION_LEN = 100
DEFAULT_PAGE_SIZE = 5


def _fit_description(base: str, suffix: str = "") -> str:
    """Fit ``base + suffix`` within Discord's 100-character option description limit."""
    base = base.strip()
    if len(base) + len(suffix) <= MAX_DESCRIPTION_LEN:
        return f"{base}{suffix}"
    allowed_base = MAX_DESCRIPTION_LEN - len(suffix) - 3
    if allowed_base <= 0:
        return suffix[:MAX_DESCRIPTION_LEN]
    return f"{base[:allowed_base].rstrip()}...{suffix}"


def _to_choices(values: list[str]) -> list[app_commands.Choice[str]]:
    choices: list[app_commands.Choice[str]] = []
    for val in values[:AUTOCOMPLETE_LIMIT]:
        clipped = val[:CHOICE_MAX_LENGTH]
        choices.append(app_commands.Choice(name=clipped, value=clipped))
    return choices


def _format_field_value(spec: FieldSpec, value: typing.Any) -> str:
    if value is None:
        return "—"
    if spec.mode == FieldMode.REPEATED:
        if not value:
            return "None"
        return ", ".join(str(v) for v in value)
    if spec.field_type == FieldType.BOOL:
        return "Yes" if value else "No"
    if spec.field_type == FieldType.FLOAT:
        return f"{value:g}"
    return str(value)


def format_record_embed(
    schema: CollectionSchema,
    record: Record,
    header: str | None = None,
) -> discord.Embed:
    """Format a single record into a clean Discord Embed."""
    title = str(record.fields[schema.key_field])
    url = (
        record.fields.get(schema.title_url_field)
        if schema.title_url_field is not None
        else None
    )

    embed = discord.Embed(
        title=title[:256],
        url=url,
        description=header,
        color=schema.embed_color,
    )

    for spec in schema.fields:
        if spec.name == schema.key_field:
            continue
        if spec.name == schema.title_url_field and url is not None:
            continue
        val = record.fields.get(spec.name)
        if val is None or (spec.mode == FieldMode.REPEATED and not val):
            continue

        formatted = _format_field_value(spec, val)
        if len(formatted) > 1024:
            formatted = formatted[:1021] + "..."
        inline = spec.mode != FieldMode.REPEATED and spec.field_type not in (
            FieldType.STR,
            FieldType.URL,
        )
        embed.add_field(name=spec.label, value=formatted, inline=inline)

    return embed


def _format_record_summary_value(schema: CollectionSchema, record: Record) -> str:
    """Format a compact multi-line summary of non-key fields for list embeds."""
    parts: list[str] = []
    url = (
        record.fields.get(schema.title_url_field)
        if schema.title_url_field is not None
        else None
    )
    if url:
        parts.append(f"[Link]({url})")

    for spec in schema.fields:
        if spec.name == schema.key_field or spec.name == schema.title_url_field:
            continue
        val = record.fields.get(spec.name)
        if val is None or (spec.mode == FieldMode.REPEATED and not val):
            continue
        parts.append(f"**{spec.label}:** {_format_field_value(spec, val)}")

    text = "\n".join(parts) if parts else "*(no additional details)*"
    if len(text) > 1024:
        text = text[:1021] + "..."
    return text


def format_records_page_embed(
    schema: CollectionSchema,
    records: list[Record],
    page: int,
    page_size: int,
    filter_summary: str | None = None,
    title_override: str | None = None,
) -> discord.Embed:
    """Format one page of query/random results into a Discord Embed."""
    total = len(records)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))

    start = page * page_size
    page_records = records[start : start + page_size]

    title = title_override or f"{schema.plural_name.title()} ({total} match{'es' if total != 1 else ''})"
    embed = discord.Embed(
        title=title[:256],
        description=filter_summary,
        color=schema.embed_color,
    )

    if not page_records:
        embed.add_field(
            name="No matches",
            value=f"No {schema.plural_name} matched your query.",
            inline=False,
        )
    else:
        for record in page_records:
            name = str(record.fields[schema.key_field])[:256]
            embed.add_field(
                name=name,
                value=_format_record_summary_value(schema, record),
                inline=False,
            )

    if total_pages > 1:
        embed.set_footer(text=f"Page {page + 1} of {total_pages} • Showing {start + 1}–{start + len(page_records)} of {total}")

    return embed


class PaginatedQueryView(discord.ui.View):
    def __init__(
        self,
        schema: CollectionSchema,
        records: list[Record],
        filter_summary: str | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
    ):
        super().__init__(timeout=300)
        self.schema = schema
        self.records = records
        self.filter_summary = filter_summary
        self.page_size = page_size
        self.page = 0
        self.total_pages = max(1, (len(records) + page_size - 1) // page_size)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1
        self.page_indicator.label = f"Page {self.page + 1}/{self.total_pages}"

    def build_embed(self) -> discord.Embed:
        return format_records_page_embed(
            self.schema,
            self.records,
            page=self.page,
            page_size=self.page_size,
            filter_summary=self.filter_summary,
        )

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = max(0, self.page - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Page 1/1", style=discord.ButtonStyle.secondary, disabled=True)
    async def page_indicator(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = min(self.total_pages - 1, self.page + 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)


class RandomResultView(discord.ui.View):
    def __init__(
        self,
        schema: CollectionSchema,
        pool: list[Record],
        count: int,
        filter_summary: str | None = None,
    ):
        super().__init__(timeout=300)
        self.schema = schema
        self.pool = pool
        self.count = max(1, min(count, len(pool)))
        self.filter_summary = filter_summary
        self.current_sample = random.sample(self.pool, self.count)
        self.reroll_button.disabled = len(self.pool) <= self.count

    def build_embed(self) -> discord.Embed:
        if self.count == 1:
            header = f"Picked 1 random {self.schema.singular_name} out of {len(self.pool)} match{'es' if len(self.pool) != 1 else ''}."
            if self.filter_summary:
                header = f"{header}\n{self.filter_summary}"
            return format_record_embed(self.schema, self.current_sample[0], header=header)

        return format_records_page_embed(
            self.schema,
            self.current_sample,
            page=0,
            page_size=self.count,
            filter_summary=self.filter_summary,
            title_override=f"Random {self.schema.plural_name.title()} ({self.count} of {len(self.pool)} matches)",
        )

    @discord.ui.button(label="🎲 Reroll", style=discord.ButtonStyle.primary)
    async def reroll_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.current_sample = random.sample(self.pool, self.count)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)


# ------------------------------------------------------------------
# Dynamic slash-command signature helpers
# ------------------------------------------------------------------

def _annotation_for_value_param(spec: FieldSpec, required: bool) -> typing.Any:
    if spec.mode == FieldMode.REPEATED:
        base: typing.Any = str
    elif spec.field_type == FieldType.INT:
        base = int
    elif spec.field_type == FieldType.FLOAT:
        base = float
    elif spec.field_type == FieldType.BOOL:
        base = bool
    else:
        base = str
    return base if required else typing.Optional[base]


def _annotation_for_query_param(spec: FieldSpec) -> typing.Any:
    if spec.field_type == FieldType.BOOL and spec.mode != FieldMode.REPEATED:
        return typing.Optional[bool]
    return typing.Optional[str]


def _make_single_autocomplete(store: AsyncCollectionStore, field_name: str, include_clear: bool = False):
    async def autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            values = await store.get_distinct_field_values(field_name)
            if include_clear:
                values = [*values, "clear"]
            return _to_choices(rank_single(values, current))
        except Exception:
            logging.exception("Autocomplete failed for %s.%s", store.schema.name, field_name)
            return []

    return autocomplete


def _make_list_autocomplete(store: AsyncCollectionStore, field_name: str, allow_prefix: bool = False):
    async def autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            values = await store.get_distinct_field_values(field_name)
            return _to_choices(rank_list(values, current, allow_prefix=allow_prefix))
        except Exception:
            logging.exception("List autocomplete failed for %s.%s", store.schema.name, field_name)
            return []

    return autocomplete


def _make_static_autocomplete(candidates: list[str], is_list: bool = False):
    async def autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            ranked = rank_list(candidates, current) if is_list else rank_single(candidates, current)
            return _to_choices(ranked)
        except Exception:
            logging.exception("Static autocomplete failed")
            return []

    return autocomplete


def _attach_signature_and_metadata(
    callback: typing.Callable[..., typing.Any],
    params: list[inspect.Parameter],
    descriptions: dict[str, str],
    autocompletes: dict[str, typing.Callable[..., typing.Any]],
) -> typing.Callable[..., typing.Any]:
    callback.__signature__ = inspect.Signature(params)
    if descriptions:
        callback = app_commands.describe(**descriptions)(callback)
    if autocompletes:
        callback = app_commands.autocomplete(**autocompletes)(callback)
    return callback


def _parse_query_kwargs(
    schema: CollectionSchema, kwargs: dict[str, typing.Any]
) -> tuple[dict[str, typing.Any], str | None]:
    filters: dict[str, typing.Any] = {}
    summary_parts: list[str] = []

    for spec in schema.queryable_fields:
        raw = kwargs.get(spec.name)
        if raw is None:
            continue

        if spec.mode == FieldMode.REPEATED or spec.field_type == FieldType.ENUM:
            items = parse_discord_list(str(raw))
            if not items:
                continue
            filters[spec.name] = items
            summary_parts.append(f"**{spec.label}:** {', '.join(items)}")
        elif spec.field_type in (FieldType.INT, FieldType.FLOAT):
            nf = parse_numeric_filter(str(raw), is_int=(spec.field_type == FieldType.INT))
            filters[spec.name] = nf
            summary_parts.append(f"**{spec.label}:** `{nf.describe()}`")
        elif spec.field_type == FieldType.BOOL:
            filters[spec.name] = bool(raw)
            summary_parts.append(f"**{spec.label}:** {'Yes' if raw else 'No'}")
        else:
            cleaned = str(raw).strip()
            if not cleaned:
                continue
            filters[spec.name] = cleaned
            summary_parts.append(f"**{spec.label}:** contains \"{cleaned}\"")

    summary = "Filters: " + " • ".join(summary_parts) if summary_parts else None
    return filters, summary


def _build_add_command(store: AsyncCollectionStore) -> app_commands.Command:
    schema = store.schema
    ordered_fields = [
        *[f for f in schema.fields if f.mode == FieldMode.REQUIRED],
        *[f for f in schema.fields if f.mode != FieldMode.REQUIRED],
    ]

    params = [
        inspect.Parameter(
            "interaction",
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            annotation=discord.Interaction,
        )
    ]
    descriptions: dict[str, str] = {}
    autocompletes: dict[str, typing.Callable[..., typing.Any]] = {}

    for spec in ordered_fields:
        is_req = spec.mode == FieldMode.REQUIRED
        params.append(
            inspect.Parameter(
                spec.name,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=inspect.Parameter.empty if is_req else None,
                annotation=_annotation_for_value_param(spec, required=is_req),
            )
        )
        if spec.mode == FieldMode.REPEATED:
            descriptions[spec.name] = _fit_description(spec.description, " (comma-separated)")
            autocompletes[spec.name] = _make_list_autocomplete(store, spec.name)
        else:
            descriptions[spec.name] = _fit_description(spec.description)
            if spec.field_type == FieldType.ENUM:
                autocompletes[spec.name] = _make_single_autocomplete(store, spec.name)

    async def add_callback(interaction: discord.Interaction, **kwargs: typing.Any) -> None:
        try:
            fields_payload: dict[str, typing.Any] = {}
            for spec in schema.fields:
                raw = kwargs.get(spec.name)
                if spec.mode == FieldMode.REPEATED:
                    fields_payload[spec.name] = (
                        parse_discord_list(str(raw)) if raw is not None else []
                    )
                else:
                    fields_payload[spec.name] = raw

            record = await store.add_record(fields_payload)
            embed = format_record_embed(
                schema,
                record,
                header=f"Added new {schema.singular_name}!",
            )
            await interaction.response.send_message(embed=embed)
        except DatabaseError as err:
            await interaction.response.send_message(f"Error: {err}", ephemeral=True)

    add_callback = _attach_signature_and_metadata(
        add_callback, params, descriptions, autocompletes
    )
    return app_commands.Command(
        name="add",
        description=_fit_description(f"Add a new {schema.singular_name}."),
        callback=add_callback,
    )


def _build_update_command(store: AsyncCollectionStore) -> app_commands.Command:
    schema = store.schema
    key_name = schema.key_field
    new_key_param = f"new_{key_name}"

    params = [
        inspect.Parameter(
            "interaction",
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            annotation=discord.Interaction,
        ),
        inspect.Parameter(
            key_name,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            annotation=str,
        ),
        inspect.Parameter(
            new_key_param,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            default=None,
            annotation=typing.Optional[str],
        ),
    ]
    descriptions: dict[str, str] = {
        key_name: _fit_description(f"Existing {schema.singular_name} to update."),
        new_key_param: _fit_description(f"Rename the {schema.singular_name}."),
    }
    autocompletes: dict[str, typing.Callable[..., typing.Any]] = {
        key_name: _make_single_autocomplete(store, key_name),
    }

    for spec in schema.fields:
        if spec.name == key_name:
            continue
        params.append(
            inspect.Parameter(
                spec.name,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=None,
                annotation=_annotation_for_value_param(spec, required=False),
            )
        )
        if spec.mode == FieldMode.REPEATED:
            descriptions[spec.name] = _fit_description(
                spec.description,
                " (comma list; +val/-val to add/remove, 'clear' to empty)",
            )
            autocompletes[spec.name] = _make_list_autocomplete(
                store, spec.name, allow_prefix=True
            )
        elif spec.mode == FieldMode.OPTIONAL and spec.field_type in (
            FieldType.STR,
            FieldType.URL,
            FieldType.ENUM,
        ):
            descriptions[spec.name] = _fit_description(
                spec.description, " ('clear' or '-' to unset)"
            )
            if spec.field_type == FieldType.ENUM:
                autocompletes[spec.name] = _make_single_autocomplete(
                    store, spec.name, include_clear=True
                )
        else:
            descriptions[spec.name] = _fit_description(spec.description)
            if spec.field_type == FieldType.ENUM:
                autocompletes[spec.name] = _make_single_autocomplete(store, spec.name)

    clearable_names = [f.name for f in schema.clearable_fields]
    if clearable_names:
        params.append(
            inspect.Parameter(
                "clear_fields",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=None,
                annotation=typing.Optional[str],
            )
        )
        descriptions["clear_fields"] = _fit_description(
            "Comma-separated optional/list field names to clear (e.g. rating, visited)."
        )
        autocompletes["clear_fields"] = _make_static_autocomplete(clearable_names, is_list=True)

    async def update_callback(interaction: discord.Interaction, **kwargs: typing.Any) -> None:
        try:
            target_key = kwargs[key_name]
            updates: dict[str, typing.Any] = {}
            repeated_ops: dict[str, tuple[str, list[str], list[str]]] = {}

            new_key_val = kwargs.get(new_key_param)
            if new_key_val is not None:
                updates[key_name] = new_key_val

            # Apply explicit clear_fields first so other args can still override if specified
            raw_clear = kwargs.get("clear_fields")
            if raw_clear is not None:
                clearable_lookup = {f.name.casefold(): f for f in schema.clearable_fields}
                for token in parse_discord_list(str(raw_clear)):
                    target_spec = clearable_lookup.get(token.casefold())
                    if target_spec is None:
                        valid = ", ".join(clearable_names)
                        raise DatabaseError(
                            f'Field "{token}" cannot be cleared. Clearable fields: {valid}.'
                        )
                    if target_spec.mode == FieldMode.REPEATED:
                        repeated_ops[target_spec.name] = ("clear", [], [])
                    else:
                        updates[target_spec.name] = None

            for spec in schema.fields:
                if spec.name == key_name:
                    continue
                raw = kwargs.get(spec.name)
                if raw is None:
                    continue

                if spec.mode == FieldMode.REPEATED:
                    repeated_ops[spec.name] = parse_incremental_list(str(raw))
                elif (
                    spec.mode == FieldMode.OPTIONAL
                    and isinstance(raw, str)
                    and is_clear_sentinel(raw)
                ):
                    updates[spec.name] = None
                else:
                    updates[spec.name] = raw

            if not updates and not repeated_ops:
                raise DatabaseError("Please specify at least one field to update.")

            record = await store.update_record(
                target_key,
                updates=updates,
                repeated_ops=repeated_ops,
            )
            embed = format_record_embed(
                schema,
                record,
                header=f"Updated {schema.singular_name}!",
            )
            await interaction.response.send_message(embed=embed)
        except DatabaseError as err:
            await interaction.response.send_message(f"Error: {err}", ephemeral=True)

    update_callback = _attach_signature_and_metadata(
        update_callback, params, descriptions, autocompletes
    )
    return app_commands.Command(
        name="update",
        description=_fit_description(f"Update an existing {schema.singular_name}."),
        callback=update_callback,
    )


def _build_remove_command(store: AsyncCollectionStore) -> app_commands.Command:
    schema = store.schema
    key_name = schema.key_field

    params = [
        inspect.Parameter(
            "interaction",
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            annotation=discord.Interaction,
        ),
        inspect.Parameter(
            key_name,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            annotation=str,
        ),
    ]
    descriptions = {key_name: _fit_description(f"Name of the {schema.singular_name} to remove.")}
    autocompletes = {key_name: _make_single_autocomplete(store, key_name)}

    async def remove_callback(interaction: discord.Interaction, **kwargs: typing.Any) -> None:
        try:
            removed = await store.remove_record(kwargs[key_name])
            await interaction.response.send_message(
                f'Removed {schema.singular_name} **"{removed.key(schema)}"**.'
            )
        except DatabaseError as err:
            await interaction.response.send_message(f"Error: {err}", ephemeral=True)

    remove_callback = _attach_signature_and_metadata(
        remove_callback, params, descriptions, autocompletes
    )
    return app_commands.Command(
        name="remove",
        description=_fit_description(f"Remove a {schema.singular_name} from the database."),
        callback=remove_callback,
    )


def _build_view_command(store: AsyncCollectionStore) -> app_commands.Command:
    schema = store.schema
    key_name = schema.key_field

    params = [
        inspect.Parameter(
            "interaction",
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            annotation=discord.Interaction,
        ),
        inspect.Parameter(
            key_name,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            annotation=str,
        ),
        inspect.Parameter(
            "ephemeral",
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            default=False,
            annotation=typing.Optional[bool],
        ),
    ]
    descriptions = {
        key_name: _fit_description(f"Name of the {schema.singular_name} to view."),
        "ephemeral": "Only show the response to you.",
    }
    autocompletes = {key_name: _make_single_autocomplete(store, key_name)}

    async def view_callback(interaction: discord.Interaction, **kwargs: typing.Any) -> None:
        try:
            record = await store.get_record(kwargs[key_name])
            if record is None:
                raise DatabaseError(
                    f'No {schema.singular_name} named "{kwargs[key_name].strip()}" was found.'
                )
            embed = format_record_embed(schema, record)
            await interaction.response.send_message(
                embed=embed, ephemeral=bool(kwargs.get("ephemeral", False))
            )
        except DatabaseError as err:
            await interaction.response.send_message(f"Error: {err}", ephemeral=True)

    view_callback = _attach_signature_and_metadata(
        view_callback, params, descriptions, autocompletes
    )
    return app_commands.Command(
        name="view",
        description=_fit_description(f"View details for a single {schema.singular_name}."),
        callback=view_callback,
    )


def _build_filter_params(
    store: AsyncCollectionStore,
) -> tuple[list[inspect.Parameter], dict[str, str], dict[str, typing.Callable[..., typing.Any]]]:
    params: list[inspect.Parameter] = []
    descriptions: dict[str, str] = {}
    autocompletes: dict[str, typing.Callable[..., typing.Any]] = {}

    for spec in store.schema.queryable_fields:
        params.append(
            inspect.Parameter(
                spec.name,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=None,
                annotation=_annotation_for_query_param(spec),
            )
        )
        if spec.mode == FieldMode.REPEATED or spec.field_type == FieldType.ENUM:
            descriptions[spec.name] = _fit_description(
                spec.description, " (comma-separated, matches any)"
            )
            autocompletes[spec.name] = _make_list_autocomplete(store, spec.name)
        elif spec.field_type in (FieldType.INT, FieldType.FLOAT):
            descriptions[spec.name] = _fit_description(
                spec.description, " (formats: 8, >=8, <=5, >7, <10, !=3, 2-4)"
            )
        elif spec.field_type == FieldType.BOOL:
            descriptions[spec.name] = _fit_description(spec.description)
        else:
            descriptions[spec.name] = _fit_description(spec.description, " (partial match)")
            if spec.name == store.schema.key_field:
                autocompletes[spec.name] = _make_single_autocomplete(store, spec.name)

    return params, descriptions, autocompletes


def _build_query_command(store: AsyncCollectionStore) -> app_commands.Command:
    schema = store.schema
    filter_params, descriptions, autocompletes = _build_filter_params(store)

    params = [
        inspect.Parameter(
            "interaction",
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            annotation=discord.Interaction,
        ),
        *filter_params,
    ]

    sortable_names = [f.name for f in schema.sortable_fields]
    if sortable_names:
        params.append(
            inspect.Parameter(
                "sort_by",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=None,
                annotation=typing.Optional[str],
            )
        )
        params.append(
            inspect.Parameter(
                "sort_order",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default="asc",
                annotation=typing.Optional[typing.Literal["asc", "desc"]],
            )
        )
        descriptions["sort_by"] = _fit_description(
            f"Field to sort by ({', '.join(sortable_names)})."
        )
        descriptions["sort_order"] = "Sort direction: asc (default) or desc."
        autocompletes["sort_by"] = _make_static_autocomplete(sortable_names)

    params.append(
        inspect.Parameter(
            "ephemeral",
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            default=False,
            annotation=typing.Optional[bool],
        )
    )
    descriptions["ephemeral"] = "Only show the response to you."

    async def query_callback(interaction: discord.Interaction, **kwargs: typing.Any) -> None:
        try:
            filters, summary = _parse_query_kwargs(schema, kwargs)
            sort_by = kwargs.get("sort_by")
            sort_desc = str(kwargs.get("sort_order") or "asc").lower() == "desc"
            ephemeral = bool(kwargs.get("ephemeral", False))

            records = await store.query(
                filters=filters,
                sort_by=sort_by,
                sort_desc=sort_desc,
            )

            if len(records) <= DEFAULT_PAGE_SIZE:
                embed = format_records_page_embed(
                    schema,
                    records,
                    page=0,
                    page_size=DEFAULT_PAGE_SIZE,
                    filter_summary=summary,
                )
                await interaction.response.send_message(embed=embed, ephemeral=ephemeral)
            else:
                view = PaginatedQueryView(schema, records, filter_summary=summary)
                await interaction.response.send_message(
                    embed=view.build_embed(), view=view, ephemeral=ephemeral
                )
        except DatabaseError as err:
            await interaction.response.send_message(f"Error: {err}", ephemeral=True)

    query_callback = _attach_signature_and_metadata(
        query_callback, params, descriptions, autocompletes
    )
    return app_commands.Command(
        name="query",
        description=_fit_description(f"Search and filter {schema.plural_name}."),
        callback=query_callback,
    )


def _build_random_command(store: AsyncCollectionStore) -> app_commands.Command:
    schema = store.schema
    filter_params, descriptions, autocompletes = _build_filter_params(store)

    params = [
        inspect.Parameter(
            "interaction",
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            annotation=discord.Interaction,
        ),
        *filter_params,
        inspect.Parameter(
            "count",
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            default=1,
            annotation=typing.Optional[app_commands.Range[int, 1, 10]],
        ),
        inspect.Parameter(
            "ephemeral",
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            default=False,
            annotation=typing.Optional[bool],
        ),
    ]
    descriptions["count"] = _fit_description(
        f"Number of random {schema.plural_name} to pick (1-10, default 1)."
    )
    descriptions["ephemeral"] = "Only show the response to you."

    async def random_callback(interaction: discord.Interaction, **kwargs: typing.Any) -> None:
        try:
            filters, summary = _parse_query_kwargs(schema, kwargs)
            count = int(kwargs.get("count") or 1)
            ephemeral = bool(kwargs.get("ephemeral", False))

            records = await store.query(filters=filters)
            if not records:
                embed = format_records_page_embed(
                    schema,
                    [],
                    page=0,
                    page_size=1,
                    filter_summary=summary,
                    title_override=f"Random {schema.singular_name.title()}",
                )
                await interaction.response.send_message(embed=embed, ephemeral=ephemeral)
                return

            view = RandomResultView(schema, records, count=count, filter_summary=summary)
            await interaction.response.send_message(
                embed=view.build_embed(), view=view, ephemeral=ephemeral
            )
        except DatabaseError as err:
            await interaction.response.send_message(f"Error: {err}", ephemeral=True)

    random_callback = _attach_signature_and_metadata(
        random_callback, params, descriptions, autocompletes
    )
    return app_commands.Command(
        name="random",
        description=_fit_description(f"Pick random {schema.plural_name} matching optional filters."),
        callback=random_callback,
    )


def _build_enum_subgroup(store: AsyncCollectionStore) -> app_commands.Group:
    schema = store.schema
    enum_names = list(schema.enum_names)

    enum_group = app_commands.Group(
        name="enum",
        description=_fit_description(f"Manage allowed enum values for {schema.plural_name}."),
    )

    async def enum_name_ac(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            return _to_choices(rank_single(enum_names, current))
        except Exception:
            logging.exception("Enum name autocomplete failed for %s", schema.name)
            return []

    async def enum_value_ac(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            enum_name = getattr(interaction.namespace, "enum_name", None)
            if not enum_name:
                return [app_commands.Choice(name="Select enum_name first", value="")]
            values = await store.list_enum_values(str(enum_name))
            return _to_choices(rank_single(values, current))
        except DatabaseError:
            return []
        except Exception:
            logging.exception("Enum value autocomplete failed for %s", schema.name)
            return []

    @enum_group.command(name="add", description="Add an allowed value to an enum.")
    @app_commands.describe(
        enum_name="Enum to add a value to.",
        value="New allowed value to add.",
    )
    @app_commands.autocomplete(enum_name=enum_name_ac)
    async def enum_add(interaction: discord.Interaction, enum_name: str, value: str) -> None:
        try:
            added = await store.add_enum_value(enum_name, value)
            await interaction.response.send_message(
                f'Added **"{added}"** to enum **{enum_name}**.'
            )
        except DatabaseError as err:
            await interaction.response.send_message(f"Error: {err}", ephemeral=True)

    @enum_group.command(name="remove", description="Remove a value from an enum.")
    @app_commands.describe(
        enum_name="Enum to remove a value from.",
        value="Existing value to remove.",
    )
    @app_commands.autocomplete(enum_name=enum_name_ac, value=enum_value_ac)
    async def enum_remove(interaction: discord.Interaction, enum_name: str, value: str) -> None:
        try:
            removed, affected = await store.remove_enum_value(enum_name, value)
            suffix = (
                f" (updated {affected} {schema.singular_name if affected == 1 else schema.plural_name})"
                if affected > 0
                else ""
            )
            await interaction.response.send_message(
                f'Removed **"{removed}"** from enum **{enum_name}**{suffix}.'
            )
        except DatabaseError as err:
            await interaction.response.send_message(f"Error: {err}", ephemeral=True)

    @enum_group.command(name="rename", description="Rename an enum value across all records.")
    @app_commands.describe(
        enum_name="Enum containing the value to rename.",
        old_value="Existing enum value to rename.",
        new_value="New name for the enum value.",
    )
    @app_commands.autocomplete(enum_name=enum_name_ac, old_value=enum_value_ac)
    async def enum_rename(
        interaction: discord.Interaction, enum_name: str, old_value: str, new_value: str
    ) -> None:
        try:
            old_canonical, new_canonical, affected = await store.rename_enum_value(
                enum_name, old_value, new_value
            )
            suffix = (
                f" (updated {affected} {schema.singular_name if affected == 1 else schema.plural_name})"
                if affected > 0
                else ""
            )
            await interaction.response.send_message(
                f'Renamed **"{old_canonical}"** → **"{new_canonical}"** in enum **{enum_name}**{suffix}.'
            )
        except DatabaseError as err:
            await interaction.response.send_message(f"Error: {err}", ephemeral=True)

    @enum_group.command(name="list", description="List allowed enum values.")
    @app_commands.describe(
        enum_name="Specific enum to list (leave empty to list all enums).",
        ephemeral="Only show the response to you.",
    )
    @app_commands.autocomplete(enum_name=enum_name_ac)
    async def enum_list(
        interaction: discord.Interaction,
        enum_name: typing.Optional[str] = None,
        ephemeral: typing.Optional[bool] = False,
    ) -> None:
        try:
            if enum_name is not None:
                values = await store.list_enum_values(enum_name)
                enums_to_show = {enum_name: values}
            else:
                enums_to_show = await store.list_all_enums()

            embed = discord.Embed(
                title=f"{schema.plural_name.title()} Enums",
                color=schema.embed_color,
            )
            for name, values in enums_to_show.items():
                text = ", ".join(values) if values else "*(empty — use `enum add`)*"
                if len(text) > 1024:
                    text = text[:1021] + "..."
                embed.add_field(name=name, value=text, inline=False)

            await interaction.response.send_message(embed=embed, ephemeral=bool(ephemeral))
        except DatabaseError as err:
            await interaction.response.send_message(f"Error: {err}", ephemeral=True)

    return enum_group


def build_collection_command_group(store: AsyncCollectionStore) -> app_commands.Group:
    """Auto-generate a full Discord slash-command Group from a CollectionSchema."""
    schema = store.schema
    group = app_commands.Group(
        name=schema.command_name,
        description=_fit_description(schema.description),
    )

    group.add_command(_build_add_command(store))
    group.add_command(_build_update_command(store))
    group.add_command(_build_remove_command(store))
    group.add_command(_build_view_command(store))
    group.add_command(_build_query_command(store))
    group.add_command(_build_random_command(store))

    if schema.has_enums:
        group.add_command(_build_enum_subgroup(store))

    return group
