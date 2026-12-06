# Kovar 文法规范（v0.1 基准 · v0.4.2 语法统一）

本文档定义 Kovar 的词法、EBNF 和 Pratt 绑定力。语法以 [RFC-0012](rfcs/0012-syntax-unification.md) 的 v0.4.2 裁决为准，当前实现及兼容拼写见该 RFC 第 7 节。内存与运行时语义沿用[模态内核规范](design/v1-modal-kernel.md)。

## 1. 编译器友好设计硬约束

1. **前缀引导与最小前瞻（LL(1) 零回溯主干）**：绝大多数顶层声明与语句由前缀关键字或 `@` 注解起始；表达式、中性方括号后缀消歧与行末分隔规则（ASI）在 Pratt 解析与第 5.1 节边界下协同工作。

2. **上下文无关解析（零符号表依赖）**：采用方括号泛型 `[T]`（含受限常量泛型 `[T, const N: usize]`）与预导入 `Result[T, E]` / `Option[T]`（可失败结果类型仅写作 `Result[T, E]`，**`E!T` 与 `T ! E` 均非受支持表层语法**；亦摒弃 C++ 尖括号泛型），Parse 阶段完全不依赖类型或符号表，所有 `.keel` 源文件可 100% 并行词法与语法分析。

3. **声明关键字与前置注解**　改变签名、调用 ABI、可见性或执行方式的修饰写作关键字（如 `pub`、`extern "C"`、`async`）。编译契约、优化提示与宿主发现使用小写蛇形 `@name(...)`，附着规则见 §3.2。

4. **声明与表达式严格分层**：顶层声明、语句与类型使用递归下降（LL(1)），表达式使用 Pratt Parsing（单遍绑定力表）。

## 2. 词法与关键字表

### 2.1 关键字分类

下表是 Lexer 与格式化器的共同规范，46 词由 40 个全局保留字与 6 个上下文关键字组成。

| 分类 | 拼写 |
| --- | --- |
| 全局保留字（40） | `package`、`import`、`pub`、`struct`、`enum`、`trait`、`impl`、`fn`、`type`、`const`、`comptime`、`let`、`mut`、`move`、`new`、`return`、`if`、`else`、`match`、`for`、`in`、`while`、`break`、`continue`、`defer`、`errdefer`、`with`、`select`、`try`、`catch`、`context`、`extern`、`async`、`unsafe`、`true`、`false`、`void`、`dyn`、`own`、`ref` |
| 上下文关键字（6） | `as`（导入别名及现有显式转换位置）、`using`（`using let`）、`frozen`（`ref frozen`）、`lazy`（`lazy import`）、`biased`（`select biased`）、`canceled`（`select` 取消分支） |
| 模板标签 | `f`、`sql`、`cmd`、`log`，仅紧贴起始双引号时进入模板词法模式 |
| 退役拼写 | `orelse`、后缀 `?`、`++`、`::`、`catch \|e\|`、`=> \|v\|`、`test` / `fuzz` / `bench` 专用声明。后三个词释放为普通标识符，注解名仍由编译器保留 |
| 历史拼写 | `gen fn` 与 `yield` 已从模态内核移除。迭代与挂起分别使用 `Iterator`、有栈协程与通道 |

### 2.2 词法单元与自动换行终止（ASI）

