"""Keep the user template, profile fields and editor completion aligned with runtime settings."""
import json
from pathlib import Path
import tomllib
import unittest

from jsonschema import Draft202012Validator

from sprig_agent.configuration_schema import configuration_schema
from sprig_agent.settings import GROUP_FIELDS, TEMPLATE


class SchemaCoverageTests(unittest.TestCase):
    def test_starter_file_and_every_fixed_table_key_have_editor_support(self):
        path = Path(__file__).resolve().parents[1] / "config.schema.json"
        schema = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(schema, configuration_schema())
        Draft202012Validator(schema).validate(tomllib.loads(TEMPLATE))
        root = schema["properties"]
        for table in (root, root["profiles"]["additionalProperties"]["properties"]):
            for group, fields in GROUP_FIELDS.items():
                if group in table and "properties" in table[group]:
                    with self.subTest(group=group):
                        self.assertEqual(set(table[group]["properties"]), set(fields))

    def test_task_map_accepts_the_off_switch_or_the_bounded_range(self):
        schema = Draft202012Validator(configuration_schema())
        for amount in (False, -1, 0, 1, 511, 512, 2048, 16384, 16385, "0"):
            table = {"context": {"task_map_bytes": amount}}
            valid = type(amount) is int and (amount == 0 or 512 <= amount <= 16384)
            for data in (table, {"profiles": {"review": table}}):
                with self.subTest(value=amount):
                    self.assertEqual(schema.is_valid(data), valid)
