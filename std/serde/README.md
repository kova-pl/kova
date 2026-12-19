# Experimental std.serde

`serialize_value` consumes the value and borrows a mutable encoder.
`deserialize_value` pulls one value and checks for trailing input. Use public
fields on reflected records. The compiler hides private fields across package
boundaries.

```kova
import std.serde.{serde, serialize_value, deserialize_value, JsonEncoder, JsonDecoder, SerdePathError}

@serde(deny_unknown_fields: true)
pub struct User {
    @serde(rename: "id", alias: "user_id")
    pub key: i64,
    @serde(skip_if_none: true)
    pub note: Option[String],
}

fn normalize(raw: String) -> Result[String, SerdePathError] {
    let user = deserialize_value[User, JsonDecoder](JsonDecoder.open(raw))?
    let mut enc = JsonEncoder.new()
    serialize_value[User, JsonEncoder](move user, mut enc)?
    return Ok(enc.finish())
}
```

## Wire rules

- A rename changes the emitted key. An alias adds one accepted spelling.
  Two spellings of the same field in one input count as a duplicate.
- Missing options become `None`. Explicit null requires an option.
  Declared field defaults take precedence when a field is absent.
  `default: true` on a field or record also permits zero, false, empty text
  and empty vectors. `skip: true` ignores input and omits output.
- Unknown fields are skipped unless the record denies them. JSON decoding
  reads string, boolean and i64 fields directly. Other fields and formats
  use detached values so the builder can initialize
  members in declaration order. Each detached cursor must consume its value.
- The root has depth zero. Each field, sequence element and present option
  adds one level. Depths above 32 fail. Format limits also apply to skipped
  input. Custom codecs must enforce their own recursion limits.
- Unit enums implement `EnumIndex` using zero-based declaration order.
  `meta.variants` supplies names and annotations but cannot construct a
  variant. See `Mode` in `tests/serde/api_test.kova` for the conversion hook.
- Use `@serde(custom: true)` on a wrapper implementing `Serialize` and
  `Deserialize`. Return errors relative to `$`. The caller adds the enclosing
  field path.

## Adapter and ownership notes

An encoder receives ordered events. A field precedes its value, and a
present option precedes its payload. A decoder copy shares its position.
`reopen` must create a fresh cursor for a detached value. Keep the input
alive during decoding. Discard the adapter after an error.

Direct vector fields and vectors of ordinary records support round trips.
The pinned compiler rejects copying an owning field through `field.get`.
For example, a record containing an optional record that owns a vector
can be decoded, but generic encoding of that outer record fails to compile.
Use a custom outer codec for that shape.

## Verification

Run from the checkout root with the path to a built Kova compiler.

```sh
python3 tests/serde/verify.py /path/to/build/kova --bench
```

The runner stages the executable in this checkout so the compiler recognizes
bundled annotations. It links the existing runtime archives, uses this
checkout's std sources and runs each test file under memory sanitization.
The cleanup test compares runtime live bytes and handles before and after
repeated round trips and partial failures.

The optional benchmark runs generated binaries and compares the median of
three unoptimized builds with separate caches. Both fixtures use 20 records.
The baseline exercises JSON derive and the second exercises serde with JSON
and flat key-value pairs. The difference includes the second format.
A separate no-import Hello World build compares executable sizes with
and without the serde directory.
