from __future__ import annotations

import os
import tempfile
import types
import unittest

import discord
from discord import app_commands

import database
from database.autocomplete import AUTOCOMPLETE_LIMIT, CHOICE_MAX_LENGTH, rank_list, rank_single
from database.collections import (
    ACTIVE_SCHEMAS,
    PLANNED_TV_SHOWS_SCHEMA,
    PLANNED_VIDEO_GAMES_SCHEMA,
    RESTAURANTS_SCHEMA,
)
from database.discord_commands import (
    MAX_DESCRIPTION_LEN,
    PaginatedQueryView,
    RandomResultView,
    build_collection_command_group,
    format_record_embed,
    format_records_page_embed,
)
from database.schema import (
    CollectionSchema,
    DatabaseError,
    FieldMode,
    FieldSpec,
    FieldType,
    NumericFilter,
    parse_discord_list,
    parse_incremental_list,
    parse_numeric_filter,
)
from database.store import AsyncCollectionStore, SQLiteCollectionStore


class _FakeResponse:
    def __init__(self):
        self.calls: list[dict] = []

    async def send_message(self, content=None, *, embed=None, view=None, ephemeral=False):
        self.calls.append(
            {
                "content": content,
                "embed": embed,
                "view": view,
                "ephemeral": ephemeral,
            }
        )


class _FakeInteraction:
    def __init__(self, namespace: dict | None = None):
        self.response = _FakeResponse()
        self.namespace = types.SimpleNamespace(**(namespace or {}))


class SchemaParsingTest(unittest.TestCase):
    def test_parse_discord_list(self):
        self.assertEqual(parse_discord_list(""), [])
        self.assertEqual(parse_discord_list(" , , "), [])
        self.assertEqual(parse_discord_list("ramen, sushi, ramen, "), ["ramen", "sushi"])
        self.assertEqual(parse_discord_list("Thai, thai, JAPANESE"), ["Thai", "JAPANESE"])

    def test_parse_incremental_list(self):
        self.assertEqual(parse_incremental_list("clear"), ("clear", [], []))
        self.assertEqual(parse_incremental_list("-"), ("clear", [], []))
        self.assertEqual(parse_incremental_list("ramen, sushi"), ("replace", ["ramen", "sushi"], []))
        self.assertEqual(
            parse_incremental_list("+ramen, -sushi, +thai"),
            ("incremental", ["ramen", "thai"], ["sushi"]),
        )
        with self.assertRaises(DatabaseError):
            parse_incremental_list("+ramen, sushi")
        with self.assertRaises(DatabaseError):
            parse_incremental_list("+")

    def test_parse_numeric_filter(self):
        self.assertEqual(parse_numeric_filter("8", is_int=True), NumericFilter("=", 8))
        self.assertEqual(parse_numeric_filter(">=8.5", is_int=False), NumericFilter(">=", 8.5))
        self.assertEqual(parse_numeric_filter("<=30", is_int=True), NumericFilter("<=", 30))
        self.assertEqual(parse_numeric_filter("!=4", is_int=True), NumericFilter("!=", 4))
        self.assertEqual(parse_numeric_filter("2-4", is_int=True), NumericFilter("range", 2, 4))
        self.assertEqual(
            parse_numeric_filter("7.5 - 9.5", is_int=False),
            NumericFilter("range", 7.5, 9.5),
        )
        with self.assertRaises(DatabaseError):
            parse_numeric_filter("8.5", is_int=True)
        with self.assertRaises(DatabaseError):
            parse_numeric_filter("9-2", is_int=True)
        with self.assertRaises(DatabaseError):
            parse_numeric_filter("abc", is_int=False)

    def test_field_validation_edge_cases(self):
        int_spec = FieldSpec("players", FieldType.INT, FieldMode.OPTIONAL, "desc", min_value=1, max_value=8)
        self.assertEqual(int_spec.validate(4), 4)
        self.assertIsNone(int_spec.validate(None))
        with self.assertRaises(DatabaseError):
            int_spec.validate(True)
        with self.assertRaises(DatabaseError):
            int_spec.validate(0)
        with self.assertRaises(DatabaseError):
            int_spec.validate(9)

        url_spec = FieldSpec("url", FieldType.URL, FieldMode.OPTIONAL, "desc")
        self.assertEqual(url_spec.validate("https://example.com"), "https://example.com")
        with self.assertRaises(DatabaseError):
            url_spec.validate("ftp://example.com")

        enum_spec = FieldSpec("price", FieldType.ENUM, FieldMode.OPTIONAL, "desc", enum_name="price")
        self.assertEqual(enum_spec.validate("$$", ["$", "$$"]), "$$")
        with self.assertRaises(DatabaseError):
            enum_spec.validate("$$$$", ["$", "$$"])


