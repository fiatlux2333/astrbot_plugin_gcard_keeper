import json
import unittest
from pathlib import Path

from test_lifecycle import Plugin

from config import PluginSettings, migrate_rule_config


class ConfigTests(unittest.TestCase):
    def test_legacy_formats_migrate_to_template_entries(self):
        rule = {"guild_id": "123", "user_id": "20", "card": "fixed"}
        for value in (
            [rule],
            [json.dumps(rule)],
            json.dumps([rule]),
            [json.dumps([rule])],
        ):
            with self.subTest(value=value):
                config = {"protected_members": value}
                self.assertEqual(
                    PluginSettings.from_mapping(config).protected_cards,
                    {("123", "20"): "fixed"},
                )
                self.assertTrue(migrate_rule_config(config))
                self.assertEqual(
                    config["protected_members"], [{**rule, "__template_key": "member"}]
                )
                self.assertFalse(migrate_rule_config(config))

    def test_malformed_rule_has_diagnostic_and_is_not_destroyed_by_migration(self):
        config = {"protected_members": ['{"guild_id":']}
        original = config["protected_members"].copy()
        settings = PluginSettings.from_mapping(config)
        self.assertTrue(settings.config_errors)
        self.assertFalse(migrate_rule_config(config))
        self.assertEqual(config["protected_members"], original)

    def test_missing_fields_and_invalid_ids_have_diagnostics(self):
        settings = PluginSettings.from_mapping(
            {
                "protected_members": [
                    {"guild_id": "oops", "user_id": "20", "card": "a"}
                ],
                "forbidden_keywords": [{"guild_id": "123"}],
            }
        )
        self.assertEqual(len(settings.config_errors), 2)
        self.assertEqual(settings.protected_cards, {})

    def test_template_and_legacy_rules_have_same_semantics(self):
        rule = {"guild_id": "123", "pattern": "bad"}
        legacy = PluginSettings.from_mapping({"forbidden_keywords": [rule]})
        template = PluginSettings.from_mapping(
            {"forbidden_keywords": [{**rule, "__template_key": "rule"}]}
        )
        self.assertEqual(legacy.forbidden_patterns, template.forbidden_patterns)

    def test_conflicting_target_has_warning_and_is_preserved(self):
        settings = PluginSettings.from_mapping(
            {
                "forbidden_keywords": [{"guild_id": "123", "pattern": "fixed"}],
                "protected_members": [
                    {"guild_id": "123", "user_id": "20", "card": "fixed"}
                ],
            }
        )
        self.assertEqual(len(settings.config_warnings), 1)
        self.assertEqual(settings.protected_cards[("123", "20")], "fixed")

    def test_ids_are_normalized_consistently(self):
        settings = PluginSettings.from_mapping(
            {
                "revert_exclude_guilds": [" 123 "],
                "poll_guilds": ["00123"],
                "protected_members": [
                    {"guild_id": " 123 ", "user_id": "020", "card": "fixed"}
                ],
            }
        )
        self.assertEqual(settings.poll_guilds, settings.revert_exclude_guilds)
        self.assertIn(("123", "20"), settings.protected_cards)

    def test_invalid_poll_filter_does_not_expand_to_all_groups(self):
        settings = PluginSettings.from_mapping({"poll_guilds": ["oops"]})
        self.assertTrue(settings.poll_guilds)
        self.assertTrue(settings.config_errors)

    def test_schema_uses_template_list_with_expected_fields(self):
        schema = json.loads(
            (Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text()
        )
        for key, template, fields in (
            ("protected_members", "member", {"guild_id", "user_id", "card"}),
            ("forbidden_keywords", "rule", {"guild_id", "pattern"}),
        ):
            self.assertEqual(schema[key]["type"], "template_list")
            self.assertEqual(set(schema[key]["templates"][template]["items"]), fields)


class ConfigMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_plugin_persists_migration_once(self):
        class Config(dict):
            saves = 0

            def save_config(self):
                self.saves += 1

        config = Config(
            protected_members=['{"guild_id":"123","user_id":"20","card":"fixed"}']
        )
        plugin = Plugin(None, config)
        await plugin.initialize()
        await plugin.initialize()
        self.assertEqual(config.saves, 1)
        self.assertEqual(config["protected_members"][0]["__template_key"], "member")
        await plugin.terminate()
