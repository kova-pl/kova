# Intentionally broken examples

```keel
    let ok = 1
    let wrong: i64 = "unexpected type"
```

```keel,compile_fail
    assert(42 == answer())
```

```keel @doctest(compile_fail: "E0211")
    import unavailable
    let private_call = secret()
```

```keel @doctest(should_panic, isolation: .process)
    assert(answer() == 42)
```

```keel @doctest(should_panic, isolation: .process)
    fn main() -> i64 {
        return 7
    }
```

```keel @doctest(isolation: .process)
    let incorrect = 41
    assert(answer() == incorrect)
```

```keel,no_run
    missing_function()
```

```keel @doctest(should_panic: "different panic", isolation: .process)
    assert(answer() == 0)
```

```keel
    assert(false) // Requires DocDomain.
```

- ```keel,no_run
  missing_list_function()

```keel,no_run
missing_after_unclosed_list()
```
