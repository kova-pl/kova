# Documentation examples

Only Keel fences are executed.

````markdown
```keel
must_not_be_extracted()
```
````

```keel @doctest(isolation: .process)
import doctest_fixture.{answer}
import parts
fn main() {
    assert(answer() == twice(21))
}
```

```keel @doctest(isolation: .process)
import parts.{
    twice,
}
let expected = 42
const offset: i64 =
    // The initializer begins after a comment.
    (20 + 1)
@pure
fn example_value()
    -> i64

{
    return twice(offset)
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

- ```keel,no_run
  let list_example = answer()
  ```

```keel,no_run
let top_level_example = answer()
```

> 1. ~~~keel,no_run
>    let quoted_list_example = answer()
>    ~~~
