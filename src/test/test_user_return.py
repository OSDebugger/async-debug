"""Run with gdb-multiarch -nx -batch <kernel.elf> -ex 'source src/test/test_user_return.py'."""
import sys
from pathlib import Path

import gdb

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from async_rust_debugger.user_return import after_sepc, install_k3_timer_guard, resolve


def insn(addr, asm, length=4):
    return {"addr": addr, "asm": asm, "length": length}


for write in ("csrw\tsepc,t0", "csrrw zero, sepc, t0"):
    assert after_sepc([insn(0, "mv sp,a0", 2), insn(2, write)]) == 6
try:
    after_sepc([insn(0, "csrr t0,sepc"), insn(4, "sret"), insn(8, "csrw sepc,t0")])
except ValueError:
    pass
else:
    raise AssertionError("crossed return into another function")

for lang in ("rust", "c"):
    gdb.execute("set language " + lang)
    resolve()
    pc = int(gdb.convenience_variable("ardb_user_return"))
    bp = gdb.Breakpoint("*$ardb_user_return")
    assert bp.locations[0].address == pc
    prev = gdb.selected_inferior().architecture().disassemble(pc - 4, count=1)
    assert after_sepc(prev) == pc
    bp.delete()
# Invalid settings must never send monitor commands to a target.
for ticks in (-1, 0, 12_000_001):
    try:
        install_k3_timer_guard(pc, ticks)
    except gdb.GdbError as error:
        assert "timer grace" in str(error)
    else:
        raise AssertionError("accepted an unsafe timer interval")
print("user_return tests passed")
