from pathlib import Path


def test_coff_comdat_scope_is_limited_to_runtime_packages():
    source = (Path(__file__).parents[1] / "compiler/backend/llvm/bridge/pir_lower.cpp").read_text()

    assert 'const bool runtime_package = view_.sym_str(view_.header->pkg_name_sym).starts_with("rt.");' in source
    assert 'runtime_package && config_.has_shard && mod_.getTargetTriple().isOSBinFormatCOFF()' in source
    assert '(runtime_package || (config_.export_only() && config_.package_object()))' in source
    assert 'const bool coff_comdat_wrapper = mod_.getTargetTriple().isOSBinFormatCOFF() &&\n        (config_.has_shard ||' not in source

