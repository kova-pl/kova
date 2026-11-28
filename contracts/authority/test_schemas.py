"""Validate authority schemas and instances with jsonschema."""

from pathlib import Path
import unittest

from jsonschema import Draft202012Validator, ValidationError
from referencing import Registry, Resource

import authority


HERE = Path(__file__).resolve().parent


class SchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schemas = {
            path: authority.load_json(path) for path in sorted(HERE.glob("*.schema.json"))
        }
        cls.registry = Registry().with_resources(
            (path.as_uri(), Resource.from_contents(schema))
            for path, schema in cls.schemas.items()
        )

    def validator(self, name):
        return Draft202012Validator(
            {"$ref": (HERE / name).as_uri()}, registry=self.registry
        )

    def test_schema_documents_conform_to_draft_2020_12(self):
        for path, schema in self.schemas.items():
            with self.subTest(schema=path.name):
                Draft202012Validator.check_schema(schema)

    def test_network_request_port_depends_on_action(self):
        validator = self.validator("request.schema.json")
        request = {
            "schema": authority.REQUEST_SCHEMA,
            "boundary": "mcp_test",
            "package": "authority_probe",
            "domain": "net",
            "resource": {"type": "host", "host": "api.kavar.dev"},
        }
        validator.validate({**request, "action": "resolve"})
        for action in ("connect", "listen"):
            with self.subTest(action=action):
                request["action"] = action
                with self.assertRaisesRegex(ValidationError, "'port' is a required property"):
                    validator.validate(request)
                validator.validate(
                    {**request, "resource": {**request["resource"], "port": 443}}
                )
