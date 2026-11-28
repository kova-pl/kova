# DWU w1-009: Kovar network address values

This gate covers the pure-value address layer under `std/net/address/`:

- strict dotted-decimal IPv4 parsing with no leading-zero octets;
- IPv6 parsing, RFC 5952 canonical formatting, embedded IPv4, and `%zone_id`;
- `IpAddr` family dispatch;
- IPv4 and bracketed IPv6 `AddrPort` parsing/formatting;
- CIDR `IpPrefix` canonicalization, masks, containment, and prefix bounds.

The implementation performs no OS or socket calls. All types are immutable
values; parsing rejects malformed input instead of normalizing ambiguous
forms such as repeated `::`, trailing `:`, leading-zero IPv4 octets, invalid
ports, and out-of-range prefix lengths.

Run the acceptance corpus from the repository root:

```sh
/Users/jihuayu/code/keel/build/keelc run tests/dwu/009/address_corpus.keel
```

Expected output:

```text
DWU 009 IP address corpus PASS
```
