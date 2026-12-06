# Kova debug layout descriptors

Store one UTF-8 JSON descriptor per artifact under `share/kova/debug/`.
The logical key is `(build_id, layout_id)`. The producer sets `build_id` to
the artifact's build identifier. Consumers can verify it against the artifact
with `--build-id` or the Python API. The `target` object gives the canonical ABI
triple, pointer width in bits, and byte order.

| Target triple | Pointer width | Endianness | Layout ID |
| --- | ---: | --- | --- |
| `arm64-apple-darwin` | 64 | little | `kova.runtime.v1.le64` |
| `x86_64-unknown-linux-gnu` | 64 | little | `kova.runtime.v1.le64` |
| `x86_64-pc-windows-msvc` | 64 | little | `kova.runtime.v1.le64` |
| `wasm32-unknown-unknown` | 32 | little | `kova.runtime.v1.le32` |

[schema.json](schema.json) describes the JSON structure. The validator also checks
the target profile, field ranges, and the exact ABI associated with the layout ID.
A change in layout facts requires a new layout ID. The `schema` value
`kova.debug.layout.v1` identifies version 1 of the descriptor format.

## Reading a descriptor

Sizes, alignments, and offsets are in bytes. Field offsets are relative to the
start of their record. `address` uses the target pointer width and
`address_word` stores an address in a 64-bit ABI word on every target.
`usize` is an unsigned integer of pointer width. A `record` field contains
the named type by value. Fields in different variants may share storage.

A discriminant reads a common field as an unsigned bit pattern, applies its
`mask` when present, and compares the result to the hex patterns in `values`.
`default` names the case for unmatched patterns when defined. Named field
`masks` extract values without shifting. Hex strings preserve all 64 bits in
JSON consumers that use floating-point numbers.

- **String** uses byte 23 for the storage tag. For inline values, the low
  six bits hold the length and the `inline_data` field size gives the 23-byte
  capacity. Static and island-backed views use `ptr` and `len`. View records
  have no stored capacity. On wasm32 the two pointer slots have four bytes
  of padding each.
- **Bytes** holds three address words. Follow `handle` to `BytesHeader` for the
  current length, masked capacity, and external pointer. A nonzero `external`
  selects external storage. A zero `external` and nonzero capacity select the
  inline payload at `BytesInlineStorage.inline_data`. The inline allocation bit
  records whether the header allocation includes that payload region and stays
  set when a buffer grows into external storage.
- **Vec** follows `handle` to `TypedBuffer`. The header gives the data address,
  length, capacity, element stride (`elem_size`), alignment, and owner. A nonzero
  `owner_arena` indicates arena backing.
- **HashMap** follows `header` to a `TypedBuffer` whose data points to
  `MapHeader`. Both `entries` and `slots` are also typed buffer addresses.
  `HashMapSlot` records the empty and tombstone sentinels. Nonnegative slot
  indices refer to dense entries. Use concrete type information for key and
  value offsets within an entry.
- **SlotMap** embeds four vectors. The `state` address points to the live count.
  Occupancy and generation have separate vectors. An occupied index and a
  matching generation identify a live key. Generation zero marks a retired
  slot, and the free vector holds reusable indices.
- **MutIsland** follows its pointer-sized handle to `IslandHeader`. The
  header describes the mode, root address, and ownership and pin state.
  The root's concrete type comes from the generic parameter.

## Usage

Validate a file with the standard-library Python CLI. It exits with status 0
when the descriptor is valid and reports an error on stderr otherwise.

```sh
python3 tools/debug/layout_contract/validate.py /path/to/layout.json --build-id BUILD_ID
```

From the repository root, producers can import `make_descriptor` from
`tools.debug.layout_contract.validate` and serialize its result with
`json.dumps`. Consumers can use `loads_descriptor` for JSON text or
`validate_descriptor` for a parsed object. Pass `build_id=` to either validation
function to verify the artifact identity.
