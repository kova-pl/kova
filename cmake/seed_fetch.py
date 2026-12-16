"""Lower only the manifest-reader API used by build_fetch on the portable seed."""

import re


def seed_fetch_source(text):
    # The pinned reader contains shared handles. Its public methods predate
    # mut borrows, while our own fetch helpers still thread a mutable reader.
    text = re.sub(r"\b(manifest_\w+)\(mut (r|probe)(?=[,)])", r"\1(\2", text)
    text = text.replace("manifest_reader_destroy(move ", "manifest_reader_destroy(")
    # This seed only frees explicit handles. Release the old parent edges
    # after a successful replace, never before a fallible append.
    text = re.sub(r"(?m)^    let displaced = r\.nodes\.replace\(.*$",
                  r"\g<0>\n    let keys = displaced.keys; let children = displaced.children"
                  r"\n    keys.destroy(); children.destroy()", text)
    # A rejected recursive value has not yet handed off its local edge lists.
    text = text.replace("    let mut children = Vec[i64].new()\n",
                        "    let mut children = Vec[i64].new()\n"
                        "    errdefer { keys.destroy(); children.destroy() }\n")
    text = text.replace("keys: move keys, children: move children", "keys: keys, children: children")
    # Read just scalar fields, never carry the node across a tree append.
    text = re.sub(r"r\.nodes\.as_slice\(\)\[(id|child)\]\.(kind|text)\b",
                  r"r.nodes.index_get(\1).\2", text)
    # Stage-0's DomainVec import will supply Vec for the edge lists too.
    return text.replace("import std.collections.{Vec}\n", "", 1)
