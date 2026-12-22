# Database Feature

A schema-driven, SQLite-backed collection system for MemebotV2. Each registered collection automatically gets:

- Its own SQLite table in `data/databases.db` (plus shared normalized tables for repeated list values and strict enums).
- A dedicated Discord slash-command group (`/<collection>`) with native typed parameters, fuzzy autocomplete, paginated embeds, and a random picker with reroll.

Enabled in `bot.py` via the existing `-d` / `--database` feature flag.

---

## Architecture

| File | Responsibility |
| --- | --- |
| `schema.py` | `CollectionSchema`, `FieldSpec`, `FieldType`, `FieldMode`, validation, numeric filter & incremental list parsing |
| `store.py` | `SQLiteCollectionStore` and async-locked `AsyncCollectionStore` |
| `autocomplete.py` | Shared fuzzy autocomplete (single, list, and `+`/`-` incremental prefix aware) |
| `discord_commands.py` | Auto-generated `app_commands.Group` builder, Embeds, and pagination/reroll Views |
| `collections.py` | Active and planned `CollectionSchema` definitions |
| `__init__.py` | `DatabaseManager` entry point wired into `bot.py` |

---

## Commands Generated Per Collection

Each active collection exposes:

- `/<group> add` — Add a new record (required fields first, optional/repeated fields after).
- `/<group> update` — Update fields on an existing record:
  - **Incremental list edits**: Prefix every item with `+` or `-` (e.g., `+ramen, -sushi`) to add/remove values without retyping the full list. Plain comma-separated values (`ramen, sushi`) replace the list.
  - **Clearing fields**: Pass `clear` or `-` on optional text/URL/enum or repeated fields, or use `clear_fields` (e.g., `rating, visited`) to unset any optional/list field including numbers and booleans.
- `/<group> remove` — Delete a record by name.
- `/<group> view` — Show a single record as an embed.
- `/<group> query` — Filter records (`AND` across fields, `OR` across comma-separated values within a field):
  - **Text fields**: case-insensitive substring match.
  - **Enum / Repeated fields**: comma-separated values (matches any).
  - **Numeric fields (`INT` / `FLOAT`)**: exact (`8`), comparison (`>=8`, `<=30`, `>7`, `<10`, `!=3`), or inclusive range (`2-4`).
  - **Sorting & pagination**: `sort_by`, `sort_order` (`asc`/`desc`), with `Prev` / `Next` buttons when > 5 results match.
- `/<group> random` — Same filters as `query`, picks 1–10 random matches with a **🎲 Reroll** button.
- `/<group> enum <add | remove | rename | list>` — Strict enum management (renaming updates all referencing records; removing cleans up optional/repeated references and blocks if a required single-value enum field still references the value).

---

## Active Collection

### Restaurants (`/restaurants`)

| Field | Type | Mode | Queryable | Sortable | Notes |
| --- | --- | --- | --- | --- | --- |
| `name` | `STR` | `REQUIRED` | Yes | Yes | Unique key (case-insensitive) |
| `locations` | `ENUM` (`locations`) | `REPEATED` | Yes | No | Strict enum |
| `cuisines` | `ENUM` (`cuisines`) | `REPEATED` | Yes | No | Strict enum |
| `eating_options` | `ENUM` (`eating_options`) | `REPEATED` | Yes | No | Seeded with `dine-in`, `pick-up`, `delivery` |
| `price` | `ENUM` (`price`) | `OPTIONAL` | Yes | Yes | Seeded with `$`, `$$`, `$$$`, `$$$$` |
| `rating` | `FLOAT` (0–10) | `OPTIONAL` | Yes | Yes | Supports `>=8`, `7-9`, etc. |
| `visited` | `BOOL` | `OPTIONAL` | Yes | No | `True` / `False` |
| `hours` | `STR` | `OPTIONAL` | No | No | Displayed on view/query embeds |
| `url` | `URL` | `OPTIONAL` | No | No | Hyperlinks the restaurant title |
| `notes` | `STR` | `OPTIONAL` | Yes | No | Partial text search |

---

## Plan for Upcoming Collections

Both planned schemas are already defined (and validated by the test suite) in `database/collections.py`, but are not yet registered in `ACTIVE_SCHEMAS`.

### 1. Video Games (`/games` — `PLANNED_VIDEO_GAMES_SCHEMA`)

| Field | Type | Mode | Queryable | Sortable | Default Enum Values |
| --- | --- | --- | --- | --- | --- |
| `name` | `STR` | `REQUIRED` | Yes | Yes | — (unique key) |
| `platforms` | `ENUM` (`platforms`) | `REPEATED` | Yes | No | `PC`, `Switch`, `PS5`, `Xbox` |
| `genres` | `ENUM` (`genres`) | `REPEATED` | Yes | No | *(added via `/games enum add`)* |
| `status` | `ENUM` (`status`) | `OPTIONAL` | Yes | Yes | `backlog`, `playing`, `beaten`, `dropped` |
| `max_players` | `INT` (>= 1) | `OPTIONAL` | Yes | Yes | — |
| `co_op` | `BOOL` | `OPTIONAL` | Yes | No | — |
| `rating` | `FLOAT` (0–10) | `OPTIONAL` | Yes | Yes | — |
| `url` | `URL` | `OPTIONAL` | No | No | — (title link) |
| `notes` | `STR` | `OPTIONAL` | Yes | No | — |

### 2. TV Shows (`/tv-shows` — `PLANNED_TV_SHOWS_SCHEMA`)

| Field | Type | Mode | Queryable | Sortable | Default Enum Values |
| --- | --- | --- | --- | --- | --- |
| `name` | `STR` | `REQUIRED` | Yes | Yes | — (unique key) |
| `services` | `ENUM` (`services`) | `REPEATED` | Yes | No | `Netflix`, `Max`, `Hulu`, `Disney+`, `Apple TV+`, `Prime Video` |
| `genres` | `ENUM` (`genres`) | `REPEATED` | Yes | No | *(added via `/tv-shows enum add`)* |
| `status` | `ENUM` (`status`) | `OPTIONAL` | Yes | Yes | `want-to-watch`, `watching`, `caught-up`, `finished`, `dropped` |
| `seasons` | `INT` (>= 1) | `OPTIONAL` | Yes | Yes | — |
| `episode_mins` | `INT` (>= 1) | `OPTIONAL` | Yes | Yes | — |
| `rating` | `FLOAT` (0–10) | `OPTIONAL` | Yes | Yes | — |
| `url` | `URL` | `OPTIONAL` | No | No | — (title link) |
| `notes` | `STR` | `OPTIONAL` | Yes | No | — |

### How to Enable a Planned (or Brand-New) Collection

1. Adjust any fields or default enum values on the schema in `database/collections.py` (or define a new `CollectionSchema`).
2. Add the schema to `ACTIVE_SCHEMAS` in `database/collections.py`:
   ```python
   ACTIVE_SCHEMAS = (
       RESTAURANTS_SCHEMA,
       PLANNED_VIDEO_GAMES_SCHEMA,
       PLANNED_TV_SHOWS_SCHEMA,
   )
   ```
3. Restart the bot — SQLite tables and default enums initialize automatically, and `bot.py` syncs the new slash-command groups to Discord on startup.
4. Adding a new `OPTIONAL` field to an existing collection later is also safe: `SQLiteCollectionStore` automatically runs `ALTER TABLE ... ADD COLUMN` on startup.
