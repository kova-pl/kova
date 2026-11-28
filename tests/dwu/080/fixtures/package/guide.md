# Documentation examples

Only Keel fences are executed.

````markdown
```keel
must_not_be_extracted()
```
````

```keel
import doctest_fixture.{answer}
import parts
fn main() {
    assert(answer() == twice(21))
}
```

```keel
import parts.{
    twice,
}
let expected = 42
@pure
fn example_value() -> i64 {
    return twice(21)
}
assert(example_value() == expected)
```

```keel,compile_fail
let mismatch: i64 = "wrong type"
```

```keel,no_run
assert(false)
```

```keel,ignore
not valid Keel !!!
```

```@doctest(should_panic: "assertion failed", isolation: .process)
let incorrect_value = 41
assert(answer() == incorrect_value)
```