```
Ident         ::= ( 'a'..'z' | 'A'..'Z' | '_' ) ( 'a'..'z' | 'A'..'Z' | '0'..'9' | '_' )* ;
IntLit        ::= ( '0x' HexDigits | '0b' BinDigits | '0o' OctDigits | DecDigits ) ( '_' Ident )? ;
FloatLit      ::= DecDigits '.' DecDigits ( ('e'|'E') ('+'|'-')? DecDigits )? ;
StringLit     ::= '"' ( [^"\\] | EscapeSeq )* '"' ;
TemplateTag   ::= 'f' | 'sql' | 'cmd' | 'log' ;
TaggedStrLit  ::= TemplateTag '"' ( [^"\\{] | EscapeSeq | '{' Expr '}' )* '"' ; (* 标签与引号之间无空白 *)
CharLit       ::= '\'' ( [^'\\] | EscapeSeq ) '\'' ;

LineComment   ::= '//' [^\n]* ;
DocComment    ::= '///' [^\n]* ;
ModComment    ::= '//!' [^\n]* ;
BlockComment  ::= '/*' ( BlockComment | BlockCommentChar )* '*/' ;
(* BlockCommentChar 消费一个字符，当前位置不得以 /* 或 */ 起始。 *)
```

块注释按深度配对，可任意嵌套。注释内部的换行保留物理行号，文件结束仍有未匹配的开分隔符时报错。运算符按最长匹配识别 `?.` 和 `??`，单独的 `?` 仅供迁移期兼容。

**自动换行终止（ASI）分两层**

1. Lexer 保留 token 的物理行号。显式分号 `;` 直接分隔语句，普通换行由解析器结合当前语法位置判断。
2. Pratt 循环用行边界阻断一般跨行中缀，已形成左操作数时允许下一行以 `catch` 或 `??` 续接。当前 Stage-1 例外为 `catch` 和 `orelse`。语句解析器另行处理 `else` 等结构续接。

**插值字面量词法模式与定界符（Interpolating Literal Modes & Delimiters）**：

