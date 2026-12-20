# M11.6 · match 的唯一值移交

当 `source` 拥有一个 `Result[Token, i64]`，且 `Token` 是具有自动析构的唯一值，推荐这样取出成功值。

```kova
let out = match source {
    Ok(move token) => token,
    Err(_) => { return 1 },
}
```

`move` 在模式里声明取走载荷。条件守卫只读，只有命中的分支取得所有权。独占载荷作为分支结果交给外层接收者，原绑定不再析构该值。单表达式和带花括号的尾表达式都执行相同的移交检查。这里沿用 M11.5 的分支规则，不新增语法或隐式克隆。

| 写法 | 结果 |
|---|---|
| `Ok(move token) => token` | 移交给结果，推荐 |
| `Ok(move token) => { token }` | 同上 |
| `Ok(move token) => move token` | 兼容，第二个 move 可省 |
| `Ok(token) => token.id` | 只读标量字段，载荷留在原所有者 |
| `Ok(token) => token` 或 `Ok(token) => move token` | E0713，不能从借用中取走所有权 |
| `Ok(move token) => { let first = move token; token }` | E0208，不能再次移交 |

读到 E0713 时先确认来源是否属于自己。若只借用了函数参数，保留借用、返回可独立使用的结果，或在确实需要接管所有权时修改参数契约。只有拥有来源时才在模式中写 `move`。如果已注册的 `defer` 还要读取该值，尾部移交也必须被拒绝。

## 验证

使用待测工具链设置 `KOVA_BIN` 后运行 `python3 -m pytest -q tests/cli/test_affine_branch_tail.py`。回归包含 Debug 与优化构建的输出和析构次序、失败守卫后的再次匹配、泛型回调中的容器载荷、活跃清理逻辑、重复消费，以及 JSON 和紧凑 Agent 诊断。编译器与 UI 使用相同的语义。
