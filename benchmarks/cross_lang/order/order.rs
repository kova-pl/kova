pub struct Order {
    id: u32,
    qty: u32,
    unit: u32,
    sku: String,
}

fn decimal(s: &[u8]) -> Option<u32> {
    if s[0] == b'0' {
        return None;
    }
    let mut n = 0;
    for &c in s {
        if !c.is_ascii_digit() {
            return None;
        }
        n = n * 10 + u32::from(c - b'0');
    }
    Some(n)
}

pub fn parse_order(s: &str) -> Option<Order> {
    let s = s.as_bytes();
    let n = s.len();
    if !(49..=300).contains(&n)
        || &s[..6] != b"{\"id\":"
        || &s[12..20] != b",\"sku\":\""
        || &s[n - 24..n - 16] != b"\",\"qty\":"
        || &s[n - 14..n - 6] != b",\"unit\":"
        || s[n - 1] != b'}'
    {
        return None;
    }
    let id = decimal(&s[6..12])?;
    let qty = decimal(&s[n - 16..n - 14])?;
    let unit = decimal(&s[n - 6..n - 1])?;
    let sku = &s[20..n - 24];
    if !sku.starts_with(b"sku-")
        || !sku[4..]
            .iter()
            .all(|&c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-')
    {
        return None;
    }
    Some(Order {
        id,
        qty,
        unit,
        sku: std::str::from_utf8(sku).ok()?.to_owned(),
    })
}

pub fn format_order(o: &Order) -> String {
    use std::fmt::Write;
    let mut out = String::with_capacity(40 + o.sku.len());
    write!(
        out,
        "{{\"id\":{},\"sku\":\"{}\",\"total\":{}}}",
        o.id,
        o.sku,
        o.qty * o.unit
    )
    .unwrap();
    out
}

#[allow(dead_code)]
pub fn order_fixture(id: u32, sku: &str, qty: u32, unit: u32) -> String {
    format!("{{\"id\":{id},\"sku\":\"{sku}\",\"qty\":{qty},\"unit\":{unit}}}")
}