* 字面量文本部分沿用标准字符串转义，插值标签内以 `{{` / `}}` 表示字面花括号；单个 `{` 立即切换至常规表达式词法器与 Pratt 解析器。
* 在插值空洞嵌套深度为 0 时，`}` 闭合当前空洞，`:` 进入标签专属格式说明符词法模式（若该标签允许格式说明）；表达式内部的字符串与成对括号各自拥有独立定界符。
* 表达式内部保留常规 ASI 规则，但在字面量片段与空洞边界处抑制合成语句终止符；未闭合括号、空空洞或不支持的格式说明符必须在精确源码跨度处报错（语义求值见 [语言规范 §5.1](keel_v0.1_language_spec.md#51-%E9%9A%90%E5%BC%8F%E4%B8%8A%E4%B8%8B%E6%96%87implicit-context%E7%BB%93%E6%9E%84%E5%8C%96%E4%BE%9D%E8%B5%96%E6%B3%A8%E5%85%A5%E4%B8%8E%E5%88%86%E7%BA%A7%E4%BD%9C%E7%94%A8%E5%9F%9F)）。

## 3. EBNF 文法

### 3.1 编译单元与导入

```
SourceFile   ::= ModComment* Annotation* PackageDecl ImportDecl* TopLevelItem* EOF ;

PackageDecl  ::= 'package' ModulePath ;
ImportDecl   ::= 'lazy'? 'import' ModulePath ( '.' '{' ImportItem ( ',' ImportItem )* ','? '}' )? ;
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
                 | TypeAliasDecl
                 | ContextKeyDecl ) ;

Visibility   ::= 'pub' ;
ConstDecl    ::= 'const' Ident ( ':' Type )? '=' Expr ;
ContextKeyDecl ::= 'let' Ident ':' NamedType '=' NamedType '{' '}' ;
(* 上下文键必须为不可变 Key[T]，初始化类型须相同。 *)
```

### 3.2 大一统编译期注解（`@annotation`）

```
Annotation   ::= '@' ModulePath ( '(' AnnotArgList? ')' )? ;
AnnotArgList ::= AnnotArg ( ',' AnnotArg )* ','? ;
AnnotArg     ::= ( Ident ':' )? Expr ;
```

`Annotation*` 表示垂直前缀栈。若有 `///` 文档注释，放在注解上方。每个注解占独立一行，注解之间及最后一项与目标之间无空行。若附着于函数类型，注解栈紧贴其 `fn` 或 `extern` 头。解析器保留同一行的注解和目标以便恢复解析后诊断，`keelc fmt` 自动拆行。可附着目标及注解语义见[注解规范](keel_v0.1_annotations_spec.md#12-词法文法与统一前缀附着规则)。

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

(* 函数声明用显式 -> T / -> void。@test、@fuzz、@bench 附着于普通 FnDecl。 *)
FnDecl       ::= FnSig Block ;
ExternFnDecl ::= ExternC FnSig Block? ;
ExternC      ::= 'extern' '"C"' ;
FnSig        ::= ( 'comptime' | 'async' )? 'fn' Ident GenericParams?
                 '(' ParamList? ')' ReturnType ;
ReturnType   ::= '->' Type ;
ParamList    ::= Param ( ',' Param )* ','? ;
Param        ::= ParamMode? Ident ( ':' Type )? ;     (* `self` / `mut self` / `move self` 可省略 `: Type` *)
ParamMode    ::= 'mut' | 'move' ;

TypeAliasDecl::= 'type' Ident GenericParams? '=' Type ;

(* 泛型参数与受限常量泛型约束，如 `[T: CopyFrom, const N: usize]` *)
GenericParams::= '[' GenericParam ( ',' GenericParam )* ','? ']' ;
GenericParam ::= 'const' Ident ':' Type
               | Ident ( ':' TraitBoundList )? ;
TraitBoundList::= Type ( '+' Type )* ;

```

声明头按 `pub extern "C" async fn` 的顺序组合修饰符，语义检查负责约束合法组合。`extern "c"` 在迁移期是带告警的兼容别名。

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
FnType           ::= Annotation* ExternC? 'fn' ( 'mut' | 'move' )? '(' FnTypeParamList? ')' ReturnType ;
FnTypeParamList  ::= FnTypeParam ( ',' FnTypeParam )* ','? ;
FnTypeParam      ::= ( Ident ':' )? Type ;
TupleType        ::= '(' ( Type ( ',' Type )* ','? )? ')' ;
NamedType        ::= ModulePath ( '[' TypeOrConstList ']' )? ;
TypeOrConstList  ::= TypeOrConstArg ( ',' TypeOrConstArg )* ','? ;
TypeOrConstArg   ::= IntLit | CharLit | 'true' | 'false' | Type ;
```

### 3.5 语句与代码块

```
Block        ::= '{' Stmt* Expr? '}' ;

Stmt         ::= Annotation* StmtBody ;
StmtBody     ::= LetStmt
               | UsingStmt
               | DeferStmt
               | ErrDeferStmt
               | WithStmt
               | ReturnStmt
               | BreakStmt
               | ContinueStmt
               | IfExpr
               | ComptimeIfStmt
               | MatchStmt
               | ForStmt
               | WhileStmt
               | ExprOrAssignStmt ;

LetStmt      ::= 'let' 'mut'? Pattern ( ':' Type )? '=' Expr ( 'else' Block )? ;
(* 有 else 的解构守卫要求失败块发散；成功绑定在后续作用域中可见。 *)
(* 移动撤防的线性资源槽位：正常出块或异常退出自动清理；一旦 `move` 转出即自动撤防，杜绝 defer 与 move 冲突 *)
UsingStmt    ::= 'using' 'let' 'mut'? Pattern ( ':' Type )? '=' Expr ;
DeferStmt    ::= 'defer' ( Block | Expr ) ;   (* 每条作用域退出路径都执行已注册的 defer。 *)
(* 仅在 Result.Err / 取消 / 受控 trap 退出时生效，禁止用于返回 Option 的函数。 *)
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
IfExpr       ::= 'if' Condition Block ( 'else' ( IfExpr | Block ) )? ;
Condition    ::= ( 'let' Pattern '=' )? NoStructExpr ;
ComptimeIfStmt ::= 'comptime' ComptimeBranch ;
ComptimeBranch ::= 'if' CtIntExpr ( '==' | '!=' ) CtIntExpr Block
                   ( 'else' ( 'comptime'? ComptimeBranch | Block ) )? ;
(* CtIntExpr 是可在编译期求值的整数表达式。 *)
(* IfExpr 在值位置需要 else 与兼容分支值，包括 if let。 *)

MatchStmt    ::= 'match' NoStructExpr '{' MatchArm* '}' ;
MatchArm     ::= Pattern ( 'if' Expr )? '=>' ( Block | Expr ','? ) ;

SelectExpr   ::= 'select' 'biased'? '{' SelectArm* '}' ;   (* `biased` 为上下文关键字 *)
SelectArm    ::= SelectPat '=>' ( Block | Expr ','? ) ;
(* 仅 recv 允许绑定，类型为 Result[T, SyncErr]。tick 与 tick_ns 分别接收整数毫秒、纳秒。 *)
SelectPat    ::= ( Ident '=' )? 'recv' '(' Expr ')'
               | 'send' '(' Expr ',' Expr ')'
               | ( 'tick' | 'tick_ns' ) '(' Expr ')'
               | 'canceled' ;

ForStmt      ::= 'comptime'? 'for' 'try'? Pattern 'in' NoStructExpr Block ;
WhileStmt    ::= 'while' Condition Block ;

(* 表达式主体由第 4 节 Pratt 绑定力表驱动。 *)
Expr         ::= PrefixExpr ( InfixOp Expr | PostfixOp | RecoveryOp )* ;
NoStructExpr ::= Expr ;   (* 最外层花括号归控制流头，见 §5.1。 *)

PrefixExpr   ::= 'try' Expr
               | 'move' Expr
               | 'new' ( '(' Expr ')' )? StructLit
               | 'unsafe' Block
               | ( '-' | '!' | '~' | '*' ) Expr
               | ClosureExpr
               | PrimaryExpr ;

ClosureExpr  ::= 'move'? ( '||' | '|' ClosureParams? '|' ) ( Block | Expr ) ;
ClosureParams::= Param ( ',' Param )* ','? ;

PrimaryExpr  ::= Literal
               | BranchHint
               | TaggedStrLit
               | 'context'
               | WithStmt
               | Block
               | IfExpr
               | MatchStmt
               | SelectExpr
               | TupleOrGroupExpr
               | ArrayLit
               | EnumShorthandExpr                    (* 如 .Pending, .Local *)
               | PathOrStructLit ;

BranchHint        ::= ( '@likely' | '@unlikely' ) '(' Expr ')' ;
Literal           ::= IntLit | FloatLit | StringLit | CharLit | 'true' | 'false' ;
InfixOp           ::= '*' | '/' | '%' | '+' | '-' | '<<' | '>>' | '&' | '^' | '|'
                    | '..' | '..=' | '==' | '!=' | '<' | '<=' | '>' | '>=' | '&&' | '||' ;

EnumShorthandExpr ::= '.' Ident ( '(' CallArgList? ')' )? ;
TupleOrGroupExpr  ::= '(' ( Expr ( ',' Expr )* ','? )? ')' ;
ArrayLit          ::= '[' ( Expr ( ',' Expr )* ','? )? ']' ;

PathOrStructLit   ::= Ident | StructLit ;
StructLit         ::= NamedType '{' StructFieldInitList? '}' ;
StructFieldInitList ::= StructFieldInit ( ',' StructFieldInit )* ( ',' '..' Expr )? ','?
                      | '..' Expr ','? ;
StructFieldInit   ::= Ident ( ':' Expr )? ;

PostfixOp    ::= '.' Ident
               | '?.' Ident ( '(' CallArgList? ')' )?
               | '(' CallArgList? ')'
               | '[' BracketArgList ']'
               | 'as' PrimaryType ;
BracketArgList ::= BracketArg ( ',' BracketArg )* ','? ;
BracketArg   ::= Expr | Type ;   (* 中性节点，见 §5.1。 *)

RecoveryOp   ::= '??' Expr
               | 'catch' CatchHandler ;
CatchHandler ::= Block | Ident Block | Expr ;
(* catch Ident { 按 §5.1 选择处理块或控制流头边界。 *)

CallArgList  ::= CallArg ( ',' CallArg )* ','? ;
CallArg      ::= ( Ident ':' )? ( 'mut' | 'move' )? Expr ;

(* 模式匹配唯一规范产生式（§3.5 LetStmt 与 §3.6 IfExpr/MatchArm/ForStmt 共享；语义见语言规范 §5.2） *)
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

`?.` 单次求值接收者，仅在 `Some` 分支继续访问。接在可选成员后的参数表属于同一次短路访问。`??` 的右侧惰性求值。完整传播与清理规则见[语言规范 §5.2](keel_v0.1_language_spec.md#52-故障模型结构化错误与受限-trap-恢复)。

## 4. Pratt 运算符优先级与结合性表

数值越大优先级越高；`lbp` / `rbp` 可直接映射为 C++ / Kovar Pratt 解析器的静态查找表。自定义类型仅允许通过实现 `std.ops` 封闭标准 Trait 重载表中既有运算符（禁止发明自定义运算符符号，禁止隐式 `Deref` 转换链）。

| 优先级 | 运算符 / 语法形式 | 结合性 | `lbp` | `rbp` | 说明与关联协议 |
| ----- | ----- | ----- | ----- | ----- | ----- |
| 14 | `.field`、`?.field`、`f(...)`、`a[i]`、`as T` | 左结合 | 140 | 141 | 成员访问、局部短路可选链、调用、`Index`/`IndexMut`（越界全模式 `trap`）、标量/裸指针 `as` 强转 |
| 13 | 前缀 `-`、`!`、`~`、`*`、`try`、`move`、`new` | 右结合 | — | 130 | `Neg`/`Not`、裸指针解引用、同载体传播、显式移动与堆分配 |
| 12 | `*`、`/`、`%` | 左结合 | 120 | 121 | `Mul`/`Div`/`Rem`（整数全模式溢出/除零 `trap`） |
| 11 | `+`、`-` | 左结合 | 110 | 111 | `Add`/`Sub`，`String + String` 为同类型字符串拼接 |
| 10 | `<<`、`>>` | 左结合 | 100 | 101 | `Shl`/`Shr`（移位越界全模式 `trap`） |
| 9 | `&` | 左结合 | 90 | 91 | `BitAnd` 按位与 |
| 8 | `^` | 左结合 | 80 | 81 | `BitXor` 按位异或 |
| 7 | `\|` | 左结合 | 70 | 71 | `BitOr` 按位或 |
| 6 | `..`、`..=` | 非结合 | 60 | 61 | 半开区间与闭区间 |
| 5 | `==`、`!=`、`<`、`<=`、`>`、`>=` | 非结合 | 50 | 51 | `@pure` `Eq` / `Ord` 比较运算（禁止链式 `a < b < c`） |
| 4 | `&&` | 左结合 | 40 | 41 | 逻辑与（短路） |
| 3 | `\|\|` | 左结合 | 30 | 31 | 逻辑或（短路） |
| 2 | `catch` | 左结合 | 20 | 21 | `Result[T, E]` 错误恢复 |
| 2 | `??` | 右结合 | 20 | 20 | `Option[T]` 惰性回退 |
| 1 | `=`、`+=`、`-=` 等复合赋值 | 语句级 | — | — | 仅作为 `ExprOrAssignStmt`，禁止在表达式内链式赋值 |

## 5. 关键消歧规则与前端实现建议

### 5.1 六大零歧义护栏

1. **方括号 `[T, N]` 泛型 / `[N]T` 定长数组 vs 中性后缀 `a[b]`（Neutral Bracket Suffix Resolution Boundary）**：
   * 在 `Type` 位置（`:` 后、返回类型、`struct`/`fn`/`impl` 头部），`[` 100% 为泛型参数、切片 `[]T` 或定长数组 `[N]T`（且 `[N]T` 禁止算术表达式 `N + 1`，单 Token 即可闭合 `]`）；
   * 在 `Expr` 后缀位置，`a[b]` 统一先解析为**中性方括号后缀节点**（保留逗号分隔与实参边界），**不查符号表**，也不因为后续出现 `(` 就强制判定为泛型调用（因为被索引的可调用表 `table[i](x)` 同样合法）；待 Sema 取得名称与类型信息后再分阶段消歧为泛型实参或下标索引，若两种解释均合法则报歧义诊断（涵盖 `F[N](x)`、`table[i](x)`、混合类型/常量实参、嵌套后缀与紧邻 `]` 的 ASI 测试）。

2. **函数类型三档调用权限 `fn` / `fn mut` / `fn move` 零回溯**：
   * 类型位置的 `fn` 后紧接可选的 `mut` 或 `move` 关键字即唯一确定闭包调用契约（`fn(A) -> B <: fn mut(A) -> B <: fn move(A) -> B`），与表达式位置的闭包字面量 `|a| ...` / `move |a| ...` 零语法冲突。

3. **竖线 `|` 按语法位置消歧**：
   * 类型位置（`Result[T, ErrA | ErrB]`）仅解析为错误联合；
   * 表达式起始位置（`|| ...` / `|x| ...`）仅解析为闭包参数；
   * 表达式中缀位置（`a | b`）仅解析为按位或。
   * 模式位置（`p | q`）连接备选模式。

4. **结构体字面量、绑定恢复和控制流头**
   * `Foo { x: 1, ..base }` 保留结构体字面量写法。`..base` 最多一次，后面只允许尾逗号。
   * 在普通表达式中，`catch Ident {` 固定解析为错误绑定处理块。结构体字面量回退写作 `res catch (Foo { x: 1 })`。
   * `NoStructExpr` 的最外层 `{` 归 `if`、`while`、`for`、`match` 所有，括号恢复普通表达式规则。绑定恢复用作条件时写 `if (res catch e { ... }) { ... }`。

5. **恢复与传播**
   * 可失败结果类型用 `Result[T, E]`，可选类型用 `Option[T]`。前缀 `try` 传播同类载体；后缀 `?` 和旧式错误联合类型拼写 `E!T` / `T ! E` 已退出目标文法。
   * `catch` 左结合，`??` 右结合。`try f() catch h` 分组为 `(try f()) catch h`，因此外层 `catch` 仍要求左操作数为 `Result`。使用 `try (f() catch h)` 可显式指定先恢复。
   * 点后缀统一保留包、值、类型及泛型关联访问形状。Sema 解析 `T.method()`、`T[U].method()` 等形式，多个合法候选报歧义。命名空间规则见 [RFC-0012 §4](rfcs/0012-syntax-unification.md#4-点成员与关联访问)。

6. **赋值不为表达式**：
   * 赋值运算仅允许出现在语句层。模式绑定和 `select` 接收绑定按各自的产生式解析，从而简化控制流图（CFG）构造。

### 5.2 C++ Stage-0 / Kovar Stage-1 前端数据布局建议

* **词法器**：单遍扫描输出扁平 `Token` 数组（每 Token 8 字节：`TokenKind` + `uint32_t offset/len`），源文本零拷贝切片。
* **AST 与 Arena**：使用连续内存池按文件分配 AST 节点（或在不可变树场景使用内部 RC 不可变存储），减少缓存未命中并支持解析完单文件后按文件并行执行名称解析与局部类型检查。
* **容错恢复**：在 `Stmt` 边界（关键字或换行终止符）和 `}` 处做同步恢复，保证 IDE / `keel check --format=json` 在未完成代码下仍能产出精准局部诊断。
