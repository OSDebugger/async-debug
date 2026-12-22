"""Run in fresh GDB on testcases/minimal, stopped at minimal::main.

gdb-multiarch -nx -batch testcases/minimal/target/debug/minimal \
  -ex 'break minimal::main' -ex run -ex 'source src/test/test_tracked_snapshot.py'
"""
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import gdb
import async_rust_debugger.runtime_trace as rt


def snapshot():
    raw = gdb.execute("ardb-get-snapshot", to_string=True)
    result = json.loads(raw)
    assert json.loads((Path(directory) / "ardb_snapshot.json").read_text()) == result
    return result


def check_path(*expected):
    before = dict(rt._CO_BY_KEY)
    first = snapshot()
    assert first == snapshot()
    assert rt._CO_BY_KEY == before
    actual = [(n["func"], n["poll"]) for n in first["path"]]
    assert actual == list(expected), actual
    assert all(n["cid"] and n["type"] == "async" for n in first["path"])
    return [n["cid"] for n in first["path"]]


# nonleaf -> async_fn_leaf (no probe) -> another_branch -> Manual -> sync_a
outer = "minimal::nonleaf::{async_fn#0}"
inner = "minimal::another_branch::{async_fn#0}"
with tempfile.TemporaryDirectory() as directory, patch.dict(
        os.environ, {"ASYNC_RUST_DEBUGGER_TEMP_DIR": directory}):
    rt._WHITELIST_EXACT = {outer, inner}
    rt._WHITELIST_PREFIX = []
    rt._ACTIVE_ROOTS.update((outer, inner))
    for name in (outer, inner):
        rt.PollEntryBP(name, name, internal=True)
    assert snapshot()["no_async"]
    gdb.execute("tbreak " + outer)
    gdb.execute("continue")
    gdb.execute("break minimal::sync_a")
    gdb.execute("continue")
    assert "async_fn_leaf" in gdb.execute("bt", to_string=True)
    root, = check_path((outer, 1))
    gdb.execute("continue")
    ids = check_path((outer, 1), (inner, 1))
    assert ids[0] == root and ids[1] != root
    gdb.execute("continue")
    assert check_path((outer, 2), (inner, 2)) == ids
    gdb.execute("ardb-reset")
    assert snapshot()["no_async"]
print("[ARD] tracked snapshot checks passed")
