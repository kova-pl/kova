"""Bind pinned WIT imports to the host's interface methods."""

from functools import partial
from secrets import randbits, token_bytes

from .core import Trap


def random_bytes(length):
    if length > 16 * 1024 * 1024:
        raise Trap("random-buffer-limit")
    return token_bytes(length)


def bind_imports(host):
    cli, clocks, io, fs, http = host.cli, host.clocks, host.io, host.fs, host.http
    imports = {}

    def bind(interface, **operations):
        imports[interface + "@0.2.0"] = {
            name.replace("_", "-"): action for name, action in operations.items()
        }

    def methods(interface, resource, **operations):
        imports.setdefault(interface + "@0.2.0", {}).update({
            f"[method]{resource}.{name.replace('_', '-')}": action
            for name, action in operations.items()
        })

    bind("wasi:cli/environment", get_arguments=cli.get_arguments,
         get_environment=cli.get_environment, initial_cwd=cli.initial_cwd)
    bind("wasi:cli/exit", exit=cli.exit)
    bind("wasi:cli/stdin", get_stdin=cli.get_stdin)
    for name in ("stdout", "stderr"):
        bind(f"wasi:cli/{name}", **{f"get_{name}": partial(cli.get_output, name)})
    for name in ("stdin", "stdout", "stderr"):
        bind(f"wasi:cli/terminal-{name}", **{f"get_terminal_{name}": partial(cli.get_terminal, name)})

    bind("wasi:clocks/monotonic-clock", now=clocks.monotonic_now, resolution=clocks.monotonic_resolution,
         subscribe_duration=clocks.subscribe_duration, subscribe_instant=clocks.subscribe_instant)
    bind("wasi:clocks/wall-clock", now=clocks.wall_now, resolution=clocks.wall_resolution)
    bind("wasi:random/random", get_random_bytes=random_bytes, get_random_u64=partial(randbits, 64))

    methods("wasi:io/error", "error", to_debug_string=io.error_debug_string)
    methods("wasi:io/poll", "pollable", ready=io.ready, block=io.block)
    methods("wasi:io/streams", "input-stream", read=io.read, blocking_read=partial(io.read, blocking=True),
            skip=partial(io.read, skip=True), blocking_skip=partial(io.read, blocking=True, skip=True),
            subscribe=io.subscribe_input)
    methods("wasi:io/streams", "output-stream", check_write=io.check_write, write=io.write,
            blocking_write_and_flush=io.write_and_flush, flush=io.flush,
            blocking_flush=partial(io.flush, blocking=True), subscribe=io.subscribe_output, splice=io.splice)

    bind("wasi:filesystem/preopens", get_directories=fs.directories)
    bind("wasi:filesystem/types", filesystem_error_code=fs.error_code)
    methods("wasi:filesystem/types", "descriptor", read_via_stream=fs.read_via_stream,
            write_via_stream=fs.write_via_stream, append_via_stream=fs.append_via_stream,
            advise=fs.advise, sync_data=fs.sync, get_flags=fs.get_flags, get_type=fs.get_type,
            set_size=fs.set_size, read=fs.read, write=fs.write, read_directory=fs.read_directory,
            sync=fs.sync, stat=fs.stat, open_at=fs.open_at, is_same_object=fs.is_same_object,
            metadata_hash=fs.metadata_hash)
    methods("wasi:filesystem/types", "directory-entry-stream", read_directory_entry=fs.read_directory_entry)

    bind("wasi:http/outgoing-handler", handle=http.outgoing_handle)
    interface = "wasi:http/types"
    bind(interface, http_error_code=http.error_code)
    imports[interface + "@0.2.0"].update({
        "[constructor]fields": http.fields,
        "[constructor]outgoing-request": http.request,
        "[constructor]outgoing-response": http.response,
        "[constructor]request-options": http.options,
        "[static]response-outparam.set": http.response_set,
        "[static]incoming-body.finish": http.finish_incoming_body,
        "[static]outgoing-body.finish": http.finish_outgoing_body,
    })
    methods(interface, "fields", get=http.fields_get, has=http.fields_has, entries=http.fields_entries,
            clone=http.fields_clone, append=http.fields_append, set=partial(http.fields_edit, "set"),
            delete=partial(http.fields_edit, "delete"))
    for resource in ("incoming-request", "outgoing-request"):
        methods(interface, resource, method=partial(http.message_get, "method"),
                path_with_query=partial(http.message_get, "path"), scheme=partial(http.message_get, "scheme"),
                authority=partial(http.message_get, "authority"), headers=http.message_headers)
    methods(interface, "incoming-request", consume=http.incoming_body)
    methods(interface, "outgoing-request", body=http.outgoing_body, set_method=partial(http.message_set, "method"),
            set_path_with_query=partial(http.message_set, "path"), set_scheme=partial(http.message_set, "scheme"),
            set_authority=partial(http.message_set, "authority"))
    methods(interface, "incoming-response", status=partial(http.message_get, "status"),
            headers=http.message_headers, consume=http.incoming_body)
    methods(interface, "outgoing-response", status_code=partial(http.message_get, "status"),
            set_status_code=partial(http.message_set, "status"), headers=http.message_headers, body=http.outgoing_body)
    for timeout in ("connect_timeout", "first_byte_timeout", "between_bytes_timeout"):
        methods(interface, "request-options", **{
            timeout: partial(http.option_get, timeout),
            f"set_{timeout}": partial(http.option_set, timeout),
        })
    methods(interface, "incoming-body", stream=http.incoming_stream)
    methods(interface, "outgoing-body", write=http.outgoing_stream)
    methods(interface, "future-trailers", subscribe=http.trailers_subscribe, get=http.trailers_get)
    methods(interface, "future-incoming-response", subscribe=http.response_subscribe, get=http.response_get)
    return imports
