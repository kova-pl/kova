# SIV and native pre-link regressions

Run `python3 tests/siv_prelink/test_siv_prelink.py /path/to/kova` with a
Stage-1 compiler and its normal standard-library and runtime configuration.
The archive fixtures use `clang` and `llvm-ar` or `ar`.

The SIV fixtures use canonical paths in `mod.kova` package names and dependency
`package` fields. The dependency keys remain identifier aliases in Kova imports.
The native fixtures exercise both objects compiled from `native/*.c` and static
archives supplied in `native/`. A package can declare native singleton or shared
ABI domain ownership in `native/singletons` with one exact name per line. A
name in that file claims the same domain as a matching `links_native` entry.
