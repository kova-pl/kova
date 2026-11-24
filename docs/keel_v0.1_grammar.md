# Keel v0.1 冻结文法规范（EBNF 与 C++ 前端解析契约）

本文档定义 **Keel（龙骨）v0.1** 的完整词法、EBNF 语法、Pratt 运算符优先级表及消歧规则。文法专为 **现代 C++ Stage-0 宿主编译器（`keelc`）** 的单遍、零回溯、多文件并行解析设计。

## 1. 编译器友好设计硬约束

1. **全前缀关键字引导（LL(1) 零回溯）**：所有顶层声明与语句均由唯一关键字或 `@` 注解起始，解析器仅需 1 个 Token 前瞻即可确定语法分支。

2. **上下文无关解析（零符号表依赖）**：采用方括号泛型 `[T]` 与预导入 `Result[T, E]` / `Option[T]`（摒弃 `E!T` 前缀语法与 C++ 尖括号泛型），Parse 阶段完全不依赖类型或符号表，所有 `.keel` 源文件可 100% 并行词法与语法分析。

3. **统一 `@annotation` 前置位**：所有编译期修饰（`@value`、`@view`、`@pure`、`@no_alloc`、`@mgr_policy`、`@mgr_accepts`、`@context_value`、`@cfg`、`@preview`、`@must_use`、`@allow`、`@test`、`@doctest`、`@json`、`@orm`）均采用小写蛇形 `@name(...)` 语法且只附着在声明或字段头部，不污染关键字表。

4. **声明与表达式严格分层**：顶层声明、语句与类型使用递归下降（LL(1)），表达式使用 Pratt Parsing（单遍绑定力表）。

## 2. 词法与关键字表

### 2.1 保留关键字（37 个）

```
package   import    pub       struct    enum      trait     impl
fn        type      comptime  let       mut       move      new
return    if        else      match     for       in        while
break     continue  defer     with      try       catch     orelse
context   true      false     void      dyn       own       as
test      fuzz      bench

```

说明：`value`、`view`、`pure`、`no_alloc`、`cfg`、`preview`、`allow`、`must_use`、`deprecated`、`mgr_policy`、`mgr_accepts`、`context_value` 等均为 `@annotation` 名称，**不占用保留关键字**。

### 2.2 词法单元与自动换行终止（ASI）

```
Ident        ::= ( 'a'..'z' | 'A'..'Z' | '_' ) ( 'a'..'z' | 'A'..'Z' | '0'..'9' | '_' )* ;
IntLit       ::= ( '0x' HexDigits | '0b' BinDigits | '0o' OctDigits | DecDigits ) ( '_' Ident )? ;
FloatLit     ::= DecDigits '.' DecDigits ( ('e'|'E') ('+'|'-')? DecDigits )? ;
StringLit    ::= '"' ( [^"\\] | EscapeSeq )* '"' ;
CharLit      ::= '\'' ( [^'\\] | EscapeSeq ) '\'' ;

LineComment  ::= '//' [^\n]* ;
DocComment   ::= '///' [^\n]* ;
ModComment   ::= '//!' [^\n]* ;
BlockComment ::= '/*' ( BlockComment | . )* '*/' ;   (* 支持嵌套注释 *)

```

**确定性换行语句终止规则（借鉴 Go / Swift，在 Lexer 阶段 O(1) 完成）**：

* 若行尾最后一个有效 Token 属于：`Ident`、字面量、`return`、`break`、`continue`、`)`、`]`、`}`、`void`、`true`、`false`，且下一行不以续行中缀符（`.`、`catch`、`orelse`、`else`）开头，则词法器自动视该换行为语句分隔符（等价于 `;`）。

* 显式分号 `;` 仍受支持，用于单行书写多条语句。

## 3. 完整 EBNF 文法（v0.1 冻结版）

### 3.1 编译单元与导入

