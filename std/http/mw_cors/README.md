# HTTP CORS Middleware

`std.http.mw_cors` provides transport-neutral CORS policy evaluation for the
existing `std.http` request and response types.

```keel
import std.http.mw_cors.{Cors, CorsConfig}

let config = CorsConfig.create(
    ["https://app.example"],
    ["GET", "POST", "OPTIONS"],
    ["Content-Type", "X-Token"],
).with_credentials(true).with_max_age(600)

let cors = Cors.create(config)
let response = try cors.handle(request, handler)
```

`Cors.preflight()` recognizes `OPTIONS` requests carrying
`Access-Control-Request-Method`. Allowed preflights receive a `204` response;
disallowed or malformed preflights receive a bodyless `403` response without an
allow grant.

`Cors.apply()` and `Cors.apply_with_headers()` decorate actual responses.
Handler-supplied CORS policy fields (`Access-Control-Allow-*`,
`Access-Control-Expose-Headers`, and `Access-Control-Max-Age`) are removed
before the configured policy is applied, while unrelated handler headers are
preserved. `Cors.handle()` performs both steps and short-circuits preflight
requests before invoking the handler.

## Policy behavior

- `allowed_origins` uses exact, case-sensitive matching. `"*"` allows any
  origin.
- `allowed_methods` uses exact method matching. `"*"` accepts any valid method
  token.
- `allowed_headers` uses case-insensitive field-name matching. `"*"` accepts any
  requested header. `Authorization` is a CORS non-wildcard request-header name,
  so a policy combining `"*"` with an explicit `"Authorization"` entry emits
  both `*` and `Authorization`.
- Multiple `Access-Control-Request-Headers` field lines are combined in wire
  order before validation and reflection.
- `allow_credentials` emits `Access-Control-Allow-Credentials: true`. When it is
  enabled, wildcard origin and requested-header policies reflect the request
  instead of emitting `*`.
- `exposed_headers` emits `Access-Control-Expose-Headers` on actual CORS
  responses. A `"*"` entry is emitted as a wildcard only without credentials.
- A non-negative `max_age_seconds` emits `Access-Control-Max-Age` on successful
  preflights.

`Vary` is updated by appending only missing field names, so existing
`Accept-Encoding` or `Origin` values remain intact. Actual responses vary on
`Origin` whether or not the request carries it, including noncredentialed
wildcard grants, so shared caches cannot reuse a response across requests with
different `Origin` presence or values. Preflight responses vary on `Origin`,
`Access-Control-Request-Method`, and `Access-Control-Request-Headers`.
