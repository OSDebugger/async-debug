"""Run in a fresh gdb-multiarch -nx -batch <RV64 ELF> -ex 'source src/test/test_env_pointer.py'."""
from types import SimpleNamespace
from unittest.mock import patch

import gdb
import async_rust_debugger.runtime_trace as rt


class Block(list):
    function = True
    start = 0x16b5a


class Pin:
    type = SimpleNamespace(strip_typedefs=lambda: SimpleNamespace(
        code=gdb.TYPE_CODE_STRUCT, fields=lambda: [SimpleNamespace(name="pointer")]))
    is_optimized_out = False

    def __getitem__(self, name):
        assert name == "pointer"
        return ptr


ptr_type = gdb.lookup_type("char").pointer()
kernel = 0xffffffc149d71650
assert rt._normalize_addr(kernel - (1 << 64)) == kernel
for address in (0, 0x64c0, 0x68c0, kernel):
    ptr = gdb.Value(address).cast(ptr_type)
    assert rt._extract_raw_ptr(ptr) == address
    assert rt._extract_raw_ptr(Pin()) == address
assert not rt._extract_raw_ptr(gdb.Value(0x400))
assert not rt._extract_raw_ptr(gdb.Value(0xffffffc14006f288))

# Replay reader before and after a0 becomes a length. A context pointer
# alone cannot identify the coroutine, even if it is a valid address.
block = Block([SimpleNamespace(name="_cx", is_argument=True)])
frame = SimpleNamespace(block=lambda: block, pc=lambda: 0x16ba8, read_var=lambda sym: Pin())
with patch.object(gdb, "selected_frame", return_value=frame), \
     patch.object(rt, "_reg_u64", return_value=0x68c0) as reg:
    assert rt._poll_env_ptr(True) == 0x68c0
    reg.reset_mock()
    assert rt._poll_env_ptr(False) == 0
    block.append(SimpleNamespace(name="self", is_argument=True))
    assert rt._poll_env_ptr(False) == kernel
    reg.assert_not_called()

# Two nearby allocations of the same Future must stay distinct.
first, _ = rt._get_or_make_coro_id("reader", 0x68c0)
second, _ = rt._get_or_make_coro_id("reader", 0x68d0)
assert first != second
assert rt._get_or_make_coro_id("reader", 0x68c0) == (first, False)
print("[ARD] env pointer checks passed")
