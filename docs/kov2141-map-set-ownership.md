# Map and set ownership (KOV-2141)

All six owners are `@unique`. An equal key keeps the original representative.
Ordinary map insertion returns the old value. Where available, `upsert` and
successful `replace` also return the unadopted key. Set insertion returns a
boolean, while `insert_or_return` returns the duplicate to its caller.

| Owner | Instantiation and cleanup evidence in `tests/std_units/collections/kov2141_map_set_test.kova` |
| --- | --- |
| HashMap | `hash_map_owners` counts original, replacement and rejected non-Clone keys and values. `reuse_rejected_pair` moves both fields out of the capacity error and retries. |
| IndexMap | `indexed_owners` checks reserved insertion failure and replacement with an i64 key and unique payload. `retain_original_key` checks equal keys with different generations. |
| Map | `custom_builder_owners` forces collisions through a custom builder and hasher. `retain_original_key` checks duplicate key destruction. There is no fallible insertion API. |
| HashSet | `hash_set_owners` checks zero-capacity return, discarded and returned duplicates, and final cleanup. `set_algebra_borrows_before_cloning` counts source and result drops separately. |
| BTreeMap | `tree_owners` checks an observer budget rejection, missing replacement, splits and unique value cleanup. `retain_original_key` checks the returned duplicate and old value. |
| BTreeSet | `set_representatives` checks duplicate return, detached key access, growth, left-biased intersection and removal of the original. No fallible insert exists. The keys in this test need no destructor. |

Drop counters are per owner and checked before and after scope exit. They do
not measure allocator leaks. B-tree inline slots still reject move-only keys
(E0713). Hash admission accepts move-only keys. Use `get` or `get_mut` for
borrowed values, and reacquire after mutation. Set keys have no mutable lookup.
By-value entry projections exclude components with destructors (`NoDrop`).
This restriction does not grant Copy or Clone.

Owned key and value exports require Clone only for exported components.
Set algebra clones selected representatives. No container clone method is
added. `explicit_snapshots` checks observable clone generations.
`reacquire_after_structural_change` exercises growth, dense relocation and
tree rebalancing. The CLI tests check that shared and mutable lookup slices
cannot survive an intervening insert (E0712).

Run `kova test tests/std_units/collections/kov2141_map_set_test.kova` and
`KOVA_BIN=/path/to/current/kova python3 -B -m unittest tests/cli/test_kov2141_map_set.py`.
The lookup diagnostics require a compiler built with the updated borrow pass.
