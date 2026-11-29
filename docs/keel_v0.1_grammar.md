# Keel 冻结文法规范（v0.1 基准 · v1.0 模态内核对齐）

本文档定义 **Keel（龙骨）** 的完整词法、EBNF 语法、Pratt 运算符优先级表及消歧规则。文法专为 **Stage-1 纯 Keel 自举前端（权威演进）** 与冻结的 C++ Stage-0 引导种子的单遍、零回溯、多文件并行解析设计，并已同步对齐 **[v1.0 世界分级模态内核最终规范](design/v1-modal-kernel.md)**。

## 1. 编译器友好设计硬约束

1. **前缀引导与最小前瞻（LL(1) 零回溯主干）**：绝大多数顶层声明与语句由前缀关键字或 `@` 注解起始；表达式、中性方括号后缀消歧与行末分隔规则（ASI）在 Pratt 解析与第 5.1 节边界下协同工作。

2. **上下文无关解析（零符号表依赖）**：采用方括号泛型 `[T]`（含受限常量泛型 `[T, const N: usize]`）与预导入 `Result[T, E]` / `Option[T]`（可失败结果类型仅写作 `Result[T, E]`，**`E!T` 与 `T ! E` 均非受支持表层语法**；亦摒弃 C++ 尖括号泛型），Parse 阶段完全不依赖类型或符号表，所有 `.keel` 源文件可 100% 并行词法与语法分析。

3. **统一 `@annotation` 前置位**：所有编译期修饰（`@unique`、`@view`、`@borrow`、`@pure`、`@no_alloc`、`@no_suspend`、`@effects_of`、`@derive`、`@mgr_policy`、`@mgr_accepts`、`@cfg`、`@preview`、`@must_use`、`@allow`、`@test`、`@doctest`、`@additive`、`@json`、`@orm`；已移除 `@value`、`@may_suspend` 与 `@context_value`）均采用小写蛇形 `@name(...)` 语法且只附着在声明、字段、语句或类型头部，不污染关键字表。

4. **声明与表达式严格分层**：顶层声明、语句与类型使用递归下降（LL(1)），表达式使用 Pratt Parsing（单遍绑定力表）。

## 2. 词法与关键字表

### 2.1 保留关键字（44 个，v1.0 收敛版）

```
package   import    pub       struct    enum      trait     impl
fn        type      const     comptime  let       mut       move
new       return    if        else      match     for       in
while     break     continue  defer     errdefer  using     with
select    try       catch     orelse    context   extern    unsafe
true      false     void      dyn       own       as        ref
frozen    test      fuzz      bench
```

说明：
* **v1.0 新增/显式收敛**：新增 `using`（移动撤防线性资源槽位）与 `errdefer`（仅在错误/取消/`trap` 路径触发的回滚块），并将模态引用三点格中的 `ref` 与 `frozen`（`ref mut T` / `ref frozen T` / `ref T`）纳入规范类型前缀。
* **v1.0 移除**：正式移除早期草案中的 `gen` 与 `yield`（无栈生成器砍除，统一由 MVS `Iterator` 与有栈协程通道承担，参见 [v1.0 最终架构规范](design/v1-modal-kernel.md)）。
* `unique`、`view`、`borrow`、`pure`、`no_alloc`、`no_suspend`、`effects_of`、`derive`、`cfg`、`preview`、`allow`、`must_use`、`deprecated`、`mgr_policy`、`mgr_accepts`、`additive` 等均为 `@annotation` 名称，**不占用保留关键字**。

### 2.2 词法单元与自动换行终止（ASI）

```
Ident         ::= ( 'a'..'z' | 'A'..'Z' | '_' ) ( 'a'..'z' | 'A'..'Z' | '0'..'9' | '_' )* ;
IntLit        ::= ( '0x' HexDigits | '0b' BinDigits | '0o' OctDigits | DecDigits ) ( '_' Ident )? ;
FloatLit      ::= DecDigits '.' DecDigits ( ('e'|'E') ('+'|'-')? DecDigits )? ;
StringLit     ::= '"' ( [^"\\] | EscapeSeq )* '"' ;
TaggedStrLit  ::= Ident '"' ( [^"\\{] | EscapeSeq | '{' Expr '}' )* '"' ; (* f"..." / sql"..." / log"..." *)
CharLit       ::= '\'' ( [^'\\] | EscapeSeq ) '\'' ;

LineComment   ::= '//' [^\n]* ;
DocComment    ::= '///' [^\n]* ;
ModComment    ::= '//!' [^\n]* ;
BlockComment  ::= '/*' ( BlockComment | . )* '*/' ;   (* 支持嵌套注释 *)
```

