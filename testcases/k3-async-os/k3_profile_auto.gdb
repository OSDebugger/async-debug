# K3 ARDB 性能诊断 GDB 脚本
#
# 前提: k3-jtag-boot.sh 已完成 (内核已 boot 且 CPU halted, OpenOCD 在线)
#
# 用法: gdb-multiarch -x k3_profile_auto.gdb
# 或通过 k3_profile.sh 一键启动

set confirm off
set pagination off
set print pretty on

# ============================================================
# Python: 自动 continue 辅助类
# ============================================================
python
import gdb, time

class AutoProfiler:
    def __init__(self):
        self.enabled = False
        self.stop_count = 0
        self.max_stops = 20
        self.t0 = 0

    def enable(self):
        self.enabled = True
        self.stop_count = 0
        self.t0 = time.time()
        gdb.write("[AutoProfiler] collecting %d stops...\n" % self.max_stops)

    def _on_stop(self, event):
        if not self.enabled:
            return
        self.stop_count += 1
        elapsed = time.time() - self.t0
        try:
            frame = gdb.selected_frame()
            sal = frame.find_sal()
            line = sal.line if sal else 0
            fname = sal.symtab.filename if sal and sal.symtab else ""
            func = frame.name() if frame else "?"
        except Exception:
            fname, line, func = "", 0, "?"

        gdb.write("[AutoProfiler] stop #%d @ %.0fs: %s (%s:%d)\n"
                  % (self.stop_count, elapsed, func, fname, line))

        if self.stop_count >= self.max_stops:
            gdb.write("\n[AutoProfiler] done: %d stops in %.0fs\n" % (self.stop_count, elapsed))
            gdb.execute("ardb-profile-report")
            gdb.write("\n[AutoProfiler] === snapshot ===\n")
            gdb.execute("ardb-get-snapshot")
            gdb.write("\n[AutoProfiler] done.\n")
            gdb.execute("quit")
        else:
            gdb.execute("continue")

_profiler = AutoProfiler()
gdb.events.stop.connect(_profiler._on_stop)
gdb.write("[AutoProfiler] ready\n")
end

# ============================================================
# Step 1: Connect
# ============================================================
printf "=== K3 ARDB Profiler ===\n"
printf "[1/3] Connecting to OpenOCD...\n"
target remote :3333

printf "[2/3] Loading ELF...\n"
file /home/iris/data/async-os-original-k3-baseline/artifacts/k3-host-dwarf/asyncos.elf

printf "Current PC: "
info registers pc

# ============================================================
# Step 2: ARDB setup
# ============================================================
printf "[3/3] Loading ARDB plugin with profiling...\n"
python import os; os.environ["ARDB_PROFILE"] = "1"; os.environ["ASYNC_RUST_DEBUGGER_TEMP_DIR"] = "temp"
python import sys; sys.path.insert(0, "/home/iris/data/async-debug")
source /home/iris/data/async-debug/async_rust_debugger/__init__.py

directory /home/iris/data/async-os-original-k3-baseline

printf "Gen whitelist...\n"
ardb-gen-whitelist

printf "Enable coroutine_test crate...\n"
ardb-update-whitelist {"enabled_crates": ["coroutine_test"]}

printf "Load whitelist...\n"
ardb-load-whitelist

printf "Set trace root...\n"
ardb-trace coroutine_test::keep_name

# ============================================================
# Step 3: Auto-continue + collect
# ============================================================
printf "\n=== Auto-continue ===\n"
printf "Hint: check serial for kernel output (minicom or cat /dev/ttyUSB0)\n"
printf "If serial shows 'Mutex locked: 23' but no stops, breakpoints may not fire.\n"
printf "If serial is silent, kernel may be stuck during init.\n\n"
python _profiler.enable()
continue

quit