class SQLiteStoreTest(unittest.TestCase):
    def setUp(self):
        self.store = SQLiteCollectionStore(RESTAURANTS_SCHEMA, db_path=":memory:")
        self.store.add_enum_value("locations", "Downtown")
        self.store.add_enum_value("locations", "Ballard")
        self.store.add_enum_value("cuisines", "Japanese")
        self.store.add_enum_value("cuisines", "Thai")
        self.store.add_enum_value("cuisines", "Pizza")

    def tearDown(self):
        self.store.close()

    def test_default_enums_seeded_and_not_resurrected_after_delete(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            s1 = SQLiteCollectionStore(RESTAURANTS_SCHEMA, db_path=db_path)
            self.assertEqual(
                set(s1.list_enum_values("eating_options")),
                {"dine-in", "pick-up", "delivery"},
            )
            s1.remove_enum_value("eating_options", "delivery")
            s1.close()

            s2 = SQLiteCollectionStore(RESTAURANTS_SCHEMA, db_path=db_path)
            self.assertEqual(
                set(s2.list_enum_values("eating_options")),
                {"dine-in", "pick-up"},
            )
            s2.close()

    def test_crud_and_incremental_updates(self):
        rec = self.store.add_record(
            {
                "name": "Ramen Danbo",
                "locations": ["downtown"],  # case-insensitive canonicalization
                "cuisines": ["japanese"],
                "eating_options": ["dine-in", "pick-up"],
                "price": "$$",
                "rating": 8.5,
                "visited": True,
                "hours": "11am-10pm",
                "url": "https://ramendanbo.com",
                "notes": "Great tonkotsu",
            }
        )
        self.assertEqual(rec.fields["locations"], ["Downtown"])
        self.assertEqual(rec.fields["cuisines"], ["Japanese"])

        # Case-insensitive duplicate rejection
        with self.assertRaises(DatabaseError):
            self.store.add_record({"name": "ramen danbo"})

        # Incremental update + clear optional field
        updated = self.store.update_record(
            "ramen danbo",
            updates={"hours": None, "rating": 9.0},
            repeated_ops={"cuisines": ("incremental", ["Thai"], ["Japanese"])},
        )
        self.assertEqual(updated.fields["cuisines"], ["Thai"])
        self.assertIsNone(updated.fields["hours"])
        self.assertEqual(updated.fields["rating"], 9.0)

        # Rename key
        renamed = self.store.update_record("Ramen Danbo", updates={"name": "Danbo Ramen"})
        self.assertIsNone(self.store.get_record("Ramen Danbo"))
        self.assertIsNotNone(self.store.get_record("danbo ramen"))
        self.assertEqual(renamed.fields["name"], "Danbo Ramen")

        # Remove
        removed = self.store.remove_record("danbo ramen")
        self.assertEqual(removed.fields["name"], "Danbo Ramen")
        self.assertIsNone(self.store.get_record("danbo ramen"))

    def test_strict_enum_enforcement(self):
        with self.assertRaises(DatabaseError):
            self.store.add_record({"name": "Bad Place", "cuisines": ["Unregistered"]})

    def test_query_filters_and_sorting(self):
        self.store.add_record(
            {
                "name": "Sushi Kashiba",
                "locations": ["Downtown"],
                "cuisines": ["Japanese"],
                "eating_options": ["dine-in"],
                "price": "$$$$",
                "rating": 9.5,
                "visited": True,
                "notes": "100% worth it",
            }
        )
        self.store.add_record(
            {
                "name": "Pestle Rock",
                "locations": ["Ballard"],
                "cuisines": ["Thai"],
                "eating_options": ["dine-in", "delivery"],
                "price": "$$",
                "rating": 8.0,
                "visited": False,
                "notes": "Isan Thai",
            }
        )
        self.store.add_record(
            {
                "name": "Delancey",
                "locations": ["Ballard"],
                "cuisines": ["Pizza"],
                "eating_options": ["dine-in", "pick-up"],
                "price": "$$",
                "rating": None,
                "visited": True,
            }
        )

        # Substring + literal % escaping
        res = self.store.query({"notes": "100%"})
        self.assertEqual([r.fields["name"] for r in res], ["Sushi Kashiba"])

        # Repeated enum OR filter
        res = self.store.query({"cuisines": ["Japanese", "Pizza"]})
        self.assertEqual([r.fields["name"] for r in res], ["Delancey", "Sushi Kashiba"])

        # Numeric comparison & range
        res = self.store.query({"rating": ">=8.5"})
        self.assertEqual([r.fields["name"] for r in res], ["Sushi Kashiba"])

        res = self.store.query({"rating": "7.5-9.0"})
        self.assertEqual([r.fields["name"] for r in res], ["Pestle Rock"])

        # Bool filter
        res = self.store.query({"visited": False})
        self.assertEqual([r.fields["name"] for r in res], ["Pestle Rock"])

        # Sort descending with NULLS LAST
        res = self.store.query(sort_by="rating", sort_desc=True)
        self.assertEqual(
            [r.fields["name"] for r in res],
            ["Sushi Kashiba", "Pestle Rock", "Delancey"],
        )

    def test_enum_rename_and_remove_across_single_and_repeated_fields(self):
        # Schema where enum_name differs from field_name and has REQUIRED, OPTIONAL, and REPEATED enum fields
        custom_schema = CollectionSchema(
            name="items",
            command_name="items",
            singular_name="item",
            plural_name="items",
            description="Test items",
            key_field="name",
            fields=(
                FieldSpec("name", FieldType.STR, FieldMode.REQUIRED, "Name"),
                FieldSpec("primary_tag", FieldType.ENUM, FieldMode.REQUIRED, "Primary", enum_name="tags", default_enum_values=("Alpha", "Beta")),
                FieldSpec("secondary_tag", FieldType.ENUM, FieldMode.OPTIONAL, "Secondary", enum_name="tags"),
                FieldSpec("extra_tags", FieldType.ENUM, FieldMode.REPEATED, "Extras", enum_name="tags"),
            ),
        )
        s = SQLiteCollectionStore(custom_schema, db_path=":memory:")
        try:
            s.add_record(
                {
                    "name": "One",
                    "primary_tag": "Alpha",
                    "secondary_tag": "Beta",
                    "extra_tags": ["Alpha", "Beta"],
                }
            )

            # Rename Alpha -> Gamma updates required scalar & repeated
            old_v, new_v, affected = s.rename_enum_value("tags", "alpha", "Gamma")
            self.assertEqual((old_v, new_v, affected), ("Alpha", "Gamma", 1))
            rec = s.get_record("One")
            assert rec is not None
            self.assertEqual(rec.fields["primary_tag"], "Gamma")
            self.assertEqual(rec.fields["extra_tags"], ["Beta", "Gamma"])

            # Removing Gamma is blocked because required field primary_tag uses it
            with self.assertRaises(DatabaseError):
                s.remove_enum_value("tags", "Gamma")

            # Removing Beta succeeds, setting optional secondary_tag to None and stripping extra_tags
            removed_v, affected = s.remove_enum_value("tags", "Beta")
            self.assertEqual((removed_v, affected), ("Beta", 1))
            rec = s.get_record("One")
            assert rec is not None
            self.assertIsNone(rec.fields["secondary_tag"])
            self.assertEqual(rec.fields["extra_tags"], ["Gamma"])
        finally:
            s.close()

    def test_auto_migration_adds_new_optional_column(self):
        v1 = CollectionSchema(
            name="places",
            command_name="places",
            singular_name="place",
            plural_name="places",
            description="v1",
            key_field="name",
            fields=(FieldSpec("name", FieldType.STR, FieldMode.REQUIRED, "Name"),),
        )
        v2 = CollectionSchema(
            name="places",
            command_name="places",
            singular_name="place",
            plural_name="places",
            description="v2",
            key_field="name",
            fields=(
                FieldSpec("name", FieldType.STR, FieldMode.REQUIRED, "Name"),
                FieldSpec("rating", FieldType.FLOAT, FieldMode.OPTIONAL, "Rating"),
            ),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "migrate.db")
            s1 = SQLiteCollectionStore(v1, db_path=db_path)
            s1.add_record({"name": "Cafe"})
            s1.close()

            s2 = SQLiteCollectionStore(v2, db_path=db_path)
            rec = s2.get_record("Cafe")
            assert rec is not None
            self.assertIsNone(rec.fields["rating"])
            updated = s2.update_record("Cafe", updates={"rating": 9.2})
            self.assertEqual(updated.fields["rating"], 9.2)
            s2.close()


class AutocompleteTest(unittest.TestCase):
    def test_empty_and_limit(self):
        self.assertEqual(rank_single([], "ramen"), [])
        self.assertEqual(rank_list([], "ramen"), [])

        many = [f"Item {i:02d}" for i in range(50)]
        self.assertEqual(len(rank_single(many, "")), AUTOCOMPLETE_LIMIT)
        self.assertEqual(len(rank_single(many, "item")), AUTOCOMPLETE_LIMIT)
        self.assertEqual(len(rank_list(many, "Item 01, ")), AUTOCOMPLETE_LIMIT)

    def test_list_excludes_committed_and_preserves_prefix(self):
        values = ["Japanese", "Thai", "Italian", "Indian"]
        suggestions = rank_list(values, "Japanese, th")
        self.assertTrue(suggestions)
        self.assertEqual(suggestions[0], "Japanese, Thai")
        self.assertTrue(all("Japanese, Japanese" not in s for s in suggestions))

        inc = rank_list(values, "+Japanese, -th", allow_prefix=True)
        self.assertTrue(inc)
        self.assertEqual(inc[0], "+Japanese, -Thai")
        self.assertTrue(all(len(s) <= CHOICE_MAX_LENGTH for s in inc))


class DiscordCommandsTest(unittest.IsolatedAsyncioTestCase):
    def test_all_active_and_planned_schemas_build_valid_discord_commands(self):
        client = discord.Client(intents=discord.Intents.none())
        tree = app_commands.CommandTree(client)

        for schema in (RESTAURANTS_SCHEMA, PLANNED_VIDEO_GAMES_SCHEMA, PLANNED_TV_SHOWS_SCHEMA):
            store = AsyncCollectionStore(SQLiteCollectionStore(schema, db_path=":memory:"))
            try:
                group = build_collection_command_group(store)
                payload = group.to_dict(tree)
                self.assertEqual(payload["name"], schema.command_name)
                self.assertLessEqual(len(payload["description"]), MAX_DESCRIPTION_LEN)

                for sub in payload["options"]:
                    self.assertLessEqual(len(sub["description"]), MAX_DESCRIPTION_LEN)
                    sub_opts = sub.get("options", [])
                    self.assertLessEqual(len(sub_opts), 25)
                    for opt in sub_opts:
                        self.assertLessEqual(len(opt["description"]), MAX_DESCRIPTION_LEN)
            finally:
                store.close()

    def test_manager_registers_only_restaurants_by_default(self):
        mgr = database.DatabaseManager(db_path=":memory:")
        try:
            groups = mgr.getDiscordCommands()
            self.assertEqual([g.name for g in groups], ["restaurants"])
            self.assertEqual(ACTIVE_SCHEMAS, (RESTAURANTS_SCHEMA,))
        finally:
            mgr.close()

    async def test_generated_slash_commands_end_to_end(self):
        store = AsyncCollectionStore(SQLiteCollectionStore(RESTAURANTS_SCHEMA, db_path=":memory:"))
        try:
            group = build_collection_command_group(store)
            enum_group = group.get_command("enum")
            assert isinstance(enum_group, app_commands.Group)

            # Add enum values via generated enum command
            inter = _FakeInteraction()
            await enum_group.get_command("add").callback(inter, enum_name="cuisines", value="Japanese")
            await enum_group.get_command("add").callback(inter, enum_name="cuisines", value="Thai")
            await enum_group.get_command("add").callback(inter, enum_name="locations", value="Downtown")

            # Add a restaurant
            inter_add = _FakeInteraction()
            await group.get_command("add").callback(
                inter_add,
                name="Ramen Danbo",
                locations="Downtown",
                cuisines="Japanese",
                eating_options="dine-in, pick-up",
                price="$$",
                rating=8.5,
                visited=True,
                hours="11am-10pm",
                url="https://ramendanbo.com",
                notes="Rich broth",
            )
            self.assertEqual(len(inter_add.response.calls), 1)
            self.assertIsNotNone(inter_add.response.calls[0]["embed"])
            self.assertEqual(inter_add.response.calls[0]["embed"].title, "Ramen Danbo")

            # Update incrementally and clear visited via clear_fields
            inter_upd = _FakeInteraction()
            await group.get_command("update").callback(
                inter_upd,
                name="Ramen Danbo",
                cuisines="+Thai",
                hours="clear",
                clear_fields="visited",
            )
            rec = await store.get_record("Ramen Danbo")
            assert rec is not None
            self.assertEqual(rec.fields["cuisines"], ["Japanese", "Thai"])
            self.assertIsNone(rec.fields["hours"])
            self.assertIsNone(rec.fields["visited"])

            # Query with numeric filter
            inter_q = _FakeInteraction()
            await group.get_command("query").callback(
                inter_q,
                rating=">=8",
                cuisines="Thai",
            )
            embed = inter_q.response.calls[0]["embed"]
            self.assertIn("1 match", embed.title)

            # Random command returns embed + RandomResultView
            inter_rand = _FakeInteraction()
            await group.get_command("random").callback(inter_rand, rating="8-9")
            self.assertIsInstance(inter_rand.response.calls[0]["view"], RandomResultView)

            # Invalid numeric filter returns clean ephemeral error
            inter_err = _FakeInteraction()
            await group.get_command("query").callback(inter_err, rating="not-a-number")
            self.assertTrue(inter_err.response.calls[0]["ephemeral"])
            self.assertIn("Error:", inter_err.response.calls[0]["content"])

            # Pagination view formatting smoke test
            records = await store.query()
            page_embed = format_records_page_embed(RESTAURANTS_SCHEMA, records, page=0, page_size=5)
            self.assertEqual(len(page_embed.fields), 1)
            view = PaginatedQueryView(RESTAURANTS_SCHEMA, records)
            self.assertTrue(view.prev_button.disabled)
            self.assertTrue(view.next_button.disabled)

            single_embed = format_record_embed(RESTAURANTS_SCHEMA, records[0])
            self.assertEqual(single_embed.url, "https://ramendanbo.com")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
