"""Validate authority schemas and instances with jsonschema."""

from pathlib import Path
import unittest

from jsonschema import Draft202012Validator, ValidationError
from referencing import Registry, Resource

import authority


HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"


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

    def test_input_schemas_accept_aliases_that_evaluators_load(self):
        manifest = authority.load_json(FIXTURES / "probe_manifest.json")
        grant = authority.load_json(FIXTURES / "host_grant.json")
        request = {
            "schema": authority.REQUEST_SCHEMA,
            "boundary": "mcp_test",
            "package": manifest["name"],
            "domain": "fs",
            "action": "read",
            "resource": {"type": "path", "path": "/workspace/src/main.keel"},
        }

        def evaluate_request(value):
            return authority.evaluate_request(
                value,
                authority.Manifest.from_dict(manifest, "fixture.manifest"),
                authority.Grant.from_dict(grant, "fixture.grant"),
            )

        cases = (
            (
                "kova.mod.schema.json",
                manifest,
                authority.MANIFEST_SCHEMA,
                lambda value: authority.Manifest.from_dict(value, "fixture.manifest"),
            ),
            (
                "grant.schema.json",
                grant,
                authority.GRANT_SCHEMA,
                lambda value: authority.Grant.from_dict(value, "fixture.grant"),
            ),
            ("request.schema.json", request, authority.REQUEST_SCHEMA, evaluate_request),
        )
        for schema_name, value, canonical_schema, load in cases:
            validator = self.validator(schema_name)
            for schema_value in (
                canonical_schema,
                authority.LEGACY_SCHEMA_ALIASES[canonical_schema],
            ):
                with self.subTest(schema=schema_name, identifier=schema_value):
                    input_value = {**value, "schema": schema_value}
                    validator.validate(input_value)
                    result = load(input_value)
                    if schema_name == "request.schema.json":
                        self.assertEqual(
                            result.to_dict()["schema"], authority.DECISION_SCHEMA
                        )

    def test_network_request_port_depends_on_action(self):
        validator = self.validator("request.schema.json")
        request = {
            "schema": authority.REQUEST_SCHEMA,
            "boundary": "mcp_test",
            "package": "authority_probe",
            "domain": "net",
            "resource": {"type": "host", "host": "api.kova.dev"},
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

    def test_grant_denies_validate_actions_and_selectors_for_their_domain(self):
        validator = self.validator("grant.schema.json")
        grant = {
            "schema": authority.GRANT_SCHEMA,
            "id": "domain-denies",
            "boundaries": ["mcp_test"],
            "allow": {},
        }
        selectors = {
            "paths": ["/workspace/**"],
            "hosts": ["api.kova.dev"],
            "cidrs": ["203.0.113.0/24"],
            "ports": [443],
            "programs": ["git"],
            "keys": ["HOME"],
        }
        rules = {
            "fs": (["read", "write"], ("paths",)),
            "net": (["connect", "listen", "resolve"], ("hosts", "cidrs", "ports")),
            "proc": (["spawn"], ("programs",)),
            "env": (["read"], ("keys",)),
        }
        all_actions = {action for actions, _ in rules.values() for action in actions}
        for domain, (actions, fields) in rules.items():
            rule = {
                "domain": domain,
                "actions": actions,
                **{field: selectors[field] for field in fields},
            }
            with self.subTest(domain=domain):
                valid = {**grant, "deny": [rule]}
                validator.validate(valid)
                authority.Grant.from_dict(valid)
            for action in sorted(all_actions.difference(actions)):
                with self.subTest(domain=domain, foreign_action=action):
                    invalid = {**grant, "deny": [{**rule, "actions": [*actions, action]}]}
                    with self.assertRaises(ValidationError):
                        validator.validate(invalid)
                    with self.assertRaises(authority.AuthorityError):
                        authority.Grant.from_dict(invalid)
            for field in sorted(selectors.keys() - fields):
                with self.subTest(domain=domain, foreign_selector=field):
                    invalid = {**grant, "deny": [{**rule, field: selectors[field]}]}
                    with self.assertRaises(ValidationError):
                        validator.validate(invalid)
                    with self.assertRaises(authority.AuthorityError):
                        authority.Grant.from_dict(invalid)
