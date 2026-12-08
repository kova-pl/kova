# 正式语言合同 C1：只读虚拟对象 `bind[T]` 与 `@view struct` 演进契约（v1.0）

- **合同编号**：`kova.contract.vom-readonly-bind.v1`
- **关联专题与工单**：PSC 02 `T4` · `P-KOV-137`（`KOV-1216`, `KOV-1217`–`1221`, `KOV-1226`, `KOV-1227`）
- **裁决状态**：**Adopt（局部只读 + 模块内受限静态 shape 特化子集）**；可变投影与跨挂起视图 **Unsupported（留 M5）**

## 1. 表面语法（冻结 EBNF）

```ebnf
BindExpr      ::= "bind" "[" TypePath "]" "(" [ BindFieldList [ "," ] ] ")"
BindFieldList ::= BindField ( "," BindField )*
BindField     ::= Ident ":" Expr
                | Ident              (* 同名简写 `x` 等价于 `x: x` *)
```

## 2. 字段槽位分类与语义诚实法则（KOV-1217 / KOV-1220）

- **静态位置路径**（`local`、`a.b.c`、`arr[CONST]`、`nested_bind.f`）-> `Bound(Place)`：**0 分配、0 拷贝**，`vom_canonical_place` 展平至根 `Place`，通过 `HirCfgLoan.init_expr_slot` 一次激活全部只读贷款。
- **值右值表达式**（`clone(x)`、字面量、函数返回值、`move y`）-> `Owned(Value)`：存入当前栈帧匿名临时槽，不在源对象保留借用；在 `bind` 绑定离开词法作用域（含 `Err`/取消退栈）时按字段声明**逆序**析构。

## 3. 目标类型准入与 `@invariant` 封条（KOV-1217 / KOV-1220）

1. 目标类型 `T` 必须是非 `@unique`、非 `dyn` 的具名 `struct`（违反报 `E0935`）。
2. 所有字段必须完整初始化（或使用 `@pure`/`@comptime` 字段默认值）；未知或重复字段报 `E0935`。
3. 跨包绑定含私有字段或声明了 `@invariant(...)` 封条的 `T` 时一律报 `E0935`，禁止绕过受检构造函数。

## 4. 权限、失活、调用 ABI 与 `@view struct` 切换（`E0930`–`E0935`, `W0936`）

- `E0930`：禁止写 `data.f`、取 `mut` 引用或从 `Bound(Place)` 执行 `move`。
- `E0931`：存活期禁止写重叠源路径（精确路径、祖先前缀、后代子路径）；不相交兄弟字段放行。
- `E0932`：存活期禁止对源根执行 `move`、`destroy` 或容器扩容/重分配。
- `E0933`：**严禁隐式拷贝拼装栈上连续 DTO**；仅模块内静态只读函数（不取整对象地址、无 FFI、叶子槽位 `<= 8`、单函数特化形状 `<= 4`）允许零复制静态 shape 特化；跨包不透明调用、`dyn`、函数指针、返回值、装入容器、跨 `task.spawn`/挂起点一律报 `E0933` 并提示 `data.materialize()`。
- `E0934`：不透明 `ref` 根与 `mut` 参数可能别名时保守闭合。
- `@view struct` 演进（`KOV-1216`）：M2 阶段上线 `bind[T]` 并对用户自定义 `@view struct` 发迁移提示 `W0936`；`v1.0` Freeze 退役用户自定义 `@view struct`（仅保留底层 `Slice[T]`/`Str`/`StringView16` 原语）。
