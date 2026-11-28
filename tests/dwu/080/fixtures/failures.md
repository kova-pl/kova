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

```keel,should_panic
    assert(answer() == 42)
```

```keel,should_panic
    fn main() -> i64 {
        return 7
    }
```

```keel
    let incorrect = 41
    assert(answer() == incorrect)
```

```keel,no_run
    missing_function()
```

```keel @doctest(should_panic: "different panic")
    assert(answer() == 0)
```