```
SourceFile   ::= ModComment* PackageDecl ImportDecl* TopLevelItem* EOF ;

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
                 | TypeAliasDecl )
               | Annotation* TestDecl ;

Visibility   ::= 'pub' ;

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

(* Trait 实现或固有方法块 *)
ImplDecl     ::= 'impl' GenericParams? ( Type 'for' )? Type
                 '{' ImplMember* '}' ;
ImplMember   ::= Annotation* Visibility?
                 ( AssocTypeBind | FnDecl ) ;
AssocTypeBind::= 'type' Ident '=' Type ;

(* 函数声明与签名：返回类型强制显式标注，支持 comptime 修饰 *)
FnDecl       ::= FnSig Block ;
FnSig        ::= 'comptime'? 'fn' Ident GenericParams?
                 '(' ParamList? ')' Type ;
ParamList    ::= Param ( ',' Param )* ','? ;
Param        ::= ParamMode? Ident ( ':' Type )? ;     (* `self` / `mut self` 可省略 `: Type` *)
ParamMode    ::= 'mut' | 'move' ;

TypeAliasDecl::= 'type' Ident GenericParams? '=' Type ;

(* 泛型参数与约束 *)
GenericParams::= '[' GenericParam ( ',' GenericParam )* ','? ']' ;
GenericParam ::= Ident ( ':' TraitBoundList )? ;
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
               | SliceType
               | ImplTraitType
               | DynTraitType
               | FnType
               | TupleType
               | NamedType ;

SliceType    ::= '[' ']' 'mut'? PrimaryType ;
ImplTraitType::= 'impl' TraitBoundList ;
DynTraitType ::= 'own'? 'dyn' TraitBoundList ;
FnType       ::= Annotation* 'fn' '(' TypeList? ')' Type ;
TupleType    ::= '(' ( Type ( ',' Type )* ','? )? ')' ;
NamedType    ::= ModulePath ( '[' TypeList ']' )? ;
TypeList     ::= Type ( ',' Type )* ','? ;

```

### 3.5 语句与代码块

```
Block        ::= '{' Stmt* Expr? '}' ;

Stmt         ::= LetStmt
               | DeferStmt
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
DeferStmt    ::= 'defer' ( Block | Expr ) ;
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

ForStmt      ::= 'comptime'? 'for' Pattern 'in' NoStructExpr Block ;
WhileStmt    ::= 'while' NoStructExpr Block ;

(* 表达式主体由第 4 节 Pratt 绑定力表驱动 *)
Expr         ::= PrefixExpr ( InfixOp Expr | PostfixOp )* ;

PrefixExpr   ::= 'try' Expr
               | 'move' Expr
               | 'new' StructLit
               | ( '-' | '!' | '~' ) Expr
               | ClosureExpr
               | PrimaryExpr ;

ClosureExpr  ::= 'move'? ( '||' | '|' ClosureParams? '|' ) ( Block | Expr ) ;
ClosureParams::= Param ( ',' Param )* ','? ;

PrimaryExpr  ::= Literal
               | 'context'
               | Block
               | IfStmt
               | MatchStmt
               | TupleOrGroupExpr
               | ArrayLit
               | EnumShorthandExpr                    (* 如 .Pending, .Local *)
               | PathOrStructLit ;

EnumShorthandExpr ::= '.' Ident ( '(' CallArgList? ')' )? ;
TupleOrGroupExpr  ::= '(' ( Expr ( ',' Expr )* ','? )? ')' ;
ArrayLit          ::= '[' ( Expr ( ',' Expr )* ','? )? ']' ;

PathOrStructLit   ::= ModulePath ( '[' TypeList ']' )? ( '{' StructFieldInitList? '}' )? ;
StructLit         ::= ModulePath ( '[' TypeList ']' )? '{' StructFieldInitList? '}' ;
StructFieldInitList ::= StructFieldInit ( ',' StructFieldInit )* ( ',' '..' Expr )? ','?
                      | '..' Expr ;
StructFieldInit   ::= Ident ':' Expr ;

PostfixOp    ::= '.' Ident ( '[' TypeList ']' )?
               | '(' CallArgList? ')'
               | '[' Expr ']'
               | 'as' PrimaryType
               | 'orelse' Expr
               | 'catch' ( '|' Ident '|' )? ( Block | Expr ) ;

CallArgList  ::= CallArg ( ',' CallArg )* ','? ;
CallArg      ::= ( Ident ':' )? ( 'mut' | 'move' )? Expr ;

(* 模式匹配 *)
Pattern      ::= '_'
               | Literal
               | 'mut'? Ident
               | '.' Ident ( '(' PatternList? ')' )?
               | ModulePath ( '(' PatternList? ')' )?
               | '(' PatternList? ')' ;
PatternList  ::= Pattern ( ',' Pattern )* ','? ;

```

## 4. Pratt 运算符优先级与结合性表

