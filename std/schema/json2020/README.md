# `std.schema.json2020`

The Kovar JSON Schema 2020-12 engine. Package documentation and `.kova`
references use Kovar naming; compilable bridge sources use `.keel`.

## Dialect

The supported dialect is exactly:

```text
https://json-schema.org/draft/2020-12/schema
```

`SUPPORTED_DIALECT` and `DIALECT_2020_12` expose the declaration at compile
time. A schema whose `$schema` names another dialect is rejected with
`SchemaError.UnsupportedDialect`.

Recognized vocabularies are core, applicator, validation, unevaluated,
meta-data, content, and format-annotation. A required vocabulary not in that
set is rejected; optional unknown vocabularies are ignored. Format is treated
as an annotation, not an assertion.

## API

```keel
import std.schema.json2020.{SchemaRegistry, validate}

fn validate_order(schema: String, instance: String) -> bool {
    let mut registry = SchemaRegistry.create()
    defer registry.destroy()
    let uri = try registry.add(schema)
    let report = try registry.validate(uri, instance)
    defer report.destroy()
    return report.is_valid()
}
```

`validate(schema, instance)` is the self-contained convenience entry point.
`SchemaRegistry.add` returns the root resource URI; `add_at` supplies a
retrieval URI for schemas without a root `$id`. `SchemaRegistry.contains`
checks whether a resource is registered.

`ValidationReport` is the structured result:

- `is_valid()`, `error_count()`, `first_error()`, and `error_at(index)`.
- Each `Diagnostic` contains `keyword`, `instance_path`, `schema_path`, and
  `message`.
- Both paths are RFC 6901 JSON Pointers. The empty string denotes the root.

## Supported Keywords

- Core: `$schema`, `$vocabulary`, `$id`, `$anchor`, `$defs`, `$ref`,
  `$dynamicAnchor`, and `$dynamicRef`.
- Applicators: `allOf`, `anyOf`, `oneOf`, `not`, `if`/`then`/`else`,
  `prefixItems`, `items`, `contains`, `properties`, `patternProperties`,
  `additionalProperties`, `propertyNames`, and `dependentSchemas`.
- Unevaluated: `unevaluatedProperties` and `unevaluatedItems`, including
  annotations contributed by references and successful applicator branches.
- Validation: `type`, `enum`, `const`, `multipleOf`, `maximum`,
  `exclusiveMaximum`, `minimum`, `exclusiveMinimum`, `maxLength`, `minLength`,
  `pattern`, `maxItems`, `minItems`, `uniqueItems`, `maxContains`,
  `minContains`, `maxProperties`, `minProperties`, `required`, and
  `dependentRequired`.

Patterns use the Kovar bounded Thompson-NFA regular-expression engine.
`\p{Letter}` and `\p{L}` match Unicode 17.0 letter categories within the
supported blocks. Unsupported ECMA-262 constructs are reported as
`SchemaError.InvalidPattern`.

## Bounds and Cycles

Evaluation is bounded by input bytes, JSON nesting depth, reference depth,
validation steps, and diagnostic count. `ValidationLimits` can lower these
limits. The step budget covers schema visits, `uniqueItems` comparisons, and
long-coefficient `multipleOf` arithmetic. Exhausting the budget returns
`SchemaError.LimitExceeded`. Re-entering the same `(schema node, instance node)`
pair without instance progress returns `SchemaError.CycleDetected`. Recursive
schemas that descend into child instances remain valid.

All containers and reports have explicit `destroy()` methods. Destroy copied
container aliases once, after their last use.
