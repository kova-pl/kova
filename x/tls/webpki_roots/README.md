# Offline TLS roots

Import `x.tls.webpki_roots.{client_config_with_webpki_roots}` and pass the
minimum TLS version and ALPN wire bytes. The verified client uses only the
embedded snapshot. For mTLS, bind `mozilla_root_ca_pem()` to a local String
and pass its `.as_bytes()` to `from_pem_with_client_auth`. Kova forbids
returning a slice borrowed from a function-local String.

The snapshot contains 118 public certificate records from Homebrew
[ca-certificates 2026-11-05](https://formulae.brew.sh/formula/ca-certificates),
derived from [curl's Mozilla CA extract](https://curl.se/ca/cacert-2026-11-05.pem)
with Homebrew's SPKI exclusions. Only certificate data is embedded. The
upstream Mozilla database is distributed under [MPL 2.0](https://mozilla.org/MPL/2.0/).
PEM anchors do not encode all Mozilla trust policies or revocation decisions.

Review new releases and distrust changes before updating. Verify the
formula and source digest, update the pinned PEM SHA-256 in `update.py`,
then run `python3 update.py "$(brew --prefix ca-certificates)/share/ca-certificates/cacert.pem"`
from this directory. Avoid the post-install bundle in etc, which can include
local trust decisions. Rerun the trust matrix and rebuild deployed binaries.