**确定性换行语句终止规则（借鉴 Go / Swift，在 Lexer 阶段 O(1) 完成）**：

* 若行尾最后一个有效 Token 属于：`Ident`、字面量、`return`、`break`、`continue`、`)`、`]`、`}`、`void`、`true`、`false`，且下一行不以续行中缀符（`.`、`catch`、`orelse`、`else`）开头，则词法器自动视该换行为语句分隔符（等价于 `;`）。

* 显式分号 `;` 仍受支持，用于单行书写多条语句。

**插值字面量词法模式与定界符（Interpolating Literal Modes & Delimiters）**：

* 字面量文本部分沿用标准字符串转义，插值标签内以 `{{` / `}}` 表示字面花括号；单个 `{` 立即切换至常规表达式词法器与 Pratt 解析器。
* 在插值空洞嵌套深度为 0 时，`}` 闭合当前空洞，`:` 进入标签专属格式说明符词法模式（若该标签允许格式说明）；表达式内部的字符串与成对括号各自拥有独立定界符。
* 表达式内部保留常规 ASI 规则，但在字面量片段与空洞边界处抑制合成语句终止符；未闭合括号、空空洞或不支持的格式说明符必须在精确源码跨度处报错（语义求值见 [语言规范 §5.1](keel_v0.1_language_spec.md#51-%E9%9A%90%E5%BC%8F%E4%B8%8A%E4%B8%8B%E6%96%87implicit-context%E7%BB%93%E6%9E%84%E5%8C%96%E4%BE%9D%E8%B5%96%E6%B3%A8%E5%85%A5%E4%B8%8E%E5%88%86%E7%BA%A7%E4%BD%9C%E7%94%A8%E5%9F%9F)）。

## 3. 完整 EBNF 文法（v0.1 冻结版）

### 3.1 编译单元与导入

```
SourceFile   ::= Annotation* ModComment* PackageDecl ImportDecl* TopLevelItem* EOF ;

PackageDecl  ::= 'package' ModulePath ;
ImportDecl   ::= 'import' ModulePath ( '.' '{' ImportItem ( ',' ImportItem )* ','? '}' )? ;
ImportItem   ::= Ident ( 'as' Ident )? ;
ModulePath   ::= Ident ( '.' Ident )* ;

TopLevelItem ::= Annotation* Visibility?
                 ( StructDecl
                 | EnumDecl
                 | TraitDecl
                 | ImplDecl
                 | FnDecl
                 | ExternFnDecl
                 | ConstDecl
                 | TypeAliasDecl )
               | Annotation* TestDecl ;

Visibility   ::= 'pub' ;
ConstDecl    ::= 'const' Ident ( ':' Type )? '=' Expr ;
```

### 3.2 大一统编译期注解（`@annotation`）

```
Annotation   ::= '@' ModulePath ( '(' AnnotArgList? ')' )? ;
AnnotArgList ::= AnnotArg ( ',' AnnotArg )* ','? ;
AnnotArg     ::= ( Ident ':' )? Expr ;
```

### 3.3 顶层类型、Trait、实现与函数声明

```
(* 结构体：支持 Trait 派生列表 `: Json, CopyFrom` *)
StructDecl   ::= 'struct' Ident GenericParams? ( ':' TraitBoundList )?
                 '{' FieldDeclList? '}' ;
FieldDeclList::= FieldDecl ( ',' FieldDecl )* ','? ;
FieldDecl    ::= Annotation* Visibility? Ident ':' Type ( '=' Expr )? ;

(* 代数枚举（ADT）：支持无载荷、位置载荷与命名载荷 *)
EnumDecl     ::= 'enum' Ident GenericParams? ( ':' TraitBoundList )?
                 '{' VariantList? '}' ;
VariantList  ::= Variant ( ',' Variant )* ','? ;
Variant      ::= Annotation* Ident ( '(' VariantFields? ')' )? ;
VariantFields::= VariantField ( ',' VariantField )* ','? ;
VariantField ::= ( Ident ':' )? Type ;

(* Trait 声明：支持关联类型、comptime 方法与默认实现 *)
TraitDecl    ::= 'trait' Ident GenericParams? ( ':' TraitBoundList )?
                 '{' TraitMember* '}' ;
TraitMember  ::= Annotation*
                 ( AssocTypeDecl
                 | FnSig ( Block | ';' )? ) ;
AssocTypeDecl::= 'type' Ident ( ':' TraitBoundList )? ( '=' Type )? ;

(* Trait 实现或固有方法块；支持 `unsafe impl Send for T` *)
ImplDecl     ::= 'unsafe'? 'impl' GenericParams? ( Type 'for' )? Type
                 '{' ImplMember* '}' ;
ImplMember   ::= Annotation* Visibility?
                 ( AssocTypeBind | FnDecl ) ;
AssocTypeBind::= 'type' Ident '=' Type ;

(* 函数声明：统一强制显式 `-> T` / `-> void` 返回类型，支持 @borrow(...) 与 @effects_of(f) *)
(* 注：v1.0 已移除早期草案的 `gen fn` / `yield` 语法。 *)
FnDecl       ::= FnSig Block ;
ExternFnDecl ::= 'extern' StringLit? FnSig ;
FnSig        ::= 'comptime'? 'fn' Ident GenericParams?
                 '(' ParamList? ')' ReturnType ;
ReturnType   ::= Annotation* '->' Type ;
ParamList    ::= Param ( ',' Param )* ','? ;
Param        ::= ParamMode? Ident ( ':' Type )? ;     (* `self` / `mut self` / `move self` 可省略 `: Type` *)
ParamMode    ::= 'mut' | 'move' ;

TypeAliasDecl::= 'type' Ident GenericParams? '=' Type ;

(* 泛型参数与受限常量泛型约束，如 `[T: CopyFrom, const N: usize]` *)
GenericParams::= '[' GenericParam ( ',' GenericParam )* ','? ']' ;
GenericParam ::= 'const' Ident ':' Type
               | Ident ( ':' TraitBoundList )? ;
TraitBoundList::= Type ( '+' Type )* ;

(* 测试、模糊测试、基准与确定性仿真声明 *)
TestDecl     ::= ( 'test' ( '.' 'sim' )? | 'fuzz' | 'bench' )
                 StringLit ( '(' ParamList? ')' )?
                 ( 'with' '(' WithBindingList ')' )?
                 Block ;
```

### 3.4 类型文法（LL(1) 零歧义）

```
(* 顶层类型允许 `|` 错误联合，例如 Result[Receipt, OrderErr | DbErr] *)
Type         ::= PrimaryType ( '|' PrimaryType )* ;

PrimaryType  ::= 'void'
               | SliceOrArrayType
               | RefType
               | PtrType
               | ImplTraitType
               | DynTraitType
               | FnType
               | TupleType
               | NamedType ;

(* 切片 `[]T` / `[]mut T`、定长值数组 `[N]T` 与 v1.0 三点模态引用格 `ref mut T` / `ref frozen T` / `ref T` *)
SliceOrArrayType ::= '[' ( IntLit | ModulePath )? ']' 'mut'? PrimaryType ;
RefType          ::= 'ref' ( 'mut' | 'frozen' )? PrimaryType ;
PtrType          ::= '*' ( 'const' | 'mut' )? PrimaryType ;
ImplTraitType    ::= 'impl' TraitBoundList ;
DynTraitType     ::= 'own'? 'dyn' TraitBoundList ;

(* 高阶函数与闭包类型：fn(A) -> B <: fn mut(A) -> B <: fn move(A) -> B *)
FnType           ::= Annotation* 'fn' ( 'mut' | 'move' )? '(' TypeOrConstList? ')' ReturnType ;
TupleType        ::= '(' ( Type ( ',' Type )* ','? )? ')' ;
NamedType        ::= ModulePath ( '[' TypeOrConstList ']' )? ;
TypeOrConstList  ::= TypeOrConstArg ( ',' TypeOrConstArg )* ','? ;
TypeOrConstArg   ::= IntLit | CharLit | 'true' | 'false' | Type ;
```

### 3.5 语句与代码块

```
Block        ::= '{' Stmt* Expr? '}' ;

Stmt         ::= LetStmt
               | UsingStmt
               | DeferStmt
               | ErrDeferStmt
               | WithStmt
               | ReturnStmt
               | BreakStmt
               | ContinueStmt
               | IfStmt
               | MatchStmt
               | ForStmt
               | WhileStmt
               | ExprOrAssignStmt ;

LetStmt      ::= 'let' 'mut'? Pattern ( ':' Type )? '=' Expr ;
(* 移动撤防的线性资源槽位：正常出块或异常退出自动清理；一旦 `move` 转出即自动撤防，杜绝 defer 与 move 冲突 *)
UsingStmt    ::= 'using' 'mut'? Pattern ( ':' Type )? '=' Expr ;
DeferStmt    ::= 'defer' ( Block | Expr ) ;
(* 仅当所在作用域经由 Err / 取消 / 受控 trap 非正常退出时按 LIFO 逆序执行 *)
ErrDeferStmt ::= 'errdefer' ( Block | Expr ) ;
WithStmt     ::= 'with' '(' WithBindingList ')' Block ;
WithBindingList ::= WithBinding ( ',' WithBinding )* ','? ;
WithBinding  ::= ( Ident ':' )? Expr ;

ReturnStmt   ::= 'return' Expr? ;
BreakStmt    ::= 'break' Expr? ;
ContinueStmt ::= 'continue' ;

ExprOrAssignStmt ::= Expr ( AssignOp Expr )? ;
AssignOp     ::= '=' | '+=' | '-=' | '*=' | '/=' | '%=' | '&=' | '|=' | '^=' | '<<=' | '>>=' ;
```

### 3.6 控制流、模式匹配与表达式（Pratt 解析）

```
IfStmt       ::= 'if' ( 'let' Pattern '=' Expr | NoStructExpr ) Block
                 ( 'else' ( IfStmt | Block ) )? ;

MatchStmt    ::= 'match' NoStructExpr '{' MatchArm* '}' ;
MatchArm     ::= Pattern ( 'if' Expr )? '=>' ( Block | Expr ','? ) ;

SelectExpr   ::= 'select' 'biased'? '{' SelectArm* '}' ;   (* `biased` 为上下文关键字 *)
SelectArm    ::= SelectPat '=>' ( '|' Ident '|' )? ( Block | Expr ','? ) ;
SelectPat    ::= 'canceled' | Ident '(' CallArgList? ')' ;   (* `canceled` 在此处为上下文关键字 *)

ForStmt      ::= 'comptime'? 'for' 'try'? Pattern 'in' NoStructExpr Block ;
WhileStmt    ::= 'while' NoStructExpr Block ;

(* 表达式主体由第 4 节 Pratt 绑定力表驱动；`orelse`/`catch` 为低优先级左结合恢复中缀，非紧绑定后缀 *)
Expr         ::= PrefixExpr ( InfixOp Expr | PostfixOp | RecoveryOp )* ;

PrefixExpr   ::= 'try' Expr
               | 'move' Expr
               | 'new' ( '(' Expr ')' )? StructLit
               | 'unsafe' Block
               | ( '-' | '!' | '~' ) Expr
               | ClosureExpr
               | PrimaryExpr ;

ClosureExpr  ::= 'move'? ( '||' | '|' ClosureParams? '|' ) ( Block | Expr ) ;
ClosureParams::= Param ( ',' Param )* ','? ;

PrimaryExpr  ::= Literal
               | TaggedStrLit
               | 'context'
               | WithStmt
               | Block
               | IfStmt
               | MatchStmt
               | SelectExpr
               | TupleOrGroupExpr
               | ArrayLit
               | EnumShorthandExpr                    (* 如 .Pending, .Local *)
               | PathOrStructLit ;

EnumShorthandExpr ::= '.' Ident ( '(' CallArgList? ')' )? ;
TupleOrGroupExpr  ::= '(' ( Expr ( ',' Expr )* ','? )? ')' ;
ArrayLit          ::= '[' ( Expr ( ',' Expr )* ','? )? ']' ;

PathOrStructLit   ::= ModulePath ( '[' TypeOrConstList ']' )? ( '{' StructFieldInitList? '}' )? ;
StructLit         ::= ModulePath ( '[' TypeOrConstList ']' )? '{' StructFieldInitList? '}' ;
StructFieldInitList ::= StructFieldInit ( ',' StructFieldInit )* ( ',' '..' Expr )? ','?
                      | '..' Expr ;
StructFieldInit   ::= Ident ':' Expr ;

PostfixOp    ::= '.' Ident ( '[' TypeOrConstList ']' )?
               | '(' CallArgList? ')'
               | '[' Expr ']'
               | 'as' PrimaryType ;

RecoveryOp   ::= 'orelse' Expr
               | 'catch' ( '|' Ident '|' )? ( Block | Expr ) ;

CallArgList  ::= CallArg ( ',' CallArg )* ','? ;
CallArg      ::= ( Ident ':' )? ( 'mut' | 'move' )? Expr ;

(* 模式匹配唯一规范产生式（§3.5 LetStmt 与 §3.6 IfStmt/MatchArm/ForStmt 共享；语义见语言规范 §5.2） *)
(* 因子化分解 `mut Ident` 与 `ModulePath` 起始模式，消除同一前瞻集合上的重复入口 *)
Pattern          ::= PatternAtom ( '|' PatternAtom )* ;
PatternAtom      ::= '_'
                   | Literal
                   | 'mut' Ident
                   | '.' Ident ( '(' PatternList? ')' )?
                   | ModulePath ( '{' FieldPatternList? '}' | '(' PatternList? ')' )?
                   | '[' SlicePatternList? ']'
                   | '(' PatternList? ')' ;
FieldPatternList ::= FieldPattern ( ',' FieldPattern )* ( ',' '..' )? ','?
                   | '..' ;
FieldPattern     ::= Ident ( ':' Pattern )? ;
SlicePatternList ::= SlicePatElem ( ',' SlicePatElem )* ','? ;
SlicePatElem     ::= '..' | Pattern ;
PatternList      ::= Pattern ( ',' Pattern )* ','? ;
```

模式边界说明：在 `match` 分支起始或带模式语句中启用专用模式入口（`[` 起始切片模式，`ModulePath` 后 `{` 起始具名字段模式）；`|` 仅在最低模式优先级连接备选分支，守卫 `if` 或 `=>` 立即结束当前模式；结构体字段与切片元素内部以 `,` 或闭合定界符分隔（切片模式中至多允许一个 `..` 剩余段）。

## 4. Pratt 运算符优先级与结合性表

数值越大优先级越高；`lbp` / `rbp` 可直接映射为 C++ / Keel Pratt 解析器的静态查找表。自定义类型仅允许通过实现 `std.ops` 封闭标准 Trait 重载表中既有运算符（禁止发明自定义运算符符号，禁止隐式 `Deref` 转换链）。

| 优先级 | 运算符 / 语法形式 | 结合性 | `lbp` | `rbp` | 说明与关联协议 |
| ----- | ----- | ----- | ----- | ----- | ----- |
| 14 | `.field`、`f(...)`、`a[i]`、`as T` | 左结合 | 140 | 141 | 成员访问、调用、`Index`/`IndexMut`（越界全模式 `trap`）、标量/裸指针 `as` 强转 |
| 13 | 前缀 `-`、`!`、`~`、`try`、`move`、`new` | 右结合 | — | 130 | `Neg`/`Not`、错误短路、显式移动与堆分配 |
| 12 | `*`、`/`、`%` | 左结合 | 120 | 121 | `Mul`/`Div`/`Rem`（整数全模式溢出/除零 `trap`） |
| 11 | `+`、`-`、`++` | 左结合 | 110 | 111 | `Add`/`Sub` 与专用不可变字符串/切片拼接 `++` |
| 10 | `<<`、`>>` | 左结合 | 100 | 101 | `Shl`/`Shr`（移位越界全模式 `trap`） |
| 9 | `&` | 左结合 | 90 | 91 | `BitAnd` 按位与 |
| 8 | `^` | 左结合 | 80 | 81 | `BitXor` 按位异或 |
| 7 | `\|` | 左结合 | 70 | 71 | `BitOr` 按位或 |
| 6 | `..`、`..=` | 非结合 | 60 | 61 | 半开区间与闭区间 |
| 5 | `==`、`!=`、`<`、`<=`、`>`、`>=` | 非结合 | 50 | 51 | `@pure` `Eq` / `Ord` 比较运算（禁止链式 `a < b < c`） |
| 4 | `&&` | 左结合 | 40 | 41 | 逻辑与（短路） |
| 3 | `\|\|` | 左结合 | 30 | 31 | 逻辑或（短路） |
| 2 | `orelse`、`catch` | 左结合 | 20 | 21 | `Option[T]` 惰性解包与 `Result[T, E]` 错误捕获 |
| 1 | `=`、`+=`、`-=` 等复合赋值 | 语句级 | — | — | 仅作为 `ExprOrAssignStmt`，禁止在表达式内链式赋值 |

## 5. 关键消歧规则与前端实现建议

### 5.1 六大零歧义护栏

1. **方括号 `[T, N]` 泛型 / `[N]T` 定长数组 vs 中性后缀 `a[b]`（Neutral Bracket Suffix Resolution Boundary）**：
   * 在 `Type` 位置（`:` 后、返回类型、`struct`/`fn`/`impl` 头部），`[` 100% 为泛型参数、切片 `[]T` 或定长数组 `[N]T`（且 `[N]T` 禁止算术表达式 `N + 1`，单 Token 即可闭合 `]`）；
   * 在 `Expr` 后缀位置，`a[b]` 统一先解析为**中性方括号后缀节点**（保留逗号分隔与实参边界），**不查符号表**，也不因为后续出现 `(` 就强制判定为泛型调用（因为被索引的可调用表 `table[i](x)` 同样合法）；待 Sema 取得名称与类型信息后再分阶段消歧为泛型实参或下标索引，若两种解释均合法则报歧义诊断（涵盖 `F[N](x)`、`table[i](x)`、混合类型/常量实参、嵌套后缀与紧邻 `]` 的 ASI 测试）。

2. **函数类型三档调用权限 `fn` / `fn mut` / `fn move` 零回溯**：
   * 类型位置的 `fn` 后紧接可选的 `mut` 或 `move` 关键字即唯一确定闭包调用契约（`fn(A) -> B <: fn mut(A) -> B <: fn move(A) -> B`），与表达式位置的闭包字面量 `|a| ...` / `move |a| ...` 零语法冲突。

3. **竖线 `|` 三重用途零冲突**：
   * 类型位置（`Result[T, ErrA | ErrB]`）仅解析为错误联合；
   * 表达式起始位置（`|| ...` / `|x| ...`）仅解析为闭包参数；
   * 表达式中缀位置（`a | b`）仅解析为按位或。

4. **结构体字面量 vs 控制流块（`NoStructExpr`）**：
   * 在 `if`、`while`、`match`、`for` 的条件/目标表达式中禁止顶层无括号结构体字面量（与 Rust/Go 相同），`if cond { ... }` 的 `{` 永远确定性地解析为代码块起始。

5. **`Result[T, E]` 彻底消除 `E!T` 与 `T ! E` 前瞻**：
   * 可失败结果类型仅写作 `Result[T, E]`（`E!T`、`T ! E` 及后缀 `?` 均不受支持）；`!` 仅保留作为一元逻辑非前缀运算符，返回类型解析纯 LL(1) 无回溯；返回借用视图注解 `@borrow(p)` 直接挂载在 `ReturnType` 前置注解位。
   * 恢复运算符 `orelse` / `catch` 归属低优先级左结合 `RecoveryOp`：`try` 向上传播 `Result`，`catch` 消费 `Result`，`orelse` 为 `Option` 提供回退，且仅执行被选中的回退分支；`try f() catch h` 结合为 `(try f()) catch h`，外层 `catch` 仍要求左侧为 `Result`。

6. **赋值不为表达式**：
   * `=` 仅允许出现在语句层，消除 `if a = b` 误写，同时简化控制流图（CFG）构造。

### 5.2 C++ Stage-0 / Keel Stage-1 前端数据布局建议

* **词法器**：单遍扫描输出扁平 `Token` 数组（每 Token 8 字节：`TokenKind` + `uint32_t offset/len`），源文本零拷贝切片。
* **AST 与 Arena**：使用连续内存池按文件分配 AST 节点（或在不可变树场景使用内部 RC 不可变存储），减少缓存未命中并支持解析完单文件后按文件并行执行名称解析与局部类型检查。
* **容错恢复**：在 `Stmt` 边界（关键字或换行终止符）和 `}` 处做同步恢复，保证 IDE / `keel check --format=json` 在未完成代码下仍能产出精准局部诊断。