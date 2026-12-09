# Qualified package imports

Stage-1 packages opt into qualified imports by putting `@qualified_imports`
above a `package` declaration. The annotation enables the mode for the package,
including its sibling source files in the same directory. Declarations in those
files share package scope. Each source file declares its own imports.

```keel
@qualified_imports
package app

import support.parser
import support.model.{Node, Token.Word as Word}

fn parse_node() -> Node {
    return parser.parse(Word("input"))
}
```

`import support.parser` introduces the qualifier `parser`. Use
`import support.parser as input` to choose another qualifier. Selective imports
can bind public types, traits and enum constructors. Use `as` to resolve binding
conflicts with other imports or with package declarations. Wildcards are
rejected.

Unannotated packages retain legacy lookup for the bootstrap and for incremental
migration. Run `kova tidy --fix <file-or-directory> --check` to preview files with
bare calls that resolve to imported functions. Run the command without
`--check` to qualify those calls and replace their selective function imports.
After migrating a package, add the package annotation and run `kova check` to
find any remaining imports or binding conflicts that need attention.

Qualified packages encode internal symbols using the byte lengths and spellings
of the package path and the declaration path. `extern "c"` and `@export` continue
to use their explicit external names. Keep the package object or library for
linking when distributing a source-free package with its `.bmeta` interface.

`pub type Alias = upstream.T` is a transparent re-export. Its metadata records
the canonical identity of `upstream.T`, and consumers observe the original field
visibility and invariant checks. A public struct with a private field of type
`upstream.T` has its own canonical identity and can provide explicit
construction and conversion functions. Public interfaces can use nominal
types reachable through public declarations and public re-exports.
