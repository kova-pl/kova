FROM debian:trixie-slim
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates curl ocaml-dune ocaml menhir libmenhir-ocaml-dev libzarith-ocaml-dev \
    liblogs-ocaml-dev gcc libc6-dev python3 make && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY manifest-v1.json .
RUN set -eu; \
    curl -fsSL --retry 3 "$(python3 -c 'import json,sys; print(json.load(sys.stdin)["source"]["archive_url"])' <manifest-v1.json)" -o /tmp/herd.tar.gz; \
    python3 -c 'import json,sys; print(json.load(sys.stdin)["source"]["archive_sha256"], "/tmp/herd.tar.gz")' <manifest-v1.json | sha256sum -c -; \
    tar xf /tmp/herd.tar.gz --strip-components=1; \
    make Version.ml PREFIX=/usr/local; \
    dune build -j 4 --profile release herd/herd.exe; \
    mkdir -p /usr/local/share/herdtools7; \
    cp _build/default/herd/herd.exe /usr/local/bin/herd7; \
    cp -r herd/libdir /usr/local/share/herdtools7/herd; \
    rm -rf _build /tmp/herd.tar.gz
WORKDIR /repo
