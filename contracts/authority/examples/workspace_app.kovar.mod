// Illustrative Keel literal form of kovar.mod/v1.
// The JSON fixtures use the same field names and scope grammar.
.{
    schema: "kovar.mod/v1",
    name: "workspace_app",
    version: "0.5.0",

    // Transitive closure over image_codec, pixel_core, and build_helper.
    capabilities: [.fs, .net, .proc, .env],

    // Direct requirements of workspace_app only.
    requires: .{
        fs: [.{
            actions: [.read],
            paths: ["/workspace/src/**"],
        },],
        net: [.{
            actions: [.connect],
            hosts: ["api.kavar.dev"],
            ports: [443],
        },],
        proc: [],
        env: [],
    },

    deps: .{
        codec: .{ package: "image_codec", version: "1.2.0" },
        helper: .{ package: "build_helper", version: "0.3.0" },
    },
}
