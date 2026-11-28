.{
    name: "sqlite",
    version: "0.1.0",
    fingerprint: 0x82ce9308470c1b85,
    keel: "0.1.0",
    paths: ["keel.mod", "build.keel", "sqlite.keel", "client.keel", "stmt.keel", "types.keel", "config.keel", "operations.keel", "pool.keel", "native"],
    capabilities: [.ffi],
    // The glue probes SQLite at runtime and can report an unavailable backend.
    links_native: None,
}