数值越大优先级越高；`lbp` / `rbp` 可直接映射为 C++ Pratt 解析器的静态查找表。

| 优先级 | 运算符 / 语法形式 | 结合性 | `lbp` | `rbp` | 说明 | 
| ----- | ----- | ----- | ----- | ----- | ----- | 
| 14 | `.field`、`f(...)`、`a[i]`、`as T` | 左结合 | 140 | 141 | 成员访问、调用、索引、显式类型转换 | 
| 13 | 前缀 `-`、`!`、`~`、`try`、`move`、`new` | 右结合 | — | 130 | 一元前缀运算、错误短路、显式移动与堆分配 | 
| 12 | `*`、`/`、`%` | 左结合 | 120 | 121 | 乘除取余（全模式溢出/除零 `trap`） | 
| 11 | `+`、`-`、`++` | 左结合 | 110 | 111 | 加减与字符串/切片拼接 | 
| 10 | `<<`、`>>` | 左结合 | 100 | 101 | 位移（移位越界全模式 `trap`） | 
| 9 | `&` | 左结合 | 90 | 91 | 按位与 | 
| 8 | `^` | 左结合 | 80 | 81 | 按位异或 | 
| 7 | \` | \` | 左结合 | 70 | 71 | 
| 6 | `..`、`..=` | 非结合 | 60 | 61 | 半开区间与闭区间 | 
| 5 | `==`、`!=`、`<`、`<=`、`>`、`>=` | 非结合 | 50 | 51 | 比较运算（禁止链式 `a < b < c`） | 
| 4 | `&&` | 左结合 | 40 | 41 | 逻辑与（短路） | 
| 3 | \` |  | \` | 左结合 | 30 | 
| 2 | `orelse`、`catch` | 左结合 | 20 | 21 | `Option[T]` 惰性解包与 `Result[T, E]` 错误捕获 | 
| 1 | `=`、`+=`、`-=` 等复合赋值 | 语句级 | — | — | 仅作为 `ExprOrAssignStmt`，禁止在表达式内链式赋值 | 

## 5. 关键消歧规则与 C++ 前端实现建议

### 5.1 五大零歧义护栏

1. **方括号 `[T]` 泛型 vs 数组索引 `a[i]`**：

   * 在 `Type` 位置（`:` 后、返回类型、`struct`/`fn`/`impl` 头部），`[` 100% 为泛型参数或切片 `[]T`；

   * 在 `Expr` 位置，紧跟 `(`、`{` 或 `.` 的 `Path[...]` 解析为显式泛型实参（如 `context.get[AuthContext]()`、`Vec[u64] { ... }`），否则解析为数组/切片索引 `arr[i]`，完全不查符号表。

2. **竖线 `|` 三重用途零冲突**：

   * 类型位置（`Result[T, ErrA | ErrB]`）仅解析为错误联合；

   * 表达式起始位置（`|| ...` / `|x| ...`）仅解析为闭包参数；

   * 表达式中缀位置（`a | b`）仅解析为按位或。

3. **结构体字面量 vs 控制流块（`NoStructExpr`）**：

   * 在 `if`、`while`、`match`、`for` 的条件/目标表达式中禁止顶层无括号结构体字面量（与 Rust/Go 相同），`if cond { ... }` 的 `{` 永远确定性地解析为代码块起始。

4. **`Result[T, E]` 彻底消除 `E!T` 前瞻**：

   * `!` 仅保留作为一元逻辑非前缀运算符，返回类型解析纯 LL(1) 无回溯。

5. **赋值不为表达式**：

   * `=` 仅允许出现在语句层，消除 `if a = b` 误写，同时简化控制流图（CFG）构造。

### 5.2 C++ Stage-0 宿主编译器前端数据布局建议

* **词法器**：单遍扫描输出扁平 `std::vector<Token>`（每 Token 8 字节：`TokenKind` + `uint32_t offset/len`），源文本零拷贝切片（`std::string_view`）。

* **AST 与 Arena**：使用连续内存池（Bump/Arena Allocator）按文件分配 AST 节点，节点间使用 `uint32_t NodeId` 索引而非 `std::unique_ptr`，减少缓存未命中并支持解析完单文件后按文件并行执行名称解析与局部类型检查。

* **容错恢复**：在 `Stmt` 边界（关键字或换行终止符）和 `}` 处做同步恢复，保证 IDE / `keel check --format=json` 在未完成代码下仍能产出精准局部诊断。