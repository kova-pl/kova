# Iterator chain parity

Run `KOVA_BIN=/path/to/kova python3 -B tests/kov2103/test_chain.py`.
The test compiles the provider in the consumer file and as an imported
`orchard` package. The method and type-qualified calls must enter the same
five bodies in order. The third path, `explicit_rows`, bypasses four wrappers
and calls the ordinary library functions directly. All paths share the same
callback trace, values and drop oracle. No adapter requires a default method.

## Stored and scoped callbacks

Given `xs: Rows`, this predicate requires exclusive invocation. Both spellings
of the stored filter reject it with E0202.

```kova
let mut count = 0
let selected = xs.iter().filter(mut |x: Token| { count += 1; return x.id > count })
```

Forwarding a `scoped @no_suspend fn(Token) -> bool` into the same filter
would let the borrow escape (E0933). For a single immediate invocation see
`inspect` in the client. For state across pulls, the running `explicit_rows`
case captures a live `LockSlot` and updates it inside the predicate and mapper.
The client destroys the slot after collection.

A separate runtime probe on this branch returned 0 instead of 1 for the
following direct loop (six inputs). This also occurs outside the adapters.
Do not rely on a captured scalar accumulating across invocations here.

```kova
fn visit(xs: Rows, mut pred: scoped mut fn(Token) -> bool) -> i64 {
    let mut source = xs.iter()
    let mut kept = 0
    while let Some(move item) = source.next() {
        if pred(item) { kept += 1 }
    }
    return kept
}

fn probe(xs: Rows) -> i64 {
    let mut count = 0
    return visit(xs, mut |x: Token| { count += 1; return count == 3 })
}
```
