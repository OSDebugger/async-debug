"""Locate the RISC-V return boundary after the trap frame restores sepc."""

import re


def after_sepc(instructions):
    for insn in instructions:
        asm = insn["asm"].strip()
        if re.match(r"csrw\s+sepc\s*,|csrrw\s+(?:zero|x0)\s*,\s*sepc\s*,", asm):
            return insn["addr"] + insn["length"]
        if asm.split()[0] in ("sret", "ret", "jr", "j"):
            break
    raise ValueError("user_return: cannot locate sepc restore before return")


def resolve():
    import gdb

    name = "taskctx::arch::riscv::TrapFrame::user_return"
    _, locations = gdb.decode_line(name)
    if not locations or len(locations) != 1:
        raise gdb.GdbError("ARD: expected one user_return symbol")
    arch = gdb.selected_inferior().architecture()
    pc = after_sepc(arch.disassemble(locations[0].pc, count=32))
    ticks = gdb.convenience_variable("ardb_k3_timer_ticks")
    if ticks is not None and int(ticks):
        install_k3_timer_guard(pc, int(ticks))
    # A typed value avoids Rust interpreting a high kernel address as i128.
    gdb.set_convenience_variable("ardb_user_return", gdb.Value(pc))
    gdb.write(f"[ARD] user_return after sepc restore: {pc:#x}\n")


def install_k3_timer_guard(pc, ticks):
    """Opt-in for K3/OpenOCD. Arm only at the resolved post-csrw PC.

    resume-start runs after GDB has inserted software breakpoints. Doing
    this in GDB before that work can expire the new deadline while halted.
    """
    import gdb

    if not 0 < ticks <= 12_000_000:
        raise gdb.GdbError("ARD: K3 timer grace must be 1..12000000 ticks")
    # Jim Tcl returns full-width hexadecimal register strings. Compare PC
    # as a string to avoid signed arithmetic on kernel addresses.
    guard = (
        'if {[dict get [get_reg {pc}] pc] eq "%#018x"} {'
        'set r [get_reg -force {sepc sie sip stimecmp time}]; '
        'set now [dict get $r time]; '
        'if {[string match 0x000000* [dict get $r sepc]] && '
        '([dict get $r sie] & [dict get $r sip] & 32) && '
        '[dict get $r stimecmp] <= $now} {'
        'set_reg [list stimecmp [expr {$now + %d}]]; '
        'echo "ARD timer: sepc=[dict get $r sepc] time=$now grace=%d"'
        '}}' % (pc, ticks, ticks)
    )
    cmd = (
        'set cpu [target current]; '
        'if {$cpu ne "k3.x100.0"} {error "ARD: expected K3 hart 0"}; '
        'if {[$cpu cget -event resume-start] ne "" || [$cpu cget -event gdb-detach] ne ""} '
        '{error "ARD: existing OpenOCD event handlers"}; '
        'get_reg -force {stimecmp time}; '
        '$cpu configure -event resume-start {' + guard + '}; '
        '$cpu configure -event gdb-detach {[target current] configure -event resume-start {}; '
        '[target current] configure -event gdb-detach {}}; echo "ARD timer ready"'
    )
    out = gdb.execute('monitor ' + cmd, to_string=True)
    if "ARD timer ready" not in out:
        raise gdb.GdbError("ARD: OpenOCD timer setup failed: " + out)
    gdb.write(f"[ARD] K3 timer guard at {pc:#x}, grace={ticks} ticks\n")
