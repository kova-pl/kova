# DWU-102: HTTP CORS middleware

Run from the repository root:

```sh
tests/dwu/102/run_tests.sh
```

The acceptance corpus exercises `std.http.mw_cors` against the shared
`HttpRequest` and `HttpResponse` types:

- exact and wildcard origin matching for actual requests;
- allowed and denied preflights, including requested methods and headers;
- split `Access-Control-Request-Headers` field lines and their validation;
- `Authorization` grants when combined with a requested-header wildcard;
- credentialed wildcard reflection for origins and requested headers;
- exposed headers, credentials, and preflight max age;
- actual request passthrough when an origin is missing or disallowed, with
  `Origin` retained in `Vary`;
- handler-supplied CORS fields being replaced by the configured policy;
- `OPTIONS` requests without `Access-Control-Request-Method` remaining normal
  requests;
- `Vary` preservation and case-insensitive deduplication; and
- handler short-circuiting for preflights.

Expected final lines:

```text
DWU 102 CORS middleware PASS
dirty_files=0
```
