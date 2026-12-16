"""Moving quota storage inline must not make the remaining credit copyable."""


def test_quota_cannot_be_duplicated(kova):
    source = kova.source("duplicate.kova", """import stage1.opt.cacheable_env_key.{CacheableQuota}
fn main() -> i64 {
    let quota = CacheableQuota.create(10) catch { return 1 }
    let other = quota
    return quota.remaining_bytes() + other.remaining_bytes()
}
""")
    errors = kova.diagnostics(source)
    assert any(d["code"] == "E0713" and d["line"] == 4 for d in errors), errors
