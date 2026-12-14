import os
import re
import struct
import time
import gdb
import json

# -------------------------
# User-facing knobs
# -------------------------

MAX_CALLSITES_PER_FN = 200

# True => 打印所有内部 future / poll 的实时输出（更完整，但更吵）
PRINT_INTERNAL_POLL_HITS = True

# True => 第一次进入用户可见 poll 时，打印 whitelist 地址解析统计
PRINT_WHITELIST_ADDR_STATS = True

# -------------------------
# Profiling (performance measurement, off by default)
# -------------------------
# ARDB_PROFILE=1  => measure wall-clock time spent inside each breakpoint's
#                    Python stop() callback while the inferior is stopped.
#                    A report is printed on inferior exit and on the
#                    `ardb-profile-report` command, then counters reset.
# ARDB_PROFILE_DETAIL=1 (implies ARDB_PROFILE) => additionally time named
#                    sections inside poll_entry / call_site callbacks.

PROFILE_ENABLED = os.environ.get("ARDB_PROFILE") == "1"
PROFILE_DETAIL = PROFILE_ENABLED and os.environ.get("ARDB_PROFILE_DETAIL") == "1"

# bucket upper bounds in microseconds
_PROFILE_BUCKETS = (100, 1000, 10000, float("inf"))
_PROFILE_BUCKET_LABELS = ("<0.1ms", "0.1-1ms", "1-10ms", ">10ms")
_PROFILE_KINDS = ("poll_entry", "call_site", "pop_on_return")

_PROFILE_STATS = {
    k: {"count": 0, "total_us": 0.0, "max_us": 0.0, "buckets": [0, 0, 0, 0]}
    for k in _PROFILE_KINDS
}
# kind -> {section_name: [calls, total_us, max_us]}
_PROFILE_DETAILS = {}

def _profile_now():
    return time.perf_counter()

def _profiled(kind: str):
    """Decorator: time the whole stop() callback of a breakpoint class."""
    def deco(fn):
        def wrapper(self):
            t0 = _profile_now() if PROFILE_ENABLED else None
            try:
                return fn(self)
            finally:
                _profile_tick(kind, t0)
        return wrapper
    return deco

def _profile_tick(kind: str, t0):
    if not PROFILE_ENABLED or t0 is None:
        return
    us = (_profile_now() - t0) * 1e6
    st = _PROFILE_STATS[kind]
    st["count"] += 1
    st["total_us"] += us
    st["max_us"] = max(st["max_us"], us)
    for i, hi in enumerate(_PROFILE_BUCKETS):
        if us < hi:
            st["buckets"][i] += 1
            break

def _profile_section(kind: str, name: str, t0):
    """Record a named sub-section of a stop() callback (detail mode only)."""
    if not PROFILE_DETAIL or t0 is None:
        return
    us = (_profile_now() - t0) * 1e6
    d = _PROFILE_DETAILS.setdefault(kind, {}).setdefault(name, [0, 0.0, 0.0])
    d[0] += 1
    d[1] += us
    d[2] = max(d[2], us)

def _profile_report():
    global _PROFILE_STATS, _PROFILE_DETAILS
    if not PROFILE_ENABLED:
        gdb.write("[ARD-PROFILE] profiling is off (set ARDB_PROFILE=1).\n")
        return
    lines = ["[ARD-PROFILE] === stop() cost report ==="]
    total_hits = 0
    total_us = 0.0
    for kind in _PROFILE_KINDS:
        st = _PROFILE_STATS[kind]
        if st["count"] == 0:
            lines.append(f"[ARD-PROFILE] {kind}: no hits")
            continue
        avg = st["total_us"] / st["count"]
        total_hits += st["count"]
        total_us += st["total_us"]
        dist = " ".join(
            f"{_PROFILE_BUCKET_LABELS[i]}={st['buckets'][i]}"
            for i in range(len(_PROFILE_BUCKETS))
        )
        lines.append(
            f"[ARD-PROFILE] {kind}: {st['count']} hits, "
            f"avg={avg:.1f}us, max={st['max_us']:.1f}us, total={st['total_us'] / 1e6:.3f}s"
        )
        lines.append(f"[ARD-PROFILE]   dist: {dist}")
        details = _PROFILE_DETAILS.get(kind)
        if details:
            for name, (c, tot, mx) in sorted(details.items(), key=lambda kv: -kv[1][1]):
                lines.append(
                    f"[ARD-PROFILE]   | {name}: {c} calls, "
                    f"avg={tot / c:.1f}us, total={tot / 1e6:.3f}s"
                )
    if total_hits:
        lines.append(
            f"[ARD-PROFILE] ALL: {total_hits} stops, "
            f"total python stop() time={total_us / 1e6:.3f}s"
        )
    msg = "\n".join(lines)
    gdb.write(msg + "\n")
    path = _default_log_path()
    if path:
        try:
            profile_path = os.path.join(os.path.dirname(path), "ardb_profile.log")
            with open(profile_path, "a", encoding="utf-8") as fp:
                fp.write(msg + "\n")
        except Exception:
            pass
    # reset so the next run / manual report starts clean
    _PROFILE_STATS = {
        k: {"count": 0, "total_us": 0.0, "max_us": 0.0, "buckets": [0, 0, 0, 0]}
        for k in _PROFILE_KINDS
    }
    _PROFILE_DETAILS = {}


# Regex to parse GDB's "info line" output:
# e.g. 'Line 42 of "src/main.rs" starts at address ...'
_re_info_line = re.compile(r'Line\s+(\d+)\s+of\s+"([^"]+)"')

# -------------------------
# Coroutine instance tracking (runtime)
# -------------------------
# 目标：
# - 每个 (poll_symbol, env_ptr) 视作一个“协程实例”
# - 每次 poll 打印 poll#seq（第几轮 poll）
# - 实时打印 call / awa（不做输出去重）
# - 通过栈维护缩进，让父子 future 关系可读

_CO_NEXT_ID = 1
_CO_BY_KEY = {}        # (poll_sym, this_ptr) -> coro_id
_CO_META = {}          # coro_id -> (poll_sym, this_ptr)
_CO_POLL_SEQ = {}      # coro_id -> poll_count
_TLS_STACK = {}        # thread_num -> [coro_id, ...]
# [ardb-seen-coros] 见过的协程（含已结束的）：cid -> {"poll": n, "pid": p}
# 影子栈只保留"当前活跃路径"，内核协程生命周期极短，退出后即被弹栈，
# 导致快照看不到。这里单独留存，让快照能显示"曾经出现过的协程"。
_SEEN_COROS = {}

# Process identity is captured at poll entry and the coroutine state is kept
# in a PID-owned bucket. Snapshot-time gp may refer to a kernel task (pid=0).
_CO_PID = {}           # coro_id -> pid
_CO_TASK: dict = {}  # [ardb-task-ptr-node] cid -> TaskInner 指针
_TASK_PID: dict = {}    # [ardb-pid-by-task] TaskInner 指针 -> 所属进程 pid
_TASK_PTR_BY_THREAD: dict = {}  # [ardb-task-ptr-cache] tid -> 最近一次读到的 TaskInner 指针
_PID_TO_NAME = {}      # pid -> program name（hook 写入，可能为空）

# TaskInner 字段偏移（DWARF 实测，sizeof=280）
_OFF_TASK_NAME = 136       # Box<str> data ptr
_OFF_TASK_ID = 128         # [ardb-dwarf-offsets] 默认值，启动时按 DWARF 校正
_OFF_TASK_STATE = 272      # [ardb-dwarf-offsets] 默认值，启动时按 DWARF 校正
_OFF_TASK_PROCESS_ID = 248
# TaskInner.fut 的 data 指针（cid 的 this_ptr 来源）
_OFF_TASK_FUT = 32
_OFF_TASK_NAME_BYTES = 168   # [ardb-task-name] 指向名字字符串首字节


# [ardb-dwarf-offsets] TaskInner 的字段偏移在不同构建下会变
# （实测 SMP=1: sizeof=280, process_id@248；SMP=2: sizeof=288, process_id@256）。
# 启动时按 DWARF 校正一次，避免硬编码偏移在多核构建下全部读错。
def _refresh_task_offsets() -> None:
    global _OFF_TASK_FUT, _OFF_TASK_ID, _OFF_TASK_NAME
    global _OFF_TASK_NAME_BYTES, _OFF_TASK_PROCESS_ID, _OFF_TASK_STATE
    try:
        t = gdb.lookup_type("taskctx::task::TaskInner")
    except Exception as e:
        _DIAG_LOG(f"[DIAG] task offsets: DWARF unavailable ({e}); keep hardcoded")
        return
    mapping = {
        "fut": "_OFF_TASK_FUT",
        "id": "_OFF_TASK_ID",
        "name": "_OFF_TASK_NAME",
        "process_id": "_OFF_TASK_PROCESS_ID",
        "state": "_OFF_TASK_STATE",
    }
    got = {}
    for f in t.fields():
        if not f.name:
            continue
        off = getattr(f, "bitpos", 0) // 8
        if f.name in mapping:
            got[f.name] = off
    if "name" in got:
        # name 是 Box<str>（ptr+len）；名字字节指针在 1 核下是 name+32。
        # 这里沿用既有约定：name 字段偏移 + 32 未必成立，故只用 DWARF 的 name 偏移。
        got["name_bytes"] = got["name"]
    for key, gname in mapping.items():
        if key in got:
            globals()[gname] = got[key]
    if "name_bytes" in got:
        globals()["_OFF_TASK_NAME_BYTES"] = got["name_bytes"]
    _DIAG_LOG(
        f"[DIAG] task offsets refreshed: sizeof={t.sizeof} "
        f"fut={_OFF_TASK_FUT} id={_OFF_TASK_ID} name={_OFF_TASK_NAME} "
        f"name_bytes={_OFF_TASK_NAME_BYTES} process_id={_OFF_TASK_PROCESS_ID} "
        f"state={_OFF_TASK_STATE}")


def _u64_or_none(addr: int):
    """读 8 字节；失败返回 None。避免 GDB Rust 语言模式下的 `*(unsigned long*)` 失效。"""
    try:
        inf = gdb.selected_inferior()
        return struct.unpack("<Q", bytes(inf.read_memory(addr, 8)))[0]
    except Exception:
        return None


def _current_task_ptr():
    """gp + 0x20 -> __PERCPU_CURRENT_TASK_PTR（RISC-V per-CPU）。"""
    try:
        gp = _reg_u64("gp")
    except Exception:
        return None
    if not gp:
        return None
    return _u64_or_none(gp + 0x20)


# [ardb-dwarf-executor] Executor 布局在不同构建下会变
# （实测 SMP=1: sizeof=344；SMP=2: sizeof=400，file_path 144->160 等）。
_EXEC_OFF_KEYS = {
    "pid": "_OFF_EXEC_PID",
    "file_path": "_OFF_EXEC_FILE_PATH",
    "main_task": "_OFF_EXEC_MAIN_TASK",
    "tasks": "_OFF_EXEC_TASKS",
    "is_zombie": "_OFF_EXEC_ZOMBIE",
    "memory_set": "_OFF_EXEC_MEMORY_SET",
    "parent": "_OFF_EXEC_PARENT",
    "children": "_OFF_EXEC_CHILDREN",
}


def _refresh_executor_offsets() -> None:
    try:
        t = gdb.lookup_type("executor::executor::Executor")
    except Exception as e:
        _DIAG_LOG(f"[DIAG] executor offsets: DWARF unavailable ({e}); keep hardcoded")
        return
    got = {}
    for f in t.fields():
        if not f.name:
            continue
        if f.name in _EXEC_OFF_KEYS:
            got[f.name] = getattr(f, "bitpos", 0) // 8
    for k, gname in _EXEC_OFF_KEYS.items():
        if k in got:
            globals()[gname] = got[k]
    # 进程名在 file_path 之后：1 核 file_path=144, name=168 (相差 24)
    # 2 核 file_path=160, name 应为 184
    try:
        globals()["_OFF_EXEC_TASK_NAME"] = got.get("file_path", 160) + 24
        globals()["_OFF_EXEC_NAME"] = got.get("file_path", 168) + 24
        globals()["_OFF_EXEC_FILE_PATH"] = got.get("file_path", 144)
    except Exception:
        pass
    _DIAG_LOG(
        f"[DIAG] executor offsets refreshed: sizeof={t.sizeof} "
        f"pid={got.get('pid')} file_path={got.get('file_path')} "
        f"main_task={got.get('main_task')} tasks={got.get('tasks')} "
        f"is_zombie={got.get('is_zombie')} task_name={globals().get('_OFF_EXEC_TASK_NAME')}")


def _current_pid() -> int:
    """返回当前任务的 process_id；失败返回 0。

    [ardb-kernel-pid-by-name] 实测 user_task_top 等内核协程的 process_id
    字段是 0（即使任务名是 /pipetest）。此时按任务名反查已知用户程序。
    [ardb-pid-multicore] 多核下 CURRENT_TASK 可能指向无效内存
    （实测 2 核时读到 0x810b3a20，+136 是 0x1），此时两个途径都失败，
    回退到 PID2PC 进程表遍历，并缓存到本线程，避免每次命中都遍历。
    """
    tp = _current_task_ptr()
    pid = 0
    name_hit = 0
    if tp:
        pid = int(_u64_or_none(tp + _OFF_TASK_PROCESS_ID) or 0)
        if not pid:
            try:
                name_ptr = _u64_or_none(tp + _OFF_TASK_NAME_BYTES)
                if name_ptr:
                    raw = gdb.selected_inferior().read_memory(int(name_ptr), 64).tobytes()
                    s = raw.split(b"\x00", 1)[0].decode("utf-8", "replace").strip().lstrip("/")
                    if s and not _looks_like_kernel_task(s):
                        for _pid, _nm in list(_PID_TO_NAME.items()):
                            if _nm and _nm.lstrip("/") == s:
                                name_hit = int(_pid)
                                break
            except Exception:
                pass
    if pid:
        return pid
    if name_hit:
        return name_hit

    # [ardb-pid-multicore] 两者都失败：回退到进程表遍历（单进程场景可靠）
    tid = _thread_id()
    cached = _ACTIVE_PID_BY_THREAD.get(tid, 0)
    if cached:
        return int(cached)
    try:
        refreshed = _refresh_active_pid_in_kernel()
        if refreshed:
            _ACTIVE_PID_BY_THREAD[tid] = int(refreshed)
            return int(refreshed)
    except Exception:
        pass
    return int(_program_pid() or 0)


# [ardb-task-name] 内核态读到的「当前用户任务名」，供与 pid 配对。
_PENDING_TASK_NAME: list = [""]


# [ardb-task-name-filter] 内核任务名特征：含空格（如 "syscall 57"）、
# 以 ktask/kernel 开头、纯数字等。用户程序名来自 ELF 文件名，不含空格。
def _looks_like_kernel_task(name: str) -> bool:
    if not name:
        return True
    if " " in name:
        return True
    low = name.lower()
    if low.startswith(("ktask", "kernel", "user", "idle", "main")):
        return True
    if name.isdigit():
        return True
    return False


def _read_current_task_name() -> str:
    """从当前任务的 TaskInner +168 读名字（内核态有效）。

    返回清洗后的程序名（去掉前导 '/'）；读不到或看起来是内核任务名时返回空串。
    """
    try:
        tp = _current_task_ptr()
        if not tp:
            return ""
        p = _u64_or_none(tp + _OFF_TASK_NAME_BYTES)
        if not p:
            return ""
        inf = gdb.selected_inferior()
        raw = bytes(inf.read_memory(p, 64))
        name = raw.split(b"\x00")[0].decode("utf-8", "ignore").strip()
        name = name.lstrip("/")
        if _looks_like_kernel_task(name):
            return ""
        return name
    except Exception:
        return ""


def _pid_name(pid: int) -> str:
    """进程名。pid=0 固定为 kernel；其余查 _PID_TO_NAME，查不到返回空串。"""
    if pid == 0:
        return "kernel"
    return _PID_TO_NAME.get(pid, "")


# [ardb-pid-by-name] 程序名 -> pid 的缓存。进程表遍历成本高，缓存住。
_NAME_TO_PID: dict[str, int] = {}
# Executor 字段偏移（DWARF 实测，sizeof=344）
_OFF_ARC_DATA = 16      # [ardb-pid-single-active] Arc<T>: [strong][weak][T...]
_OFF_EXEC_PID = 40
_OFF_EXEC_ZOMBIE = 336
# PID2PC: Mutex<BTreeMap<u64, Arc<Executor>>>
_BTREE_B = 6                 # rust 标准库 const B: usize = 6
_BTREE_CAPACITY = 2 * _BTREE_B - 1
_OFF_LEAF_KEYS = 8
_OFF_LEAF_VALS = 96
_OFF_LEAF_LEN = 184          # u64: 低16=parent_idx, 高16=len
_OFF_INTERNAL_EDGES = 192    # LeafNode(sizeof=192) 之后是 edges


def _btree_node_is_leaf(addr: int) -> bool:
    """BTreeMap 节点类型判断。

    rust 的 LeafNode/InternalNode 没有显式 tag，但两者的 len 字段位置相同，
    且 InternalNode 在 +0 处内嵌一个完整的 LeafNode。所以判断依据是：
    keys 区（+8 起 11 个 slot）里是否存在「看起来像有效 key」的值。
    这里用更稳的办法：len<=11 且 len==0 时 keys 全 0 视为叶子。
    实际使用中，本函数只做启发式，失败时由调用方兜底。
    """
    n = _u64_or_none(addr + _OFF_LEAF_LEN)
    if n is None:
        return False
    return 0 <= (n & 0xffff) <= _BTREE_CAPACITY


def _btree_len(node: int) -> int:
    """[ardb-btree-len-fix] 读节点元素个数。

    rust LeafNode 布局（实测 sizeof=192）：
      parent@+0, keys@+8, vals@+96, parent_idx@+184(u16), len@+186(u16)
    直接读 +186 会跨字段，所以读 +184 的 u64 取高 16 位。
    """
    raw = _u64_or_none(node + _OFF_LEAF_LEN)
    if raw is None:
        return -1
    return (raw >> 16) & 0xffff


def _walk_btree(root: int, out: list, depth: int = 0) -> None:
    """递归遍历 rust BTreeMap，收集 (key, value_ptr)。"""
    if depth > 4 or not root:
        return
    n = _btree_len(root)
    if n < 0 or n > _BTREE_CAPACITY:
        return
    # 叶子：keys (+8) 与 vals (+96)
    for i in range(n):
        k = _u64_or_none(root + _OFF_LEAF_KEYS + i * 8)
        v = _u64_or_none(root + _OFF_LEAF_VALS + i * 8)
        if k is not None and v is not None and v:
            out.append((k, v))
    # 内部节点：被内嵌的 LeafNode 之后是 edges
    # 判断是否有 edges：若 +_OFF_INTERNAL_EDGES 处的一组指针看起来像节点地址
    if n > 0:
        first_edge = _u64_or_none(root + _OFF_INTERNAL_EDGES)
        if first_edge and (first_edge >> 48) in (0xffff, 0x0):
            # 递归子节点（数量 = n + 1）
            for i in range(n + 1):
                e = _u64_or_none(root + _OFF_INTERNAL_EDGES + i * 8)
                if e:
                    _walk_btree(e, out, depth + 1)


# [ardb-dwarf-mutex] Mutex<BTreeMap> 里 BTreeMap 字段的偏移。
# 1 核构建实测 +0x10，2 核构建实测 +0x18。
_OFF_MUTEX_DATA = [0x10]
_MUTEX_DATA_CANDIDATES = (0x10, 0x18, 0x20, 0x08)

_PID2PC_ADDR_CACHE: list = []   # [ardb-pid-lookup-elf] 单元素缓存

# [ardb-ai-export] 会话级快照序列，供导出命令使用
_SESSION_STARTED_AT = ""
_SESSION_SEQ = [0]
_SESSION_SNAPSHOTS: list = []


_OFF_EXEC_MAIN_TASK = 232   # Arc<Task> -> TaskInner
_OFF_EXEC_NAME = 168        # [ardb-dwarf-executor-2] Executor 名字字节指针（默认 1 核值）
_OFF_EXEC_FILE_PATH = 144   # [ardb-exec-name-scan] Executor.file_path 偏移（默认 1 核值）


def _executor_task_name(ex_addr: int) -> str:
    """从 Executor 读程序名（[ardb-proc-name-match]）。

    实测：Executor +168 处指向名字字符串（形如 "/pipetest"）。
    main_task(+232) 此刻通常为空，所以不再走那条路。
    """
    # [ardb-exec-name-scan] 名字相对 file_path 的偏移在不同构建下不同
    # （1 核 +24，2 核 +32）。依次尝试候选，取第一个像程序名的。
    try:
        inf = gdb.selected_inferior()
        for _off in (_OFF_EXEC_NAME, _OFF_EXEC_FILE_PATH + 32,
                     _OFF_EXEC_FILE_PATH + 24, _OFF_EXEC_FILE_PATH + 40):
            try:
                name_ptr = _u64_or_none(ex_addr + _off)
            except Exception:
                continue
            if not name_ptr or (name_ptr >> 48) != 0xffff:
                continue
            try:
                raw = bytes(inf.read_memory(int(name_ptr), 64))
            except Exception:
                continue
            nm = raw.split(b"\x00")[0].decode("utf-8", "ignore").strip().lstrip("/")
            if nm and not _looks_like_kernel_task(nm):
                if _OFF_EXEC_NAME != _off:
                    globals()["_OFF_EXEC_NAME"] = _off
                    _DIAG_LOG(f"[DIAG] exec name offset settled: +0x{_off:x} (name={nm!r})")
                return nm
        return ""
    except Exception:
        return ""


def _pid2pc_addr_from_nm() -> int | None:
    """从内核 ELF 的 nm 输出里取 PID2PC 的绝对地址（缓存）。"""
    if _PID2PC_ADDR_CACHE:
        return _PID2PC_ADDR_CACHE[0]
    import subprocess
    import glob

    # 找内核 ELF：优先当前 objfile，其次常见构建产物
    candidates = []
    try:
        for obj in gdb.objfiles():
            fn = getattr(obj, "filename", "") or ""
            if "user_boot" in fn or fn.endswith(".elf"):
                candidates.append(fn)
    except Exception:
        pass
    candidates.extend(glob.glob("/home/doris/async-os/apps/user_boot/*.elf"))

    for elf in candidates:
        try:
            out = subprocess.run(
                ["riscv64-linux-gnu-nm", elf],
                capture_output=True, text=True, timeout=20,
            ).stdout
        except Exception:
            continue
        for line in out.splitlines():
            if "PID2PC" in line:
                parts = line.split()
                if len(parts) >= 3:
                    try:
                        addr = int(parts[0], 16)
                    except ValueError:
                        continue
                    _PID2PC_ADDR_CACHE.append(addr)
                    return addr
    return None


def _lookup_pid_by_program(name: str) -> int:
    """通过 PID2PC 进程表，按程序名反查 pid。结果缓存。"""
    if not name:
        return 0
    # [ardb-pid-lookup-elf] 优先用 nm 解析内核 ELF 的符号表。
    # 原因：Rust static 在 DWARF 里可能是 complex DWARF expression，
    # lookup_global_symbol / info address 都拿不到；而内核是 -no-pie
    # 静态链接，nm 给出的地址就是运行时地址。
    root_mutex = None
    try:
        root_mutex = _pid2pc_addr_from_nm()
    except Exception as _e:
        _DIAG_LOG(f'[DIAG] PID2PC nm 解析失败: {_e}')
    if root_mutex:
        _DIAG_LOG(f'[DIAG] PID2PC from nm = {hex(root_mutex)}')
    else:
        for cand in ("executor::executor::PID2PC", "executor::PID2PC"):
            try:
                root_mutex = _try_addr_by_info_address(cand)
            except Exception:
                root_mutex = None
            if root_mutex:
                _DIAG_LOG(f'[DIAG] PID2PC via info_address({cand}) = {hex(root_mutex)}')
                break
    if not root_mutex:
        _DIAG_LOG('[DIAG] PID2PC NOT FOUND by any method')
        return 0
    # Mutex<T>.data 在 +16
    # [ardb-mutex-wide-scan] Mutex 内 BTreeMap 字段偏移随构建变化
    # （1 核 +0x10，2 核 +0x18），且某一时刻可能读成 0。
    # 直接扫 Mutex 前 0x40 字节，取第一个能遍历出进程的指针。
    _btree_owner = None
    _pairs_try: list = []
    _scan_order = []
    _scan_order.append(_OFF_MUTEX_DATA[0])
    for _o in range(0, 0x40, 8):
        if _o not in _scan_order:
            _scan_order.append(_o)
    for _o in _scan_order:
        try:
            _cand = _u64_or_none(root_mutex + _o)
        except Exception:
            continue
        if not _cand:
            continue
        _tmp: list = []
        try:
            _walk_btree(int(_cand), _tmp)
        except Exception:
            continue
        if _tmp:
            _btree_owner = int(_cand)
            _pairs_try = _tmp
            if _OFF_MUTEX_DATA[0] != _o:
                _OFF_MUTEX_DATA[0] = _o
                _DIAG_LOG(f"[DIAG] mutex data offset settled: +0x{_o:x}")
            break
    btree_owner = _btree_owner
    if not btree_owner:
        return 0
    pairs: list = _pairs_try if _pairs_try else []
    if not pairs:
        try:
            _walk_btree(int(btree_owner), pairs)
        except Exception as _we:
            return 0
    matches = set()
    for _pid, arc in pairs:
        ex = arc + 16
        if not ex:
            continue
        zombie = _u64_or_none(ex + _OFF_EXEC_ZOMBIE)
        if zombie == 1:
            continue
        p = _u64_or_none(ex + _OFF_EXEC_PID)
        if p:
            nm = _PID_TO_NAME.get(int(p), "")
            if nm == name:
                matches.add(int(p))
    if len(matches) == 1:
        pid = matches.pop()
        _NAME_TO_PID[name] = pid
        return pid
    return 0


# [ardb-pid-cache] 内核态预取到的「活跃用户进程 pid」。
# 用户态 poll 命中时页表是用户的，读不到内核的 PID2PC，只能用这个缓存。
_ACTIVE_PID: list = [0]  # legacy fallback for callers without a GDB thread
_ACTIVE_PID_BY_THREAD: dict[int, int] = {}


def _resolve_mutex_data_offset(root_mutex: int) -> int:
    """[ardb-dwarf-mutex] 找 Mutex 里 BTreeMap 字段的偏移。

    优先按 DWARF；取不到就在候选偏移里挑一个“读出来像有效指针”的。
    """
    # 1) DWARF：只认类型里带 BTreeMap 的字段
    try:
        t = gdb.lookup_type("executor::executor::PID2PC")
        for f in t.fields():
            off = getattr(f, "bitpos", 0) // 8
            try:
                ftype = str(f.type)
            except Exception:
                ftype = ""
            if "BTreeMap" in ftype:
                _OFF_MUTEX_DATA[0] = off
                _DIAG_LOG(
                    f"[DIAG] mutex data offset from DWARF: +0x{off:x} "
                    f"(field={f.name}, type={ftype[:60]})")
                return off
        _DIAG_LOG("[DIAG] mutex data offset: no BTreeMap-typed field in DWARF")
    except Exception as e:
        _DIAG_LOG(f"[DIAG] mutex data offset: DWARF lookup failed ({e})")
    # 2) 候选探测：挑第一个指向内核地址的值
    for off in _MUTEX_DATA_CANDIDATES:
        try:
            v = _u64_or_none(root_mutex + off)
            if v and _in_addr_ranges(int(v), _KERNEL_RANGES):
                _OFF_MUTEX_DATA[0] = off
                _DIAG_LOG(f"[DIAG] mutex data offset probed: +0x{off:x} -> 0x{v:x}")
                return off
        except Exception:
            continue
    _DIAG_LOG(f"[DIAG] mutex data offset: no candidate worked, keep +0x{_OFF_MUTEX_DATA[0]:x}")
    return _OFF_MUTEX_DATA[0]


def _refresh_active_pid_in_kernel() -> int:
    """在内核态刷新活跃用户进程 pid（遍历 PID2PC）。返回读到的 pid 或 0。"""
    try:
        root_mutex = _pid2pc_addr_from_nm()
    except Exception:
        return 0
    if not root_mutex:
        return 0
    # [ardb-refresh-widescan] Mutex<BTreeMap> 里 BTreeMap 字段偏移随构建变化
    # （1 核 +0x10，2 核 +0x18）。这里按已知偏移优先、再全扫前 0x40 字节，
    # 取第一个能遍历出进程的指针，避免硬编码 +16 在 2 核下读到 0。
    btree_owner = 0
    pairs: list = []
    _scan_offs = [_OFF_MUTEX_DATA[0]] + [o for o in range(0, 0x40, 8)
                                         if o != _OFF_MUTEX_DATA[0]]
    for _o in _scan_offs:
        try:
            _cand = _u64_or_none(root_mutex + _o)
        except Exception:
            continue
        if not _cand:
            continue
        _tmp: list = []
        try:
            _walk_btree(int(_cand), _tmp)
        except Exception:
            continue
        if _tmp:
            btree_owner = int(_cand)
            pairs = _tmp
            if _OFF_MUTEX_DATA[0] != _o:
                _OFF_MUTEX_DATA[0] = _o
                _DIAG_LOG(f"[DIAG] refresh-widescan: mutex data offset +0x{_o:x}")
            break
    if not btree_owner:
        _DIAG_LOG(f"[DIAG] refresh-widescan: no btree at {root_mutex:#x}")
        return 0
    _DIAG_LOG(f'[DIAG] refresh: base={hex(root_mutex)} owner={hex(btree_owner)} pairs={len(pairs)}')
    # [ardb-proc-name-match] 收集所有进程的 (pid, 名字)。
    # is_zombie 读到的值不稳定（可能是垃圾），只在其明显是 0/1 时才用来过滤。
    alive: list = []          # [(pid, name)]
    for _key, arc in pairs:
        ex = arc + _OFF_ARC_DATA
        pid = _u64_or_none(ex + _OFF_EXEC_PID)
        if not pid or pid == 0:
            continue
        zombie = _u64_or_none(ex + _OFF_EXEC_ZOMBIE)
        proc_state = _PROC_STATES.setdefault(int(pid), _new_process_state(int(pid)))
        proc_state["is_zombie"] = zombie == 1
        if zombie == 1:          # 明确的僵尸，跳过
            continue
        # 从 Executor 自身读名字（这是最可靠的来源）
        nm = _executor_task_name(ex) or _PID_TO_NAME.get(int(pid), "")
        if nm:
            proc_state["name"] = nm
        if nm:
            _PID_TO_NAME[int(pid)] = nm
            _DIAG_LOG(f'[DIAG] proc-name-match: pid={pid} name="{nm}"')
        alive.append((int(pid), nm))

    if not alive:
        _DIAG_LOG('[DIAG] refresh: no active pid found')
        return 0

    # TaskInner.process_id disambiguates two concurrent processes with the
    # same task name. Read it before falling back to name matching.
    current_pid = _current_pid()
    if current_pid and any(pid == current_pid for pid, _ in alive):
        nm = next((name for pid, name in alive if pid == current_pid), "")
        if nm:
            _PID_TO_NAME[current_pid] = nm
        _ACTIVE_PID[0] = current_pid
        _ACTIVE_PID_BY_THREAD[_thread_id()] = current_pid
        return current_pid

    cur_name = _read_current_task_name()

    # 0) 唯一活跃进程 + 已知当前任务名 → 直接配对（单进程场景）
    if len(alive) == 1 and cur_name:
        pid0 = alive[0][0]
        prev = _PID_TO_NAME.get(pid0, "")
        if not prev or prev.startswith("进程 #"):
            _PID_TO_NAME[pid0] = cur_name
            _DIAG_LOG(f'[DIAG] multi-proc-v2: single alive pid={pid0} named "{cur_name}"')
        _ACTIVE_PID[0] = pid0
        _ACTIVE_PID_BY_THREAD[_thread_id()] = pid0
        return pid0

    # Names are useful only when they identify one process. Duplicate names
    # are common when the same executable is started twice.
    name_hits = [pid for pid, nm in alive if cur_name and nm == cur_name]
    if len(name_hits) == 1:
        _ACTIVE_PID[0] = name_hits[0]
        _ACTIVE_PID_BY_THREAD[_thread_id()] = name_hits[0]
        return name_hits[0]
    target = _active_program or _CURRENT_USER_PROGRAM
    target_hits = [pid for pid, nm in alive
                   if target not in (None, "kernel", "unknown", "user") and nm == target]
    if len(target_hits) == 1:
        _ACTIVE_PID[0] = target_hits[0]
        _ACTIVE_PID_BY_THREAD[_thread_id()] = target_hits[0]
        return target_hits[0]
    # 3) 当前任务名只匹配到唯一进程
    if cur_name:
        hits = [pid for pid, nm in alive if nm == cur_name]
        if len(hits) == 1:
            _ACTIVE_PID[0] = hits[0]
            _ACTIVE_PID_BY_THREAD[_thread_id()] = hits[0]
            return hits[0]
    # [ardb-ignore-nameless-proc] 名字为空的进程（如 pid=1 的内核占位进程）
    # 无法与任何用户程序匹配，不构成歧义，先过滤掉。
    named = [(p, n) for p, n in alive if n]
    if len(named) == 1:
        pid = named[0][0]
        _ACTIVE_PID[0] = pid
        _ACTIVE_PID_BY_THREAD[_thread_id()] = pid
        _DIAG_LOG(f'[DIAG] refresh: single named proc pid={pid} name={named[0][1]!r}')
        return pid

    # 名字为空的进程拿不到身份，只在"非空名字集合"唯一时才采用
    if not named:
        _DIAG_LOG(f'[DIAG] refresh: no named process among {len(alive)}')
        return 0

    # No identity match is safe when several processes are alive.
    if len(alive) == 1:
        pid = alive[0][0]
        _ACTIVE_PID[0] = pid
        _ACTIVE_PID_BY_THREAD[_thread_id()] = pid
        return pid
    _DIAG_LOG(f'[DIAG] refresh: ambiguous active process (current task={cur_name!r}, named={named!r})')
    return 0


def _program_pid() -> int:
    """当前用户程序的 pid。

    [ardb-pid-single-active] 顺序：
      1. 按程序名查（需要 _PID_TO_NAME 有记录，目前未实现 hook 记录，通常落到 2）
      2. 进程表里第一个「非僵尸、pid != 0」的进程
    """
    # A per-thread PID captured from TaskInner beats name lookup. The same
    # executable may be running more than once at the same time.
    active_pid = _ACTIVE_PID_BY_THREAD.get(_thread_id(), 0)
    if active_pid:
        return active_pid

    for cand in (_active_program, _CURRENT_USER_PROGRAM):
        if cand and cand not in ("kernel", "unknown", "user"):
            p = _lookup_pid_by_program(cand)
            if p:
                return p

    # 2) 取进程表里第一个活跃用户进程（仅在内核态有效）
    try:
        root_mutex = _pid2pc_addr_from_nm()
    except Exception as _e:
        _DIAG_LOG(f'[DIAG] _program_pid: nm failed {_e}')
        root_mutex = None
    if not root_mutex:
        _DIAG_LOG('[DIAG] _program_pid: no root_mutex')
        return 0
    btree_owner = _u64_or_none(root_mutex + 16)
    _DIAG_LOG(f'[DIAG] _program_pid: base={hex(root_mutex)} owner={hex(btree_owner) if btree_owner else None}')
    if not btree_owner:
        return 0
    pairs: list = []
    try:
        _walk_btree(btree_owner, pairs)
    except Exception as _e:
        _DIAG_LOG(f'[DIAG] _program_pid: walk failed {_e}')
        return 0
    _DIAG_LOG(f'[DIAG] _program_pid: walk found {len(pairs)} pairs')
    target = _active_program or _CURRENT_USER_PROGRAM
    candidates = []
    for _key, arc in pairs:
        ex = arc + _OFF_ARC_DATA
        pid = _u64_or_none(ex + _OFF_EXEC_PID)
        zombie = _u64_or_none(ex + _OFF_EXEC_ZOMBIE)
        if not pid or int(pid) == 0 or zombie == 1:
            continue
        name = _executor_task_name(ex) or _PID_TO_NAME.get(int(pid), "")
        candidates.append((int(pid), name))
    named = [pid for pid, name in candidates if target and name == target]
    if len(named) == 1:
        return named[0]
    if len(candidates) == 1:
        return candidates[0][0]
    _DIAG_LOG(f'[DIAG] _program_pid: ambiguous candidates={candidates!r} target={target!r}')
    return 0

def _thread_id() -> int:
    t = gdb.selected_thread()
    return t.num if t is not None else 0

def _get_or_make_coro_id(poll_sym: str, this_ptr: int):
    """
    Returns: (cid, is_new)
    """
    global _CO_NEXT_ID
    key = (poll_sym, int(this_ptr))
    cid = _CO_BY_KEY.get(key)
    if cid is None:
        cid = _CO_NEXT_ID
        _CO_NEXT_ID += 1
        _CO_BY_KEY[key] = cid
        _CO_META[cid] = key
        _CO_POLL_SEQ[cid] = 0
        # [ardb-cid-per-proc-2] _CO_NEXT_ID 现在是"当前进程的计数器"，
        # 随 _activate_process 切换，无需手动同步到 _PROC_STATES。
        # [ardb-task-ptr-in-make] 协程一经创建就登记它所属的 TaskInner。
        # 内核态可直接读；用户态 gp 是用户值读不到，沿用本线程最近一次的缓存。
        try:
            _tp_new = _current_task_ptr()
            _tid_new = _thread_id()
            if _tp_new:
                _TASK_PTR_BY_THREAD[_tid_new] = int(_tp_new)
                _CO_TASK[cid] = int(_tp_new)
            elif _TASK_PTR_BY_THREAD.get(_tid_new):
                _CO_TASK[cid] = int(_TASK_PTR_BY_THREAD[_tid_new])
        except Exception:
            pass
        return cid, True
    return cid, False


def _find_nearby_coro(poll_sym: str, this_ptr: int, max_offset: int = 128) -> int | None:
    """
    Search for an existing CID whose (poll_sym, stored_ptr) has the same
    poll_sym and a stored_ptr within ±max_offset of this_ptr.

    This handles the case where Pin/reference wrapping introduces a small
    pointer offset for the same underlying coroutine instance.

    Returns the matching CID, or None if no nearby match is found.
    """
    if not this_ptr:
        return None
    for (sym, stored_ptr), cid in _CO_BY_KEY.items():
        if sym == poll_sym and abs(int(stored_ptr) - int(this_ptr)) <= max_offset:
            return cid
    return None

def _push_coro(cid: int) -> int:
    tid = _thread_id()
    st = _TLS_STACK.setdefault(tid, [])
    # gdb.FinishBreakpoint may not fire on all architectures (e.g. RISC-V
    # with release + -g).  If the same CID is already on the stack from a
    # previous poll cycle, remove it (and everything after it) before pushing.
    if cid in st:
        idx = st.index(cid)
        del st[idx:]
    # On RISC-V (and potentially other architectures), FinishBreakpoint is
    # broken.  This means _PopOnReturnBP won't remove a coroutine from the
    # stack when its poll function returns.  When a different coroutine
    # starts, the stale top-of-stack entry must be detected and removed.
    # We check whether the old coroutine's poll function is still present on
    # the GDB physical call stack.  If not, it has already returned and
    # should be popped so the new coroutine appears at the correct (sibling)
    # depth rather than as a spurious child.
    elif st and st[-1] != cid:
        prev_cid = st[-1]
        prev_sym, _ = _CO_META.get(prev_cid, ("", 0))
        if prev_sym:
            try:
                active = False
                f = gdb.selected_frame()
                for _ in range(60):
                    if not f:
                        break
                    name = f.name()
                    if name and name == prev_sym:
                        active = True
                        break
                    f = f.older()
            except Exception:
                active = True   # conservative: assume still active
            if not active:
                st.pop()
    st.append(cid)
    return len(st) - 1  # depth

def _current_coro():
    tid = _thread_id()
    st = _TLS_STACK.get(tid, [])
    return (st[-1], len(st) - 1) if st else (0, -1)

class _PopOnReturnBP(gdb.FinishBreakpoint):
    """Pop coroutine stack when current function returns."""
    def __init__(self, tid: int, cid: int):
        super().__init__(gdb.selected_frame(), internal=True)
        self.silent = True
        self.tid = tid
        self.cid = cid
        _RUN_SCOPED_BPS.append(self)

    @_profiled("pop_on_return")
    def stop(self):
        st = _TLS_STACK.get(self.tid, [])
        if not st:
            return False

        if st[-1] == self.cid:
            st.pop()
            return False

        # fallback: remove from back if mismatch
        for i in range(len(st) - 1, -1, -1):
            if st[i] == self.cid:
                del st[i]
                break
        return False


# -------------------------
# State (breakpoints / whitelist)
# -------------------------

_CREATED_BPS = []
_RUN_SCOPED_BPS = []

_CALLSITE_INSTALLED_FOR_FN = set()   # per-run: avoid re-installing callsite BPs
_CALLSITE_ADDRS_BY_FN: dict[str, list[int]] = {}  # 函数名 -> 已装 callsite 地址（save/restore 用）
_ACTIVE_ROOTS = set()                # poll symbols we installed PollEntryBP for

# whitelist: exact + prefix(*)
_WHITELIST_EXACT = None   # set[str] | None
_WHITELIST_PREFIX = None  # list[str] | None
_WHITELIST_PATH = None

# addr map only for exact symbols (PIE/ASLR-safe per-run)
_WHITELIST_ADDR_MAP = {}             # addr -> exact symbol
_WHITELIST_ADDR_READY = False
_WHITELIST_ADDR_OBJFILES = set()     # 地址表符号所属 objfile 的文件名集合（构建时记录）

# Async symbol set from grouped whitelist (symbols classified as "async")
_ASYNC_SYMBOL_SET = None   # set[str] | None

_EVENTS_INSTALLED = False

# Per-breakpoint-group saved trace state (async OS debugging).
# Key: group label ("kernel", "user").  Value: dict with serialized state.
_SAVED_STATES: dict[str, dict] = {}


# -------------------------
# Per-program state buckets (O(1) context switch)
# -------------------------

_PROGRAM_STATES: dict[str, dict] = {}   # 程序名 -> 状态桶（内存引用交换，不序列化）
_active_program: str | None = None      # 当前激活的程序名

# 桶字段名 -> 全局变量名
_BUCKET_GLOBALS = (
    ("whitelist_exact", "_WHITELIST_EXACT"),
    ("whitelist_prefix", "_WHITELIST_PREFIX"),
    ("whitelist_addr_map", "_WHITELIST_ADDR_MAP"),
    ("whitelist_addr_ready", "_WHITELIST_ADDR_READY"),
    ("whitelist_objfile_names", "_WHITELIST_ADDR_OBJFILES"),
    ("async_symbol_set", "_ASYNC_SYMBOL_SET"),
    ("callsite_installed", "_CALLSITE_INSTALLED_FOR_FN"),
    ("callsite_addrs_by_fn", "_CALLSITE_ADDRS_BY_FN"),
)


def _new_bucket() -> dict:
    """新建空状态桶。"""
    return {
        "whitelist_exact": None,
        "whitelist_prefix": None,
        "whitelist_addr_map": {},
        "whitelist_addr_ready": False,
        "whitelist_objfile_names": set(),
        "async_symbol_set": None,
        "callsite_installed": set(),
        "callsite_addrs_by_fn": {},
    }


def _snapshot_bucket() -> dict:
    """把当前全局状态收集为一个桶（引用交换，无序列化）。"""
    return {k: globals()[g] for k, g in _BUCKET_GLOBALS}


def _activate_program(name: str) -> None:
    """O(1) 程序上下文切换：全局状态存回旧程序桶，装入目标程序桶。"""
    global _active_program
    if name == _active_program:
        return
    if _active_program is not None:
        _PROGRAM_STATES[_active_program] = _snapshot_bucket()
    elif name not in _PROGRAM_STATES:
        # 首次激活：把激活前建立的全局状态播种进目标桶（launch 模式白名单
        # 在首次停止前就绪，不可丢弃）
        _PROGRAM_STATES[name] = _snapshot_bucket()
    _active_program = name
    bucket = _PROGRAM_STATES.get(name)
    if bucket is None:
        bucket = _new_bucket()
        _PROGRAM_STATES[name] = bucket
    for k, g in _BUCKET_GLOBALS:
        globals()[g] = bucket[k]


# Coroutine identity and shadow stacks are process scoped. Keep CID allocation
# global because the webview uses CID as its node key across process snapshots.
_PROC_STATES: dict[int, dict] = {}
_ACTIVE_STATE_PID: int | None = None
_PROC_STATE_GLOBALS = (
    ("co_by_key", "_CO_BY_KEY"),
    ("co_meta", "_CO_META"),
    ("co_poll_seq", "_CO_POLL_SEQ"),
    ("tls_stack", "_TLS_STACK"),
    # [ardb-pid-global-firstonly] _CO_PID 不随进程切换。
    # 原因：fs_init 这类内核协程首次 poll 时 _ACTIVE_STATE_PID=0（正确），
    # 但切到用户进程后该进程的 _CO_PID 是空字典，fs_init 若再次被 poll
    # 就会因为"cid 不在表中"而被重新记成当前用户进程 pid，从而错位。
    # pid 是协程的固有属性，不该随上下文切换而变化。
    ("co_task", "_CO_TASK"),
    # [ardb-cid-revert-global] 回退「cid 按进程独立」。
    # 原因：fs_init 在进程 0 拿到 cid=1，切到进程 2 后 _CO_NEXT_ID 被重置为 1，
    # 于是 user_task_top 也拿到 cid=1，两个不同协程撞号，_CO_META 互相覆盖，
    # 最终 fs_init 的归属被 user_task_top 顶掉。cid 保持全局唯一。
    ("active_roots", "_ACTIVE_ROOTS"),
)


def _new_process_state(pid: int, name: str = "") -> dict:
    return {
        "pid": int(pid),
        "name": name or _pid_name(int(pid)),
        "is_zombie": False,
        "next_cid": _CO_NEXT_ID,
        # [ardb-cid-per-proc-2] 每个进程的 CID 计数器独立，从 1 开始。
        # 首次创建进程时 _CO_NEXT_ID 可能还残留上一个进程的值，
        # 所以这里必须显式给 1，不能写 _CO_NEXT_ID。
        "co_next_id": 1,
        "initialized": False,
        "co_by_key": {},
        "co_meta": {},
        "co_poll_seq": {},
        "co_task": {},
        "tls_stack": {},
        # co_pid 已改为全局（见 _PROC_STATE_GLOBALS 注释）
        "active_roots": set(),
    }


def _snapshot_process_state() -> dict:
    return {key: globals()[global_name] for key, global_name in _PROC_STATE_GLOBALS}


def _activate_process(pid: int, name: str = "") -> None:
    """Swap coroutine maps and per-thread shadow stacks to the selected PID."""
    global _ACTIVE_STATE_PID
    pid = int(pid)
    if pid == _ACTIVE_STATE_PID:
        if name and pid in _PROC_STATES:
            _PROC_STATES[pid]["name"] = name
        return
    if _ACTIVE_STATE_PID is not None:
        old = _PROC_STATES.setdefault(
            _ACTIVE_STATE_PID, _new_process_state(_ACTIVE_STATE_PID)
        )
        old.update(_snapshot_process_state())
        # next_cid 仅作展示记录，实际分配用 co_next_id（随进程切换）
        old["next_cid"] = _CO_NEXT_ID
    else:
        # The PID table may have created a metadata-only state before the
        # first poll. Seed it once so launch-time roots/config are not lost.
        state = _PROC_STATES.setdefault(pid, _new_process_state(pid, name))
        if not state.get("initialized"):
            state.update(_snapshot_process_state())
            state["initialized"] = True
    state = _PROC_STATES.setdefault(pid, _new_process_state(pid, name))
    if name:
        state["name"] = name
    state["initialized"] = True
    _ACTIVE_STATE_PID = pid
    for key, global_name in _PROC_STATE_GLOBALS:
        globals()[global_name] = state[key]


# -------------------------
# Program identity (event-driven + PC ranges)
# -------------------------

# 事件驱动：init_user hook 命中时由 TS 侧经 ardb-set-current-program 更新
_CURRENT_USER_PROGRAM = "user"

# 默认内存区间（与 launch.json 的 kernel_memory_ranges/user_memory_ranges 一致，
# 可经 ardb-set-memory-ranges 覆盖）
_KERNEL_RANGES = [(0xFFFFFFC000000000, 0xFFFFFFFFFFFFFFFF)]
_USER_RANGES = [(0x0000000000000000, 0x0000004000000000)]


def _normalize_program_name(name: str) -> str:
    """去掉程序名前导斜杠（task 名常为 "/pipetest" 形式）。"""
    s = name.strip()
    return s[1:] if s.startswith("/") else s


def _in_addr_ranges(pc: int, ranges) -> bool:
    for lo, hi in ranges:
        if lo <= pc <= hi:
            return True
    return False


def _classify_pc(pc: int) -> str:
    """按 PC 分类程序：内核区间 -> "kernel"；复位向量等保留区（停靠 hart）-> "unknown"；
    其余（用户区间）-> 事件驱动的当前用户程序。"""
    if _in_addr_ranges(pc, _KERNEL_RANGES):
        return "kernel"
    if pc < 0x2000:
        # RISC-V 复位向量区：QEMU 停靠的 hart 停在此处，不属于任何程序
        return "unknown"
    return _normalize_program_name(_CURRENT_USER_PROGRAM)


# [ardb-space-fix] 已知内核 crate 前缀（按符号名的第一段判断）
_KERNEL_CRATES = (
    "task_management", "trampoline", "executor", "syscall", "syscalls",
    "arch_boot", "axhal", "axlog", "axconfig", "axcpu", "axalloc",
    "runtime", "taskctx", "async_mem", "async_vfs", "async_io",
    "async_net", "async_fs", "axsync", "axtask", "spin", "kernel",
    "uruntime", "sync", "vfs", "page_table", "linked_list",
)


def _space_of_symbol(sym: str) -> str:
    """[ardb-space-fix] 按符号名判断特权级。

    优先看 crate 前缀；用户程序名由 _CURRENT_USER_PROGRAM / _active_program 给出。
    """
    if not sym:
        return "unknown"

    # [ardb-space-fix3] 1) 符号里出现用户 crate 名 → 归用户（最高优先）
    # 注意泛型参数形态 {async_block#0}<pipetest::main::...>，
    # 用户 crate 前面是 '<' 或 ':'，所以直接查 "<uc>::" / "::<uc>::" / 开头。
    # [ardb-space-fix4] 候选来源：全局变量 + 进程表里读到的真实程序名
    user_cands = [_CURRENT_USER_PROGRAM, _active_program]
    try:
        user_cands.extend(_PID_TO_NAME.values())
    except Exception:
        pass
    for uc in user_cands:
        if not uc or uc in ("kernel", "unknown", "user"):
            continue
        if (sym.startswith(uc + "::")
                or f"::{uc}::" in sym
                or f"<{uc}::" in sym
                or f"::{uc}::{uc}" in sym):
            return "user"

    # 2) 首段是已知内核 crate 或 ax* 前缀 → kernel
    head = sym.split("::", 1)[0]
    if head in _KERNEL_CRATES:
        return "kernel"
    if head.startswith("ax") and len(head) > 2:
        return "kernel"

    # 3) 运行库：交给地址兜底
    if head in ("core", "alloc", "std", "compiler_builtins"):
        return "unknown"

    # 4) 无 crate 前缀的自由函数（如 schedule_with_sp_change、musl 的 main）。
    # [ardb-space-musl] 不能一律判内核——musl 的 C 函数也是无前缀的。
    # 交给调用方用地址兜底（返回 unknown 即可）。
    if "::" not in sym:
        return "unknown"

    return "unknown"


def _space_of(addr: int) -> str:
    """[ardb-space] 按地址返回 "kernel" / "user" / "unknown"。

    与 _classify_pc 用同一套区间：
    - 落在 _KERNEL_RANGES -> kernel
    - 低于复位向量区 -> unknown（QEMU 停靠的 hart）
    - 其余 -> user
    """
    try:
        if _in_addr_ranges(addr, _KERNEL_RANGES):
            return "kernel"
        if addr < 0x2000:
            return "unknown"
        return "user"
    except Exception:
        return "unknown"


def _current_program() -> str:
    """判定当前选中线程（命中 vCPU）所属程序：内核 or 事件驱动的当前用户程序。"""
    try:
        pc = _current_pc()
    except Exception:
        return "kernel"
    return _classify_pc(pc)


def _ensure_active_program() -> None:
    """判定当前命中 vCPU 的程序并激活其状态桶（幂等，O(1) 早退）。"""
    _activate_program(_current_program())


# -------------------------
# Low-level helpers
# -------------------------

CALL_MNEMONIC_RE = re.compile(
    # x86 call/callq/callplt；RISC-V call 伪指令由 "call" 覆盖、jal（直接）、
    # jalr（间接，rd=zero 是 tail call 不记录；调试机实测格式 "jalr 874(ra)" /
    # "jalr -774(ra)"，位移可为负故不能依赖尾部词边界）、压缩形式 c.jalr/c.j；
    # AArch64 bl（直接）/blr（间接）
    r"^\s*(?:call\w*|jalr\s+(?!zero\b)|jal\b|c\.jalr|c\.j\b|bl\b|blr\b)",
    re.IGNORECASE)
HEX_ADDR_RE = re.compile(r"(0x[0-9a-fA-F]+)")

def _ptr_size() -> int:
    try:
        return gdb.lookup_type("char").pointer().sizeof
    except gdb.error:
        try:
            return gdb.lookup_type("unsigned char").pointer().sizeof
        except gdb.error:
            return 8

def _read_ptr(addr: int) -> int:
    inf = gdb.selected_inferior()
    ps = _ptr_size()
    mem = inf.read_memory(addr, ps).tobytes()
    if ps == 8:
        return struct.unpack("<Q", mem)[0]
    return struct.unpack("<I", mem)[0]

def _reg_u64(name: str) -> int:
    val = int(gdb.parse_and_eval(f"${name}"))
    # Mask to unsigned — GDB may return negative Python ints for addresses
    # with the high bit set (e.g. RISC-V kernel pointers above 0x80000000...).
    # Without this, hex(this_ptr) produces negative hex strings like
    # "-0x3f7fcae370" which the TS-side parseAddr can't classify as kernel/user.
    ps = _ptr_size()
    mask = (1 << (ps * 8)) - 1
    return val & mask

def _arg_reg() -> str:
    """Return the register name for the first C argument on the current architecture."""
    try:
        arch = gdb.selected_frame().architecture().name()
    except Exception:
        return "rdi"
    if "riscv" in arch:
        return "a0"
    if "aarch64" in arch:
        return "x0"
    return "rdi"  # x86_64

def _arg_reg() -> str:
    """Return the register name for the first C argument on the current architecture."""
    try:
        arch = gdb.selected_frame().architecture().name()
    except Exception:
        return "rdi"
    if "riscv" in arch:
        return "a0"
    if "aarch64" in arch:
        return "x0"
    return "rdi"  # x86_64

def _current_pc() -> int:
    return int(gdb.parse_and_eval("$pc"))

def _current_function_name() -> str:
    f = gdb.selected_frame()
    return f.name() or "<unknown>"

def _normalize_addr(addr):
    try:
        a = int(addr)
    except Exception:
        try:
            a = int(str(addr), 0)
        except Exception:
            return None

    try:
        ptr_bits = _ptr_size() * 8
        mask = (1 << ptr_bits) - 1
        a &= mask
    except Exception:
        pass

    return a

def _info_symbol_raw(addr):
    a = _normalize_addr(addr)
    if a is None:
        return ""
    try:
        return gdb.execute(f"info symbol 0x{a:x}", to_string=True).strip()
    except gdb.error:
        return ""

def _info_symbol_name(addr: int) -> str:
    s = _info_symbol_raw(addr)
    s = s.split(" in section")[0].strip()
    s = s.split(" + ")[0].strip()
    return s

def _find_pc_function_name(addr: int) -> str | None:
    try:
        sym = gdb.find_pc_function(addr)
        if sym is None:
            return None
        n = getattr(sym, "print_name", None)
        if n:
            return str(n)
        n2 = getattr(sym, "name", None)
        if n2:
            return str(n2)
        return str(sym)
    except Exception:
        return None

def _function_range() -> tuple[int, int] | None:
    blk = gdb.selected_frame().block()
    while blk is not None and blk.function is None:
        blk = blk.superblock
    if blk is None or blk.start is None or blk.end is None:
        return None
    return (int(blk.start), int(blk.end))

def _direct_call_target_from_asm(asm: str) -> int | None:
    """仅对直接调用文本抠目标立即数；间接形式返回 None（安装时无法判定）。"""
    s = asm.strip()
    # 间接调用形式（寄存器/内存槽目标）不在此解析
    if "*" in s or s.startswith("jalr") or s.startswith("c.jalr") or s.startswith("blr"):
        return None
    if "0x" not in s:
        return None
    m = HEX_ADDR_RE.search(s)
    if m is None:
        return None
    return int(m.group(1), 16)

def _should_install_callsite(target_addr: int) -> bool:
    """安装时过滤：判定与命中时 _pick_interesting_callee 的三路径完全一致。
    True = 直接调用目标值得插桩。"""
    if _whitelist_enabled() and _WHITELIST_ADDR_READY:
        if _whitelist_allows_by_addr(target_addr):
            return True
        for n in _callee_candidates(target_addr):
            n2 = _normalize_sym_name(n)
            if _whitelist_allows_by_name(n2):
                return True
        return False

    if _whitelist_enabled():
        for n in _callee_candidates(target_addr):
            n2 = _normalize_sym_name(n)
            if _whitelist_allows_by_name(n2):
                return True
        return False

    # 无白名单：只看 poll-ish 名字
    for n in _callee_candidates(target_addr):
        if _is_pollish_name(n):
            return True
    return False

def _collect_call_sites() -> list[int]:
    r = _function_range()
    if r is None:
        raise gdb.error("cannot get function range")
    start, end = r
    arch = gdb.selected_frame().architecture()
    insns = arch.disassemble(start, end)

    out = []
    seen = set()
    for ins in insns:
        asm = ins.get("asm", "").strip()
        if not CALL_MNEMONIC_RE.match(asm):
            continue
        a = int(ins["addr"])
        if a in seen:
            continue
        # 直接调用：安装时解析目标并按白名单/启发式过滤（与命中时判定一致）；
        # 间接调用：目标在寄存器/内存槽，运行时才知道，全部照插。
        target = _direct_call_target_from_asm(asm)
        if target is not None and not _should_install_callsite(target):
            continue
        out.append(a)
        seen.add(a)

    return out[:MAX_CALLSITES_PER_FN]

def _current_asm() -> str:
    pc = _current_pc()
    arch = gdb.selected_frame().architecture()
    insns = arch.disassemble(pc, pc + 16)
    for ins in insns:
        if int(ins["addr"]) == pc:
            return ins.get("asm", "")
    return gdb.execute("x/i $pc", to_string=True).strip()

def _jalr_operands_from_asm(asm: str) -> tuple[str, int] | None:
    """解析 RISC-V jalr 反汇编形态，返回 (基址寄存器, 位移)。None = 非 jalr。

    调试机实测格式（riscv64-unknown-elf-gdb）："jalr 874(ra)" / "jalr -774(ra)"
    ——无逗号、位移+括号基址寄存器（Rust/RISC-V 的调用基本全走 auipc+jalr，
    反汇编器解析成该形态）；其余形态做防御性覆盖。"""
    s = asm.strip()

    # 实测主形态：jalr off(reg)
    m = re.search(r"jalr\s+([\-0-9a-fx]+)\((\w+)\)", s)
    if m:
        off_s, reg = m.group(1), m.group(2)
        off = int(off_s, 16) if off_s.startswith(("0x", "-0x")) else int(off_s, 10)
        return reg, off

    # 带逗号的变体：jalr rd, off(reg)
    m = re.search(r"jalr\s+\w+\s*,\s*([\-0-9a-fx]+)\((\w+)\)", s)
    if m:
        off_s, reg = m.group(1), m.group(2)
        off = int(off_s, 16) if off_s.startswith(("0x", "-0x")) else int(off_s, 10)
        return reg, off

    # 零偏移缩写：jalr reg
    m = re.match(r"jalr\s+(\w+)\s*$", s)
    if m:
        return m.group(1), 0

    # 压缩形式：c.jalr rs
    m = re.match(r"c\.jalr\s+(\w+)\s*$", s)
    if m:
        return m.group(1), 0

    return None

def _resolve_call_target_from_asm(asm: str) -> int | None:
    s = asm.strip()

    # direct call (has immediate 0xADDR)
    if "call" in s and "0x" in s and "*0x" not in s:
        m = HEX_ADDR_RE.search(s)
        if m:
            return int(m.group(1), 16)

    # call *%reg
    m = re.search(r"call\w*\s+\*\%([a-z0-9]+)\b", s)
    if m:
        return _reg_u64(m.group(1))

    # call *disp(%rip)  (x86_64: ff 15 disp32 ; instruction length is 6 bytes)
    m = re.search(r"call\w*\s+\*([\-0-9a-fx]+)\(\%rip\)", s)
    if m:
        disp_s = m.group(1)
        disp = int(disp_s, 16) if disp_s.startswith(("0x", "-0x")) else int(disp_s, 10)
        pc = _current_pc()
        slot = pc + 6 + disp  # RIP-relative base = next instruction
        return _read_ptr(slot)

    # call *disp(%reg)
    m = re.search(r"call\w*\s+\*([\-0-9a-fx]+)\(\%([a-z0-9]+)\)", s)
    if m:
        disp_s, base = m.group(1), m.group(2)
        disp = int(disp_s, 16) if disp_s.startswith(("0x", "-0x")) else int(disp_s, 10)
        slot = _reg_u64(base) + disp
        return _read_ptr(slot)

    # RISC-V: jal ra, 0xADDR —— 直接调用（jal 后面必须跟空白，排除 jalr）
    if re.match(r"jal\s", s) and "0x" in s:
        m = HEX_ADDR_RE.search(s)
        if m:
            return int(m.group(1), 16)
        return None

    # RISC-V: jalr 的多种反汇编形态 → 目标 = 基址寄存器 + 位移
    operands = _jalr_operands_from_asm(s)
    if operands is not None:
        reg, off = operands
        return _reg_u64(reg) + off

    return None


# -------------------------
# __awaitee extraction (best-effort)
# -------------------------

def _pollsym_to_envtype(poll_sym: str) -> str | None:
    s = poll_sym
    s = s.replace("{async_fn#", "{async_fn_env#")
    s = s.replace("{async_block#", "{async_block_env#")
    return s if s != poll_sym else None


def _read_env_state(poll_sym: str, this_ptr: int):
    """
    Read the state discriminant from an async env struct.

    Returns a value suitable for the snapshot 'state' field:
      - An integer (the raw __state discriminant) if readable
      - A string like "N/A" if the env type can't be resolved
      - Falls back to reading the first field of the env struct
        if __state is not present (e.g. manual Future impls)
    """
    if not this_ptr:
        return "N/A"

    env_type_name = _pollsym_to_envtype(poll_sym)
    if not env_type_name:
        return "N/A"

    try:
        env_t = gdb.lookup_type(env_type_name)
        env_val = gdb.Value(this_ptr).cast(env_t.pointer()).dereference()

        # Primary: try the well-known __state field
        try:
            return int(env_val["__state"])
        except Exception:
            pass

        # Fallback: read the first field as discriminant
        # (common for manually implemented futures where the first
        #  field is often a bool or enum indicating completion)
        try:
            fields = env_t.fields()
            if fields:
                first_val = env_val[fields[0].name]
                first_code = first_val.type.strip_typedefs().code
                if first_code in (gdb.TYPE_CODE_INT, gdb.TYPE_CODE_BOOL,
                                  gdb.TYPE_CODE_ENUM):
                    return int(first_val)
        except Exception:
            pass

    except Exception:
        pass

    return "N/A"

def _try_read_awaitee_from_current_poll(poll_sym: str):
    env_type_name = _pollsym_to_envtype(poll_sym)
    if not env_type_name:
        return None

    try:
        env_t = gdb.lookup_type(env_type_name)
    except gdb.error:
        return None

    # x86_64 SysV: rdi = env ptr
    try:
        env_ptr = _reg_u64(_arg_reg())
    except Exception:
        return None

    if env_ptr == 0:
        return None

    try:
        env_val = gdb.Value(env_ptr).cast(env_t.pointer()).dereference()
        state = int(env_val["__state"])
    except gdb.error:
        return None

    variant_map = {}
    for f in env_t.fields():
        if f.name is not None and re.fullmatch(r"\d+", str(f.name)):
            variant_map[int(f.name)] = f.type

    vt = variant_map.get(state)
    if vt is None:
        return None

    try:
        payload = env_val.address.cast(vt.pointer()).dereference()
        awaitee = payload["__awaitee"]
        return (str(awaitee.type), str(awaitee))
    except gdb.error:
        return None

def _child_poll_symbol_from_awaitee_type(awa_ty: str) -> str | None:
    if "{async_fn_env#" in awa_ty:
        return awa_ty.replace("{async_fn_env#", "{async_fn#")
    if "{async_block_env#" in awa_ty:
        return awa_ty.replace("{async_block_env#", "{async_block#")
    return None


# -------------------------
# Whitelist (PIE/ASLR-safe via per-run addr map)
# -------------------------

def _default_whitelist_path() -> str | None:
    cwd = os.getcwd()
    temp_dir = os.environ.get("ASYNC_RUST_DEBUGGER_TEMP_DIR")
    if not temp_dir:
        return None
    return os.path.join(cwd, temp_dir, "poll_functions.txt")

def _grouped_json_path() -> str:
    """按当前 objfile 组合定位 grouped JSON：缓存文件优先，回退固定路径。"""
    from async_rust_debugger.static_analysis import gen_whitelist
    temp_dir = os.environ.get("ASYNC_RUST_DEBUGGER_TEMP_DIR")
    if not temp_dir:
        raise RuntimeError("ASYNC_RUST_DEBUGGER_TEMP_DIR is not set")
    fixed = os.path.join(os.getcwd(), temp_dir, "poll_functions_grouped.json")
    try:
        cache_file = gen_whitelist._cache_file_for_key(gen_whitelist._current_objfile_key())
        if os.path.exists(cache_file):
            return cache_file
    except Exception:
        pass
    return fixed

def _load_whitelist_file(path: str):
    """
    Supports:
      - exact:  minimal::sync_a
      - prefix: minimal::block_on*   (matches any symbol starting with that prefix)
    Also supports existing "idx sym" format.
    Returns: (exact_set, prefix_list)
    """
    exact: set[str] = set()
    prefix: list[str] = []
    with open(path, "r", encoding="utf-8") as fp:
        for raw in fp:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            sym = parts[1] if (len(parts) >= 2 and parts[0].isdigit()) else line

            if sym.endswith("*"):
                prefix.append(sym[:-1])
            else:
                exact.add(sym)

    return exact, prefix

def _invalidate_whitelist_addrs():
    global _WHITELIST_ADDR_MAP, _WHITELIST_ADDR_READY, _WHITELIST_ADDR_OBJFILES
    _WHITELIST_ADDR_MAP = {}
    _WHITELIST_ADDR_READY = False
    _WHITELIST_ADDR_OBJFILES = set()

def _try_addr_by_lookup_global_symbol(name: str) -> int | None:
    try:
        sym = gdb.lookup_global_symbol(name)
        if sym is None:
            return None
        v = sym.value()
        voidp = gdb.lookup_type("char").pointer()
        return int(v.cast(voidp))
    except Exception:
        return None

def _try_addr_by_info_address(name: str) -> int | None:
    for expr in (name, f"'{name}'"):
        try:
            out = gdb.execute(f"info address {expr}", to_string=True)
        except gdb.error:
            continue
        m = HEX_ADDR_RE.search(out)
        if m:
            return int(m.group(1), 16)
    return None

def _whitelist_enabled() -> bool:
    return (_WHITELIST_EXACT is not None) or (_WHITELIST_PREFIX is not None)

def _normalize_sym_name(sym: str) -> str:
    # strip PLT suffix if present
    if sym.endswith("@plt"):
        return sym[:-4]
    return sym

def _whitelist_allows_by_name(sym: str) -> str | None:
    if not _whitelist_enabled():
        return sym  # no whitelist => allow

    if _WHITELIST_EXACT is not None and sym in _WHITELIST_EXACT:
        return sym

    if _WHITELIST_PREFIX:
        for p in _WHITELIST_PREFIX:
            if sym.startswith(p):
                return sym

    return None

def _build_whitelist_addr_map_if_needed(caller_is_user_visible: bool):
    global _WHITELIST_ADDR_READY, _WHITELIST_ADDR_MAP, _WHITELIST_ADDR_OBJFILES

    # addr-map only for exact symbols
    if _WHITELIST_EXACT is None or _WHITELIST_ADDR_READY:
        return

    resolved = 0
    total = len(_WHITELIST_EXACT)
    addr_map = {}
    objfiles: set[str] = set()

    for name in _WHITELIST_EXACT:
        # 一次 lookup 同时拿地址与所属 objfile（构建时记录 objfile，
        # 供 save/restore 的多 objfile 检测使用）
        addr = None
        try:
            sym = gdb.lookup_global_symbol(name)
            if sym is not None:
                addr = int(sym.value().cast(gdb.lookup_type("char").pointer()))
                try:
                    objfiles.add(sym.symtab.objfile.filename)
                except Exception:
                    pass
        except Exception:
            addr = None
        if addr is None:
            addr = _try_addr_by_info_address(name)
        if addr is None:
            continue
        addr_map[int(addr)] = name
        resolved += 1

    _WHITELIST_ADDR_MAP = addr_map
    _WHITELIST_ADDR_OBJFILES = objfiles
    _WHITELIST_ADDR_READY = True

    if caller_is_user_visible and PRINT_WHITELIST_ADDR_STATS:
        prefix_n = len(_WHITELIST_PREFIX) if _WHITELIST_PREFIX else 0
        _log_ard(f"[ARD] whitelist addrs: {resolved}/{total} resolved (exact), prefix={prefix_n}")

def _whitelist_allows_by_addr(target_addr: int) -> str | None:
    if _WHITELIST_EXACT is None or not _WHITELIST_ADDR_READY:
        return None
    return _WHITELIST_ADDR_MAP.get(int(target_addr))

def _shift_addr_map(addr_map: dict, delta: int) -> dict:
    """把地址表整体平移 delta（同一 ELF 换基址时使用）。"""
    if delta == 0:
        return dict(addr_map)
    return {a + delta: name for a, name in addr_map.items()}

def _resolve_anchor_delta(cached_map: dict) -> int | None:
    """锚点校验：解析缓存表中最小地址符号的当前地址，返回新址与旧址之差。
    None = 无法解析（放弃复用，回退懒重建）。"""
    if not cached_map:
        return None
    old_addr = min(cached_map.keys())
    name = cached_map[old_addr]
    new_addr = _try_addr_by_lookup_global_symbol(name)
    if new_addr is None:
        new_addr = _try_addr_by_info_address(name)
    if new_addr is None:
        return None
    return new_addr - old_addr

# -------------------------
# Logging helpers (runtime)
# -------------------------

def _default_log_path() -> str | None:
    cwd = os.getcwd()
    temp_dir = os.environ.get("ASYNC_RUST_DEBUGGER_TEMP_DIR")
    if not temp_dir:
        return None
    return os.path.join(cwd, temp_dir, "ardb.log")

def _diag_log_path() -> str | None:
    cwd = os.getcwd()
    temp_dir = os.environ.get("ASYNC_RUST_DEBUGGER_TEMP_DIR")
    if not temp_dir:
        return None
    return os.path.join(cwd, temp_dir, "ardb_diag.log")

def _DIAG_LOG(message: str):
    """Diagnostic log for debugging save/restore flow. Always writes to file and GDB console."""
    path = _diag_log_path()
    if path:
        try:
            log_dir = os.path.dirname(path)
            if not os.path.exists(log_dir):
                os.makedirs(log_dir, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fp:
                fp.write(message + "\n")
        except Exception:
            pass
    gdb.write("[DIAG] " + message + "\n")

def _log_ard(message: str, to_console: bool = False):
    """
    双轨日志记录：
    - 始终尝试写入磁盘文件 (ardb.log) 以供开发者检查。
    - 根据 to_console 参数决定是否实时打印到 GDB 终端。
    """
    path = _default_log_path()
    if path:
        try:
            # 确保 temp 目录存在（如果之前没生成白名单的话）
            log_dir = os.path.dirname(path)
            if not os.path.exists(log_dir):
                os.makedirs(log_dir, exist_ok=True)
                
            with open(path, "a", encoding="utf-8") as fp:
                fp.write(message + "\n")
        except Exception:
            pass

    if to_console:
        gdb.write(message + "\n")

# -------------------------
# Callee selection
# -------------------------

def _is_pollish_name(sym_name: str) -> bool:
    return ("::poll" in sym_name) or ("{async_fn#" in sym_name) or ("{async_block#" in sym_name)

def _is_async_symbol(sym_name: str) -> bool:
    """
    Check whether a symbol is an async function.
    Uses the same criteria as gen_whitelist._classify_symbol:
    1. Name contains {async_fn# or {async_block# (compiler-generated async)
    2. Symbol is in the async set from the grouped whitelist (e.g. manual Future::poll impls)
    """
    if ("{async_fn#" in sym_name) or ("{async_block#" in sym_name):
        return True
    if _ASYNC_SYMBOL_SET is not None and sym_name in _ASYNC_SYMBOL_SET:
        return True
    return False

def _load_async_symbol_set_from_grouped():
    """
    Load the async symbol set from poll_functions_grouped.json.
    Called after whitelist generation or when the grouped JSON is first read.
    """
    global _ASYNC_SYMBOL_SET
    temp_dir = os.environ.get("ASYNC_RUST_DEBUGGER_TEMP_DIR")
    if not temp_dir:
        return
    grouped_path = os.path.join(os.getcwd(), temp_dir, "poll_functions_grouped.json")
    if not os.path.exists(grouped_path):
        return
    try:
        with open(grouped_path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        async_set = set()
        for crate_info in data.get("crates", {}).values():
            for sym in crate_info.get("symbols", []):
                if sym.get("kind") == "async":
                    async_set.add(sym["name"])
        _ASYNC_SYMBOL_SET = async_set
    except Exception:
        pass


def _extract_raw_ptr(val: gdb.Value, depth: int = 0) -> int:
    """
    Recursively unwrap a GDB value to extract the raw memory address.

    Handles common Rust wrapper types:
      - Pin<P>      → struct with '__pointer' or 'pointer' field
      - Box<T>      → struct with 'pointer' field (Unique) containing '*mut T'
      - &mut T / &T → TYPE_CODE_REF / TYPE_CODE_RVALUE_REF
      - *mut T / *const T → TYPE_CODE_PTR
      - Unique<T>   → struct with 'pointer' field (NonNull) → inner '*const T'
      - NonNull<T>  → struct with 'pointer' field → '*const T'

    Recursion depth is capped to avoid infinite loops on pathological types.
    """
    if depth > 8:
        return int(val) if val else 0

    try:
        ty = val.type.strip_typedefs()
        code = ty.code

        # Pointer or reference — this is what we want
        if code in (gdb.TYPE_CODE_PTR, gdb.TYPE_CODE_REF, gdb.TYPE_CODE_RVALUE_REF):
            return int(val)

        # Struct — drill into known wrapper fields
        if code == gdb.TYPE_CODE_STRUCT:
            # Try well-known inner-pointer field names in priority order
            for field_name in ('__pointer', 'pointer', 'data', 'inner', 'value'):
                try:
                    inner = val[field_name]
                    result = _extract_raw_ptr(inner, depth + 1)
                    if result > 0xffff:  # looks like a valid pointer
                        return result
                except Exception:
                    pass

            # Generic single-field struct (common in Rust newtypes)
            try:
                fields = ty.fields()
                if len(fields) == 1:
                    inner = val[fields[0].name]
                    result = _extract_raw_ptr(inner, depth + 1)
                    if result > 0xffff:
                        return result
            except Exception:
                pass

        # Fallback — direct integer conversion
        result = int(val)
        return result if result > 0xffff else 0
    except Exception:
        return 0


def _callee_candidates(addr: int) -> list[str]:
    cands = []
    n1 = _find_pc_function_name(addr)
    if n1:
        cands.append(n1.strip())
    n2 = _info_symbol_name(addr)
    if n2:
        cands.append(n2.strip())

    seen = set()
    out = []
    for s in cands:
        s2 = s.strip()
        if s2 and s2 not in seen:
            out.append(s2)
            seen.add(s2)
    return out

def _pick_interesting_callee(target_addr: int) -> str | None:
    # whitelist enabled + addr-map ready: prefer addr hit, else fallback to name
    if _whitelist_enabled() and _WHITELIST_ADDR_READY:
        hit = _whitelist_allows_by_addr(target_addr)
        if hit:
            return hit
        # address miss: fallback to name-based match (prefix/plt/monomorph)
        for n in _callee_candidates(target_addr):
            n2 = _normalize_sym_name(n)
            if _whitelist_allows_by_name(n2):
                return n2
        return None

    # whitelist enabled but addr-map not ready: name-based match
    if _whitelist_enabled():
        for n in _callee_candidates(target_addr):
            n2 = _normalize_sym_name(n)
            if _whitelist_allows_by_name(n2):
                return n2
        return None

    # no whitelist: heuristic (only poll-ish)
    for n in _callee_candidates(target_addr):
        if _is_pollish_name(n):
            return n
    return None


# -------------------------
# Run-scoped cleanup (PIE/ASLR safe)
# -------------------------

def _cleanup_run_scoped():
    _DIAG_LOG("[DIAG] _cleanup_run_scoped() called: "
              f"|_RUN_SCOPED_BPS|={len(_RUN_SCOPED_BPS)}, "
              f"|_CALLSITE_INSTALLED_FOR_FN|={len(_CALLSITE_INSTALLED_FOR_FN)}, "
              f"|_CO_BY_KEY|={len(_CO_BY_KEY)}, "
              f"|_ACTIVE_ROOTS|={len(_ACTIVE_ROOTS)}, "
              f"|_CREATED_BPS|={len(_CREATED_BPS)}")
    for bp in list(_RUN_SCOPED_BPS):
        try:
            bp.delete()
        except Exception:
            pass
    _RUN_SCOPED_BPS.clear()

    _CALLSITE_INSTALLED_FOR_FN.clear()
    _CALLSITE_ADDRS_BY_FN.clear()
    _invalidate_whitelist_addrs()

    _TLS_STACK.clear()
    _CO_BY_KEY.clear()
    _CO_META.clear()
    _CO_POLL_SEQ.clear()
    global _CO_NEXT_ID
    _CO_NEXT_ID = 1
    _DIAG_LOG("[DIAG] _cleanup_run_scoped() done: all run-scoped state cleared")

def _on_exited(event):
    _DIAG_LOG("[DIAG] _on_exited() fired")
    _profile_report()
    _cleanup_run_scoped()

def _on_new_objfile(event):
    objfile_name = getattr(event, 'new_objfile', None)
    if objfile_name is not None:
        try:
            _DIAG_LOG(f"[DIAG] _on_new_objfile() fired: {objfile_name.filename}")
        except Exception:
            _DIAG_LOG("[DIAG] _on_new_objfile() fired: (unable to get filename)")
    else:
        _DIAG_LOG("[DIAG] _on_new_objfile() fired")
    _cleanup_run_scoped()

# -------------------------
# Breakpoints
# -------------------------

def _breakpoint_allowed(program: str) -> bool:
    """断点程序门控：空归属（内核断点）= 放行；否则必须等于当前激活程序。
    两侧都做程序名归一化（task 名可能带前导 "/"）。"""
    if not program:
        return True
    return _normalize_program_name(program) == _normalize_program_name(_active_program or "")


# [ardb-kernel-bp-no-program] 判断符号是否属于内核（地址落在内核区间）。
def _is_kernel_symbol(sym: str) -> bool:
    addr = _resolve_sym_addr(sym)
    if not addr:
        return False
    try:
        return _in_addr_ranges(int(addr, 16), _KERNEL_RANGES)
    except Exception:
        return False


# [ardb-bp-by-addr] 把 Rust 符号名解析成加载地址。
# 必须用地址创建断点：GDB 命令行里 '#' 是注释符，
# 'syscall::f::{async_fn#0}' 会被截断成 'syscall::f::{async_fn'，静默失效。
def _resolve_sym_addr(sym: str) -> str | None:
    """返回 '0x...' 形式地址（仅作调试辅助，不用于创建断点）。

    [ardb-bp-quoted] 不再用于创建断点：gdb.Breakpoint('"符号名"') 能直接
    正确解析含 '#' 的 Rust 符号，比解析地址更可靠。
    """
    if not sym:
        return None
    s = sym.strip().lstrip("*")
    if s.startswith("0x"):
        return s
    try:
        out = gdb.execute('info address "%s"' % s.replace('"', '\\"'), to_string=True)
        for line in out.splitlines():
            line = line.strip()
            if " at address 0x" in line:
                return "0x" + line.split(" at address 0x", 1)[1].split()[0].strip(".")
    except Exception:
        pass
    return None


class PollEntryBP(gdb.Breakpoint):
    def __init__(self, location: str, poll_sym: str | None, internal: bool, temporary: bool = False, program: str = ""):
        # [ardb-bp-by-addr] 符号名含 '#' 时 GDB 会把它当注释，断点静默失效。
        # 统一解析成 '*0x...' 再创建断点。
        spec = location
        if isinstance(location, str):
            stripped = location.strip()
            if not stripped.startswith('*') and not stripped.startswith('0x'):
                # [ardb-bp-quoted] 符号名含 '#' 或 '::' 时用引号包裹，
                # 让 GDB 按完整符号名解析（裸写会被 '#' 截断）。
                spec = '"%s"' % stripped.replace('"', '\\"')
        super().__init__(spec, type=gdb.BP_BREAKPOINT, internal=internal, temporary=temporary)
        self.silent = True
        self.poll_sym = poll_sym or ""
        self.internal = internal
        self.program = program
        _CREATED_BPS.append(self)

        # addr breakpoints / finish breakpoints are run-scoped
        if isinstance(location, str) and location.strip().startswith("*"):
            _RUN_SCOPED_BPS.append(self)

    @_profiled("poll_entry")
    def stop(self) -> bool:
        t_s = _profile_now()
        # [ardb-pid-cache] 内核态 poll 时刷新活跃进程 pid（用户态读不到内核地址）
        try:
            _pc_now = _current_pc()
            if _in_addr_ranges(_pc_now, _KERNEL_RANGES):
                _refresh_active_pid_in_kernel()
        except Exception:
            pass
        # TaskInner.process_id is authoritative in kernel space. In user space
        # gp cannot safely address TaskInner, so use the PID cached in kernel.
        try:
            _pc_for_pid = _current_pc()
            if _in_addr_ranges(_pc_for_pid, _KERNEL_RANGES):
                _state_pid = _current_pid()
            else:
                _state_pid = _ACTIVE_PID_BY_THREAD.get(_thread_id(), 0) or _program_pid()
            _state_pid = int(_state_pid or 0)
            _activate_process(_state_pid, _pid_name(_state_pid))
        except Exception:
            pass

        # 程序门控：先激活命中 vCPU 的程序桶，再核对断点归属；
        # 交叉命中（多程序并行）静默继续，零错记。
        try:
            _ensure_active_program()
        except Exception:
            pass
        if not _breakpoint_allowed(self.program):
            return False
        # [ardb-kernel-latch-all] 所有内核断点（program 为空 = 内核归属）
        # 每个符号只停第一次。内核异步函数被极频繁 poll，全停必然把程序拖死；
        # 只停首次既能抓到内核协程，又不阻断执行。
        try:
            if not self.program and self.poll_sym:
                # [ardb-kernel-budget] 预算耗尽：内核断点全部静默，只记录
                if _KERNEL_STOPS_USED[0] >= _KERNEL_STOP_BUDGET:
                    _bp_ptr = _reg_u64(_arg_reg()) or 0
                    _bp_cid, _ = _get_or_make_coro_id(self.poll_sym, _bp_ptr)
                    try:
                        _CO_POLL_SEQ[_bp_cid] = _CO_POLL_SEQ.get(_bp_cid, 0) + 1
                        _SEEN_COROS[_bp_cid] = {
                            "poll": _CO_POLL_SEQ.get(_bp_cid, 0),
                            "pid": int(_ACTIVE_STATE_PID or 0),
                        }
                    except Exception:
                        pass
                    return False
                if self.poll_sym in _HOT_LATCHED:
                    # 已停过：继续记录协程状态但不打断
                    _latch_ptr = _reg_u64(_arg_reg()) or 0
                    _latch_cid, _latch_new = _get_or_make_coro_id(
                        self.poll_sym, _latch_ptr)
                    try:
                        _CO_POLL_SEQ[_latch_cid] = _CO_POLL_SEQ.get(_latch_cid, 0) + 1
                    except Exception:
                        pass
                    # [ardb-seen-coros] 留存记录，供快照显示"已结束的协程"
                    try:
                        _SEEN_COROS[_latch_cid] = {
                            "poll": _CO_POLL_SEQ.get(_latch_cid, 0),
                            "pid": int(_ACTIVE_STATE_PID or 0),
                        }
                    except Exception:
                        pass
                    return False
                _HOT_LATCHED.add(self.poll_sym)
                # [ardb-kernel-budget] 这次会真正停住，消耗一次预算
                _KERNEL_STOPS_USED[0] += 1
        except Exception:
            pass
        fn = _current_function_name()

        # ---- coro context enter (best-effort) ----
        tid = _thread_id()
        try:
            this_ptr = _reg_u64(_arg_reg())   # x86_64 SysV: first arg (env ptr)
        except Exception:
            this_ptr = 0

        poll_sym = self.poll_sym or fn
        cid = 0
        is_new = False
        depth = -1

        if poll_sym and this_ptr and _is_async_symbol(poll_sym):
            cid, is_new = _get_or_make_coro_id(poll_sym, this_ptr)
            # [ardb-seen-coros-4] 内核协程一经创建就留存记录（含首次命中的这次），
            # 这样即使它很快就结束，快照里仍能显示。
            try:
                if not self.program:
                    _SEEN_COROS[cid] = {
                        "poll": _CO_POLL_SEQ.get(cid, 0) + 1,
                        "pid": int(_ACTIVE_STATE_PID or 0),
                    }
            except Exception:
                pass
            # The PID context was resolved above using TaskInner in kernel
            # space or the per-thread cache in user space. Keep kernel tasks
            # (pid=0) in their own state instead of borrowing a stale user PID.
            try:
                # [ardb-pid-lock-kernel] 协程的 pid 在首次 poll 时确定并锁死。
                # 原实现每次 poll 都用当前 _ACTIVE_STATE_PID 覆盖，而该值随
                # 进程切换变化：内核自身任务（如 fs_init）首次 poll 时真实
                # pid=0，之后被再次 poll 时正赶上用户进程在跑，就被改成 2，
                # 于是 kernel 分组消失、树上多出一个错误归属。
                # 内核协程（space=kernel 且首次 pid=0）的 0 是真实值，必须锁死。
                # [ardb-pid-by-task] pid 按 TaskInner 判定，而不是按当前上下文。
                # 实测：user_task_top 在完整流程里首次 poll 时 _ACTIVE_STATE_PID
                # 仍为 0（进程上下文还没建立），但它的 TaskInner 与后续
                # handle_syscall 等完全相同，属于同一个用户进程。
                # 做法：记住"每个 task_ptr 首次确定的 pid"，同一 task 的协程
                # 沿用同一 pid；task 不同（如 fs_init）则各自判定。
                _poll_sym_cur = poll_sym or ""
                # [ardb-pid-by-symbol] 归属判定不能只看 TaskInner：
                # 实测 fs_init 与 user_task_top 运行在同一个 TaskInner 上
                # （内核主 task），前者是内核初始化、后者是用户任务入口，
                # pid 语义完全不同，而 TaskInner.process_id 两者都是 0。
                # 因此对「已知属于用户侧的内核协程」按符号直接归属到当前用户进程。
                _pid_now = int(_ACTIVE_STATE_PID or 0)
                _USER_SIDE_PREFIXES = (
                    "trampoline::task_api::user_task_top",
                    "trampoline::trampoline",
                )
                if any(_poll_sym_cur.startswith(_p) for _p in _USER_SIDE_PREFIXES):
                    _up = _program_pid()
                    if _up:
                        _pid_now = int(_up)
                if cid not in _CO_PID:
                    _CO_PID[cid] = _pid_now
                # [ardb-task-ptr-fill] 记录该协程所属的 TaskInner 指针，
                # 作为方案 v2 §2.3 的 task 一等身份随快照下发。
                # [ardb-task-ptr-cache] 内核态能读到就更新缓存；
                # 用户态 gp 是用户值读不到，此时沿用本线程最近一次的缓存值。
                try:
                    _tp_now = _current_task_ptr()
                    _tid_now = _thread_id()
                    if _tp_now:
                        _TASK_PTR_BY_THREAD[_tid_now] = int(_tp_now)
                        _CO_TASK[cid] = int(_tp_now)
                    elif _TASK_PTR_BY_THREAD.get(_tid_now):
                        _CO_TASK[cid] = int(_TASK_PTR_BY_THREAD[_tid_now])
                except Exception:
                    pass
            except Exception:
                pass
            depth = _push_coro(cid)
            # gdb.FinishBreakpoint is broken on RISC-V (GDB 15): the C-level
            # bpfinishpy_pre_stop_hook may crash with an assertion failure even
            # when the Python constructor succeeds.  Skip entirely on riscv.
            try:
                _arch = gdb.selected_frame().architecture().name()
            except Exception:
                _arch = ""
            if "riscv" not in _arch:
                try:
                    _PopOnReturnBP(tid, cid)
                except Exception:
                    pass  # gdb.FinishBreakpoint may not work on all arch/optimizations

        indent = "  " * max(depth, 0)

        # poll sequence per coro instance
        seq = 0
        if cid:
            seq = _CO_POLL_SEQ.get(cid, 0) + 1
            _CO_POLL_SEQ[cid] = seq

        _profile_section("poll_entry", "coro_setup", t_s)
        t_s = _profile_now()

        _build_whitelist_addr_map_if_needed(caller_is_user_visible=(not self.internal))

        # new coro line
        if cid and is_new:
            _log_ard(f"[ARD]{indent} coro#{cid} new: {poll_sym} @ {this_ptr:#x}") # 使用默认的 False

        # poll line
        if (not self.internal) or PRINT_INTERNAL_POLL_HITS:
            _log_ard(f"[ARD]{indent} poll[coro#{cid} poll#{seq}] {fn}") # 使用默认的 False

        _profile_section("poll_entry", "log_poll", t_s)
        t_s = _profile_now()

        # awaitee line (no output dedup)
        if self.poll_sym:
            awa = _try_read_awaitee_from_current_poll(self.poll_sym)
            if awa is not None:
                awa_ty, _awa_val = awa
                _log_ard(f"[ARD]{indent} awa[coro#{cid} poll#{seq}] {fn} -> {awa_ty}") # 使用默认的 False

                # auto-trace child async fn/block by symbol (install once)
                child_poll = _child_poll_symbol_from_awaitee_type(awa_ty)
                if child_poll and (child_poll not in _ACTIVE_ROOTS):
                    # whitelist enabled => only install if allowed
                    if (not _whitelist_enabled()) or _whitelist_allows_by_name(child_poll):
                        _ACTIVE_ROOTS.add(child_poll)
                        PollEntryBP(child_poll, poll_sym=child_poll, internal=True, temporary=False, program=self.program)

        _profile_section("poll_entry", "awaitee", t_s)
        t_s = _profile_now()

        # Install call-site breakpoints once per function (per run)
        if fn not in _CALLSITE_INSTALLED_FOR_FN:
            try:
                call_sites = _collect_call_sites()
            except gdb.error as e:
                if (not self.internal) or PRINT_INTERNAL_POLL_HITS:
                    _log_ard(f"[ARD]{indent} call-site scan failed: {e}")
                _profile_section("poll_entry", "callsite_install", t_s)
                return False

            for a in call_sites:
                CallSiteBP(a, program=self.program)

            _CALLSITE_INSTALLED_FOR_FN.add(fn)
            _CALLSITE_ADDRS_BY_FN[fn] = list(call_sites)
            _DIAG_LOG(f"[DIAG] PollEntryBP.stop(): installed {len(call_sites)} CallSiteBPs for '{fn}'")
            if (not self.internal) or PRINT_INTERNAL_POLL_HITS:
                _log_ard(f"[ARD]{indent} call-sites: {len(call_sites)}")
        else:
            _DIAG_LOG(f"[DIAG] PollEntryBP.stop(): SKIPPED call-site scan for '{fn}' - already in _CALLSITE_INSTALLED_FOR_FN")

        _profile_section("poll_entry", "callsite_install", t_s)
        return False


class CallSiteBP(gdb.Breakpoint):
    def __init__(self, addr: int, program: str = ""):
        super().__init__(f"*{addr:#x}", type=gdb.BP_BREAKPOINT, internal=True)
        self.silent = True
        self.addr = addr
        self.program = program
        _CREATED_BPS.append(self)
        _RUN_SCOPED_BPS.append(self)

    @_profiled("call_site")
    def stop(self) -> bool:
        t_s = _profile_now()
        # 程序门控（与 PollEntryBP 同规则）
        try:
            _ensure_active_program()
        except Exception:
            pass
        if not _breakpoint_allowed(self.program):
            return False
        target = _resolve_call_target_from_asm(_current_asm())
        _profile_section("call_site", "asm+resolve", t_s)
        if not target:
            return False

        t_s = _profile_now()
        callee = _pick_interesting_callee(target)
        _profile_section("call_site", "callee_lookup", t_s)
        if not callee:
            return False

        caller = _current_function_name()
        cid, depth = _current_coro()
        indent = "  " * max(depth, 0)
        seq = _CO_POLL_SEQ.get(cid, 0) if cid else 0

        t_s = _profile_now()

        # call line (no output dedup)
        _log_ard(f"[ARD]{indent} call[coro#{cid} poll#{seq}] {caller} -> {callee}") # 使用默认的 False

        _profile_section("call_site", "log_call", t_s)

        if _is_pollish_name(callee) and callee not in _ACTIVE_ROOTS:
            _ACTIVE_ROOTS.add(callee)
            PollEntryBP(callee, poll_sym=callee, internal=True, temporary=False, program=self.program)

        return False
    
# -------------------------
# Commands
# -------------------------

class ARDTraceCommand(gdb.Command):
    def __init__(self):
        super().__init__("ardb-trace", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        sym = arg.strip()
        if not sym:
            gdb.write("Usage: ardb-trace <poll-symbol>\n")
            return

        gdb.execute("set pagination off", to_string=True)
        gdb.execute("set debuginfod enabled off", to_string=True)

        if sym in _ACTIVE_ROOTS:
            gdb.write(f"[ARD] root already traced: {sym}\n")
            return

        if _whitelist_enabled() and (not _whitelist_allows_by_name(sym)):
            gdb.write(f"[ARD] warning: root not in whitelist: {sym}\n")

        _ACTIVE_ROOTS.add(sym)
        PollEntryBP(sym, poll_sym=sym, internal=False, temporary=False)  # launch 模式：无程序归属，不门控
        gdb.write(f"[ARD] trace root: {sym}\n")


class ARDTraceUserCrateCommand(gdb.Command):
    """
    Trace all async symbols of a user crate. Called automatically after a
    breakpoint-group switch when the user-space ELF symbols are loaded, so
    user-space coroutines enter the shadow stack (the physical-stack tail in
    ardb-get-snapshot then appends the kernel frames for the full chain).
    Usage: ardb-trace-user-crate <crate_name>
    """
    def __init__(self):
        super().__init__("ardb-trace-user-crate", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        crate = arg.strip()
        if not crate:
            gdb.write("Usage: ardb-trace-user-crate <crate_name>\n")
            return

        temp_dir = os.environ.get("ASYNC_RUST_DEBUGGER_TEMP_DIR")
        if not temp_dir:
            gdb.write('[ARD] ASYNC_RUST_DEBUGGER_TEMP_DIR is not set.\n')
            return

        grouped_path = _grouped_json_path()
        if not os.path.exists(grouped_path):
            gdb.write('[ARD] grouped whitelist not found. Run ardb-gen-whitelist first.\n')
            return

        try:
            with open(grouped_path, "r", encoding="utf-8") as fp:
                grouped_data = json.load(fp)
        except Exception as e:
            gdb.write(f'[ARD] failed to read grouped whitelist: {e}\n')
            return

        crate_info = grouped_data.get("crates", {}).get(crate)
        if not crate_info:
            gdb.write(f'[ARD] crate not found in whitelist: {crate}\n')
            return

        syms = [s["name"] for s in crate_info.get("symbols", []) if s.get("kind") == "async"]

        # [ardb-trace-recheck] 判断“已追踪”不能只看 _ACTIVE_ROOTS：
        # 切组时 PollEntryBP 可能已被删掉，但符号名还留在 _ACTIVE_ROOTS 里，
        # 导致下次 trace 全部跳过（traced=0）。这里改为同时确认断点仍在。
        def _still_traced(sym: str) -> bool:
            # [ardb-still-traced-fix] 不能只看 bp.enabled：切组时 GDB 会把
            # location 禁用，而 Python 对象的 enabled 仍是 True，导致误判
            # "已追踪"而跳过重装。必须检查至少一个 location 真的 enabled。
            for bp in list(_CREATED_BPS):
                try:
                    if getattr(bp, "poll_sym", None) != sym:
                        continue
                    if not bp.enabled:
                        continue
                    try:
                        locs = list(bp.locations)
                    except Exception:
                        locs = []
                    if not locs:
                        return True
                    for loc in locs:
                        try:
                            if loc.enabled:
                                return True
                        except Exception:
                            pass
                except Exception:
                    pass
            return False

        traced = 0
        skipped = 0
        for sym in syms:
            if sym in _ACTIVE_ROOTS and _still_traced(sym):
                skipped += 1
                continue
            _ACTIVE_ROOTS.add(sym)
            try:
                # [ardb-kernel-bp-no-program] 内核 crate 的断点不带程序归属：
                # 内核断点对所有进程都有效，_breakpoint_allowed 对空归属直接放行。
                bp = PollEntryBP(sym, poll_sym=sym, internal=False, temporary=False,
                                 program=crate)
                # [ardb-kernel-bp-by-location] 用断点自己的地址判断内核归属，
                # 比从符号名解析地址可靠（info address 不支持带 # 的 Rust 符号）。
                # 内核断点清空 program：内核函数对所有进程有效，
                # 否则会被 _breakpoint_allowed 的程序门控静默丢弃。
                owned = False
                try:
                    _locs = list(bp.locations)
                    for _loc in _locs:
                        try:
                            if int(_loc.address) >= 0xffffffc000000000:
                                owned = True
                                break
                        except Exception:
                            pass
                    if owned:
                        bp.program = ""
                        # 内核符号多实例化，只留第一个（syscall 实测 3840 -> 80）
                        for _extra in _locs[1:]:
                            try:
                                _extra.enabled = False
                            except Exception:
                                pass
                except Exception:
                    pass
                traced += 1
            except Exception as e:
                _DIAG_LOG(f'[DIAG] trace-user-crate {crate}: PollEntryBP({sym}) failed: {e}')

        gdb.write(
            f'[ARD] trace-user-crate {crate}: {traced} async symbols traced '
            f'({skipped} already active, total {len(syms)} async, '
            f'{len(crate_info.get("symbols", []))} symbols)\n'
        )
        # [ardb-bp-verify] 立刻查 GDB 里是否真有这些断点
        try:
            _info = gdb.execute("info breakpoints", to_string=True)
            _DIAG_LOG(f'[DIAG] === info breakpoints after trace-user-crate ===')
            for _ln in _info.splitlines()[:60]:
                _DIAG_LOG(f'[DIAG] {_ln}')
        except Exception as _e:
            _DIAG_LOG(f'[DIAG] info breakpoints failed: {_e}')

        # [ardb-pollbp-dump] 把实际装上的 poll 断点地址写进诊断日志，
        # 便于和 nm 里的真实 poll 入口比对。
        try:
            lines = []
            for bp in _CREATED_BPS:
                try:
                    lines.append(
                        f'[DIAG]   PollEntryBP loc="{bp.location}" '
                        f'sym="{getattr(bp, "poll_sym", "")}" '
                        f'enabled={bp.enabled} hit={bp.hit_count}'
                    )
                except Exception:
                    pass
            _DIAG_LOG(
                f'[DIAG] trace-user-crate {crate}: {traced} BPs installed'
            )
            for ln in lines:
                _DIAG_LOG(ln)
        except Exception:
            pass


# [ardb-ai-export] 把扁平 path[] 按 cid 聚合成 tasks[]（选项 A：无 cid 节点
# 挂到前面最近的协程上）。
def _path_to_tasks(path: list) -> list:
    tasks: list = []
    cur = None
    for node in path:
        cid = node.get("cid")
        if cid is not None:
            # [ardb-export-task-contract] 方案 §7.3 要求每个 task 带
            # task_ptr 与 name：task_ptr 是 task 的一等身份，cid 退为辅助。
            _t_name = _pid_name(node.get("pid", 0)) or ""
            cur = {
                "task_ptr": node.get("task_ptr", ""),
                "cid": cid,
                "name": _t_name,
                "func": node.get("func", ""),
                "poll": node.get("poll", 0),
                "state": node.get("state", 0),
                "space": node.get("space", "unknown"),
                "pid": node.get("pid", 0),
                "path": [],
            }
            tasks.append(cur)
            cur["path"].append({
                "type": node.get("type", "async"),
                "func": node.get("func", ""),
                "cid": cid,
                "task_ptr": node.get("task_ptr", ""),
                "poll": node.get("poll", 0),
            })
        else:
            entry = {
                "type": node.get("type", "sync"),
                "func": node.get("func", ""),
                "addr": node.get("addr", ""),
            }
            if cur is not None:
                cur["path"].append(entry)
            else:
                # 前面还没有协程：建一个占位 task，保留信息不丢
                tasks.append({
                    "task_ptr": node.get("task_ptr", ""),
                    "cid": None,
                    "name": _pid_name(node.get("pid", 0)) or "",
                    "func": entry["func"],
                    "poll": 0,
                    "state": 0,
                    "space": node.get("space", "unknown"),
                    "pid": node.get("pid", 0),
                    "path": [entry],
                })
    return tasks


# [ardb-kernel-hot-syscall] 内核侧热点 syscall 异步函数。
# 这些函数在用户程序运行期间被反复 poll，是内核态活跃协程的代表。
_HOT_SYSCALL_SYMS = [
    # [ardb-hot-once] handle_syscall 覆盖所有系统调用，是内核态活跃协程的
    # 代表性停靠点。配合 _HOT_LATCHED 只停第一次，之后静默继续，不阻断程序。
    "syscall::trap::handle_syscall::{async_fn#0}",
]

# [ardb-hot-once] 已经停过的热点符号（只停一次）
_HOT_LATCHED: set = set()

# [ardb-kernel-budget] 内核断点合计最多停几次。
# 内核 async 函数数量多（syscall crate 单个就有 80 个），逐符号停一次
# 也是 80 次中断，程序推进不到用户断点。用完预算后内核断点全部静默记录。
_KERNEL_STOP_BUDGET = 6
_KERNEL_STOPS_USED = [0]


class ARDTraceSyscallHotCommand(gdb.Command):
    """安装内核侧热点 syscall 异步函数的 poll 断点。

    这些断点不带程序归属（program=""），因为内核断点对所有进程有效，
    否则会被 _breakpoint_allowed 的程序门控拦下。

    Usage: ardb-trace-syscall-hot
    """

    def __init__(self):
        super().__init__("ardb-trace-syscall-hot", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        traced = 0
        for sym in _HOT_SYSCALL_SYMS:
            if sym in _ACTIVE_ROOTS:
                # 已有记录，但断点可能已随切组删除 —— 复用 trace-user-crate 的复查逻辑
                still = False
                for bp in list(_CREATED_BPS):
                    try:
                        if getattr(bp, "poll_sym", None) != sym or not bp.enabled:
                            continue
                        try:
                            locs = list(bp.locations)
                        except Exception:
                            locs = []
                        if not locs:
                            still = True
                            break
                        for loc in locs:
                            try:
                                if loc.enabled:
                                    still = True
                                    break
                            except Exception:
                                pass
                        if still:
                            break
                    except Exception:
                        pass
                if still:
                    continue
            _ACTIVE_ROOTS.add(sym)
            try:
                # [ardb-hot-syscall-slim2] 直接用符号名（PollEntryBP 会加引号），
                # 然后删掉多余 location —— 一个符号可能实例化到多处地址，
                # 全保留会在热路径上放大成几十个断点。
                bp = PollEntryBP(sym, poll_sym=sym, internal=False,
                                 temporary=False, program="")
                nloc = 0
                try:
                    locs = list(bp.locations)
                    nloc = len(locs)
                    for extra in locs[1:]:
                        try:
                            extra.enabled = False
                        except Exception:
                            pass
                except Exception:
                    pass
                traced += 1
                _DIAG_LOG(f'[DIAG] trace-syscall-hot: {sym} ({nloc} locations, kept 1)')
            except Exception as e:
                _DIAG_LOG(f'[DIAG] trace-syscall-hot: {sym} failed: {e}')
        _kbp = 0
        for _bp in _CREATED_BPS:
            try:
                for _loc in _bp.locations:
                    if int(_loc.address) >= 0xffffffc000000000:
                        _kbp += 1
                        break
            except Exception:
                pass
        gdb.write(f'[ARD] trace-syscall-hot: {traced} BPs installed '
                  f'(of {len(_HOT_SYSCALL_SYMS)}, total kernel BPs={_kbp})\n')


class ARDExportSessionCommand(gdb.Command):
    """导出当前会话的全部快照为 AI 可读的 JSON（方案 §7.3 契约）。

    Usage: ardb-export-session [输出路径]
    不给路径时打印到 stdout。
    """
    def __init__(self):
        super().__init__("ardb-export-session", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        # [ardb-export-fix3] gdb 不会剥离引号，这里手动去掉首尾的 " 或 '
        out_path = arg.strip().strip('"').strip("'")
        snapshots = []
        programs = []
        for snap in _SESSION_SNAPSHOTS:
            prog = snap.get("process_name") or ""
            if prog and prog not in programs and prog != "kernel":
                programs.append(prog)
            snapshots.append({
                "seq": snap.get("seq", 0),
                "thread_id": snap.get("thread_id", 0),
                "program": prog,
                "tasks": _path_to_tasks(snap.get("path", [])),
            })

        payload = {
            "schema_version": 1,
            "session": {
                "started_at": _SESSION_STARTED_AT or "",
                "programs": programs,
            },
            "snapshots": snapshots,
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)

        if out_path:
            try:
                with open(out_path, "w", encoding="utf-8") as f:
                    f.write(text)
                gdb.write(f"[ARD] session exported: {out_path} ({len(snapshots)} snapshots)\n")
            except Exception as e:
                gdb.write(f"[ARD] export failed: {e}\n")
        else:
            gdb.write(text + "\n")


class ARDResetCommand(gdb.Command):
    def __init__(self):
        super().__init__("ardb-reset", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        for bp in list(_CREATED_BPS):
            try:
                bp.delete()
            except Exception:
                pass
        _CREATED_BPS.clear()
        for bp in list(_RUN_SCOPED_BPS):
            try:
                bp.delete()
            except Exception:
                pass
        _RUN_SCOPED_BPS.clear()

        _CALLSITE_INSTALLED_FOR_FN.clear()
        _CALLSITE_ADDRS_BY_FN.clear()
        _ACTIVE_ROOTS.clear()
        _SAVED_STATES.clear()
        global _active_program
        _PROGRAM_STATES.clear()
        _active_program = None
        _PROC_STATES.clear()
        global _ACTIVE_STATE_PID
        _ACTIVE_STATE_PID = None

        _invalidate_whitelist_addrs()

        _TLS_STACK.clear()
        _CO_BY_KEY.clear()
        _CO_META.clear()
        _CO_POLL_SEQ.clear()
        # [ardb-reset-proc] 清掉进程归属相关状态，避免 Reset 后残留旧 pid/名字
        _CO_PID.clear()
        _CO_TASK.clear()
        _TASK_PID.clear()
        _TASK_PTR_BY_THREAD.clear()
        _PID_TO_NAME.clear()
        _NAME_TO_PID.clear()
        _ACTIVE_PID[0] = 0
        _ACTIVE_PID_BY_THREAD.clear()
        _PENDING_TASK_NAME[0] = ""
        _PID2PC_ADDR_CACHE.clear()
        # [ardb-ai-export]
        _SESSION_SNAPSHOTS.clear()
        _SESSION_SEQ[0] = 0
        global _SESSION_STARTED_AT
        _SESSION_STARTED_AT = ""
        global _CO_NEXT_ID
        _CO_NEXT_ID = 1

        # Clear log file if exists
        path = _default_log_path()
        if path and os.path.exists(path):
            try:
                with open(path, "w") as f:
                    pass
            except Exception:
                pass

        gdb.write("[ARD] reset done.\n")


class ARDProfileReportCommand(gdb.Command):
    """Print accumulated stop() timing statistics and reset them.
    Useful in OS mode where the inferior never exits.
    Usage: ardb-profile-report"""

    def __init__(self):
        super().__init__("ardb-profile-report", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        _profile_report()


class ARDLoadWhitelistCommand(gdb.Command):
    def __init__(self):
        super().__init__("ardb-load-whitelist", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        global _WHITELIST_EXACT, _WHITELIST_PREFIX, _WHITELIST_PATH
        path = arg.strip() or _default_whitelist_path()
        if not path:
            gdb.write("[ARD] whitelist path not provided and ASYNC_RUST_DEBUGGER_TEMP_DIR is not set.\n")
            return

        try:
            wl_exact, wl_prefix = _load_whitelist_file(path)
        except Exception as e:
            gdb.write(f"[ARD] failed to load whitelist: {e}\n")
            return

        _WHITELIST_EXACT = wl_exact
        _WHITELIST_PREFIX = wl_prefix
        _WHITELIST_PATH = path
        _invalidate_whitelist_addrs()

        gdb.write(f"[ARD] whitelist loaded: exact={len(wl_exact)} prefix={len(wl_prefix)} from {path}\n")


class ARDGenWhitelistCommand(gdb.Command):
    def __init__(self):
        super().__init__("ardb-gen-whitelist", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        try:
            from async_rust_debugger.static_analysis.gen_whitelist import gen_default_whitelist
        except Exception as e:
            gdb.write(f"[ARD] cannot import gen_whitelist: {e}\n")
            return
        try:
            _refresh_task_offsets()  # [ardb-dwarf-offsets-2] 符号变化后重新校正
            _refresh_executor_offsets()  # [ardb-dwarf-executor]
            gen_default_whitelist()
            # Populate the async symbol set from the newly generated grouped JSON
            _load_async_symbol_set_from_grouped()
        except Exception as e:
            gdb.write(f"[ARD] gen_default_whitelist failed: {e}\n")

class ARDGetSnapshotCommand(gdb.Command):
    """
    Get a mixed-mode snapshot of the current call stack, including 
    asynchronous coroutines and synchronous function calls.
    Usage: ardb-get-snapshot
    """
    def __init__(self):
        super().__init__("ardb-get-snapshot", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        tid = _thread_id()
        stack = _TLS_STACK.get(tid, [])
        
        # [ardb-proc-min] 顶层也带一份当前进程信息（可能为 0，表示停在核心里）
        _kernel_snapshot = False
        try:
            _pc_snapshot = _current_pc()
            _kernel_snapshot = _in_addr_ranges(_pc_snapshot, _KERNEL_RANGES)
            if _kernel_snapshot:
                _top_pid = _current_pid()
            else:
                _top_pid = _ACTIVE_PID_BY_THREAD.get(tid, 0) or _program_pid()
        except Exception:
            _top_pid = 0
        # [ardb-snapshot-pid-fallback] 兜底顺序：
        #   1. _CO_PID 里已有记录（poll 时刻捕获，最可靠）
        #   2. _ACTIVE_PID 缓存（内核态刷新过）
        #   3. 此刻尝试刷新
        if not _top_pid and not _kernel_snapshot:
            for _c in stack:
                _p = _CO_PID.get(_c, 0)
                if _p:
                    _top_pid = _p
                    break
        if not _top_pid and not _kernel_snapshot:
            _top_pid = _ACTIVE_PID_BY_THREAD.get(tid, 0)
        if not _top_pid and not _kernel_snapshot:
            try:
                _top_pid = _refresh_active_pid_in_kernel()
            except Exception:
                _top_pid = 0

        _activate_process(int(_top_pid or 0), _pid_name(int(_top_pid or 0)))
        stack = _TLS_STACK.get(tid, [])

        # [ardb-snapshot-name-fill] 名字兜底：
        # _PID_TO_NAME 里可能记在别的 pid 上（进程表里同名项），
        # 或还没读到；最后用调试器认为的当前程序名。
        _top_name = _pid_name(_top_pid)
        if (not _top_name or _top_name == "kernel") and _top_pid:
            for _p, _n in list(_PID_TO_NAME.items()):
                if _n and _p != 0:
                    _PID_TO_NAME.setdefault(_top_pid, _n)
                    break
            _top_name = _pid_name(_top_pid)
        if not _top_name or _top_name == "kernel":
            _cand = _active_program or _CURRENT_USER_PROGRAM
            if _cand and _cand not in ("kernel", "unknown", "user"):
                _top_name = _cand
                if _top_pid:
                    _PID_TO_NAME[_top_pid] = _cand

        snapshot = {
            "thread_id": tid,
            "pid": _top_pid,
            "process_name": _top_name,
            "path": []
        }
        
        # 1. Extract the shadow stack (traced coroutines and functions)
        top_async_func = ""
        for cid in stack:
            poll_sym, this_ptr = _CO_META.get(cid, ("<unknown>", 0))
            seq = _CO_POLL_SEQ.get(cid, 0)
            top_async_func = poll_sym

            node_type = "async" if _is_async_symbol(poll_sym) else "sync"

            state_val = _read_env_state(poll_sym, this_ptr)

            # Try to get source location for this async function
            async_file = ""
            async_fullname = ""
            async_line = 0
            try:
                info = gdb.execute(f"info line '{poll_sym}'", to_string=True)
                m = _re_info_line.match(info)
                if m:
                    async_line = int(m.group(1))
                    async_file = m.group(2)
                    # Try to resolve absolute path
                    async_fullname = os.path.abspath(async_file) if async_file else ""
            except Exception:
                pass

            _node_pid = _CO_PID.get(cid, 0)
            # [ardb-task-ptr-node] 方案 v2 §2.3：task 是协程的一等身份。
            # 协程表里存下 TASKINNER 指针，随节点下发，前端可据此以 task 为根。
            _node_task_ptr = _CO_TASK.get(cid, 0)
            snapshot["path"].append({
                "type": node_type,
                "cid": cid,
                "task_ptr": hex(_node_task_ptr) if _node_task_ptr else "",
                "func": poll_sym,
                "addr": hex(this_ptr),
                "poll": seq,
                "state": state_val,
                "file": async_file,
                "fullname": async_fullname,
                "line": async_line,
                # [ardb-proc-min] 进程归属，供前端按进程分组
                "pid": _node_pid,
                "process_name": _pid_name(_node_pid),
                # [ardb-node-thread] 该节点所在的核/线程号
                "thread_id": tid,
                # [ardb-space] 优先按符号归属判，读不出再用地址兜底
                "space": (
                    _space_of_symbol(poll_sym) if _space_of_symbol(poll_sym) != "unknown"
                    else _space_of(int(this_ptr) if this_ptr else 0)
                ),
            })
            
        # [ardb-seen-coros-2] 追加"已结束的内核协程"。
        # 内核异步函数生命周期极短，停住时早已退出影子栈；
        # 但用户勾选该 crate 就是为了追踪它，所以把曾命中的一并列出。
        try:
            _active_set = set(stack)
            for _cid, _rec in list(_SEEN_COROS.items()):
                if _cid in _active_set:
                    continue
                _sym, _ptr = _CO_META.get(_cid, ("<unknown>", 0))
                if not _sym or _sym == "<unknown>":
                    continue
                # 只追加内核符号（space=kernel），用户协程仍以活跃栈为准
                if _space_of_symbol(_sym) != "kernel":
                    continue
                _line, _file, _full = 0, "", ""
                try:
                    _info = gdb.execute("info line '%s'" % _sym, to_string=True)
                    _m = _re_info_line.match(_info)
                    if _m:
                        _line = int(_m.group(1))
                        _file = _m.group(2)
                        _full = os.path.abspath(_file) if _file else ""
                except Exception:
                    pass
                _np = int(_rec.get("pid", 0) or 0)
                # [ardb-ended-separate] 放到独立列表，不混进活跃路径，
                # 否则前端会把它渲染成深层嵌套的乱树。
                snapshot.setdefault("ended_coros", []).append({
                    "type": "async",
                    "cid": _cid,
                    "func": _sym,
                    "addr": hex(int(_ptr)),
                    "poll": int(_rec.get("poll", 0)),
                    "state": 0,
                    "file": _file,
                    "fullname": _full,
                    "line": _line,
                    "pid": _np,
                    "process_name": _pid_name(_np),
                    "thread_id": tid,
                    "space": "kernel",
                    "ended": True,
                })
        except Exception:
            pass

        # 2. Extract the physical stack tail (frames above the top traced function).
        #    When the shadow stack is EMPTY (e.g. stopped in sync code, or before
        #    the first poll of an async fn), fall back to the full physical stack
        #    so the tree still shows the complete call chain — top_async_func is
        #    "" in that case, so every frame is appended (async/sync classified).
        phys_tail = []
        shadow_cids = set(stack)  # CIDs already on the shadow stack
        try:
            saved_frame = gdb.selected_frame()
            frame = saved_frame
            frame_count = 0
            MAX_PHYS_FRAMES = 40
            while frame and frame_count < MAX_PHYS_FRAMES:
                frame_count += 1
                fname = frame.name()

                # Stop if we reach the entry of the top traced function
                # to avoid duplication with the shadow stack
                if fname == top_async_func:
                    break

                if fname:
                    frame_type = "async" if _is_async_symbol(fname) else "sync"

                    # Get source location from the frame
                    phys_file = ""
                    phys_fullname = ""
                    phys_line = 0
                    try:
                        sal = frame.find_sal()
                        if sal and sal.symtab:
                            phys_file = sal.symtab.filename or ""
                            phys_fullname = sal.symtab.fullname() if hasattr(sal.symtab, 'fullname') else phys_file
                            phys_line = sal.line or 0
                    except Exception:
                        pass

                    node_cid = None
                    node_poll = 0
                    node_state = "NON-ASYNC"
                    node_addr = hex(frame.pc())

                    if frame_type == "async":
                        # For async frames, try to read the env ptr from the
                        # frame's debug info (first argument / self).
                        node_state = "N/A"
                        this_ptr = 0
                        try:
                            frame.select()
                            block = frame.block()
                            for sym in block:
                                if sym.is_argument:
                                    val = frame.read_var(sym)
                                    # The first arg is typically Pin<&mut Self>.
                                    # Pin { __pointer: &mut T } — we need the
                                    # raw pointer inside.  Try to drill through
                                    # Pin and reference layers.
                                    this_ptr = _extract_raw_ptr(val)
                                    break
                        except Exception:
                            pass
                        # Fallback: read the frame's OWN saved argument register
                        # (restored via CFA). Do NOT use the global $a0 — it
                        # belongs to the innermost frame and is meaningless for
                        # intermediate async frames on the physical stack.
                        if not this_ptr:
                            try:
                                frame.select()
                                reg_val = frame.read_register(_arg_reg())
                                if reg_val is not None:
                                    this_ptr = _extract_raw_ptr(reg_val)
                            except Exception:
                                pass
                        # Last resort: global arg register (only meaningful when
                        # this frame IS the innermost one, e.g. stopped at the
                        # poll entry itself).
                        if not this_ptr:
                            try:
                                this_ptr = _reg_u64(_arg_reg())
                            except Exception:
                                pass

                        # Defer CID assignment: store this_ptr temporarily;
                        # CIDs will be assigned in outermost-first order (after
                        # reversing phys_tail) so that CID numbers increase
                        # with nesting depth, matching the logical call order.
                        if this_ptr:
                            # [ardb-proc-min-phys] 物理栈帧也带 pid。
                            # 这里的 pid 只能在快照时刻取（gp 此刻指向当前任务）；
                            # 若为 0 表示正停在内核上下文里，交给前端归到 kernel。
                            try:
                                _phys_pid = _current_pid()
                            except Exception:
                                _phys_pid = 0
                            phys_tail.append({
                                "type": frame_type,
                                "cid": None,
                                "task_ptr": "",
                                "func": fname,
                                "addr": node_addr,
                                "poll": 0,
                                "state": node_state,
                                "file": phys_file,
                                "fullname": phys_fullname,
                                "line": phys_line,
                                "pid": _phys_pid,
                                "process_name": _pid_name(_phys_pid),
                                "thread_id": _thread_id(),
                                # [ardb-space] 按符号归属判，兜底用地址
                                "space": (
                                    _space_of_symbol(fname) if _space_of_symbol(fname) != "unknown"
                                    else _space_of(int(node_addr, 16) if isinstance(node_addr, str) else 0)
                                ),
                                "_this_ptr": this_ptr,
                                "_fname": fname,
                            })
                            frame = frame.older()
                            continue

                    # [ardb-proc-min-phys] 有 cid 时以 poll 时刻的记录为准
                    _phys_pid2 = 0
                    if node_cid:
                        _phys_pid2 = _CO_PID.get(node_cid, 0)
                    if not _phys_pid2:
                        try:
                            _phys_pid2 = _current_pid()
                        except Exception:
                            _phys_pid2 = 0
                    phys_tail.append({
                        "type": frame_type,
                        "cid": node_cid,
                        # [ardb-task-ptr-phys] 物理栈帧同样带 task 身份
                        "task_ptr": (hex(_CO_TASK.get(node_cid, 0))
                                     if _CO_TASK.get(node_cid) else ""),
                        "func": fname,
                        "addr": node_addr,
                        "poll": node_poll,
                        "state": node_state,
                        "file": phys_file,
                        "fullname": phys_fullname,
                        "line": phys_line,
                        "pid": _phys_pid2,
                        "process_name": _pid_name(_phys_pid2),
                        "thread_id": _thread_id(),
                        # [ardb-space] 按符号归属判，兜底用地址
                        "space": (
                            _space_of_symbol(fname) if _space_of_symbol(fname) != "unknown"
                            else _space_of(int(node_addr, 16) if isinstance(node_addr, str) else 0)
                        ),
                    })
                frame = frame.older()

            # Restore the originally selected frame
            try:
                saved_frame.select()
            except Exception:
                pass
        except Exception:
            pass

        # Assign CIDs to deferred async frames in outermost-first order
        # (reversed phys_tail), so CID numbers increase monotonically with
        # call depth.  Without this deferred pass, the innermost-first
        # walk would assign smaller CIDs to deeper frames, reversing the
        # natural nesting order.
        for item in reversed(phys_tail):
            if item.get("_this_ptr"):
                this_ptr = item.pop("_this_ptr")
                fname = item.pop("_fname")
                try:
                    cid_phys, is_new = _get_or_make_coro_id(fname, this_ptr)
                    if is_new:
                        nearby = _find_nearby_coro(fname, this_ptr)
                        if nearby is not None and nearby != cid_phys:
                            # [ardb-cid-nearby-migrate] 容差命中了已有协程：
                            # 原实现直接丢弃刚分配的 cid（只清 _CO_BY_KEY /
                            # _CO_META / _CO_POLL_SEQ），导致三件事同时坏掉：
                            #   1. _CO_NEXT_ID 已自增，编号被浪费 → cid 跳号
                            #   2. 旧 cid 缺 process_id / task_ptr / poll 计数
                            #   3. 快照节点带着一个查不到的 cid
                            # 改为：把刚分配的登记全量迁移到旧 cid 上，
                            # 并回退 _CO_NEXT_ID（若它就是最后一个）。
                            global _CO_NEXT_ID
                            _key_new = (fname, int(this_ptr))
                            _CO_BY_KEY.pop(_key_new, None)
                            _CO_META.pop(cid_phys, None)
                            _CO_POLL_SEQ.pop(cid_phys, None)
                            # 迁移本轮新学到的元数据（旧 cid 若已有则以旧值为准）
                            try:
                                _task_v = _CO_TASK.pop(cid_phys, 0)
                                if _task_v and not _CO_TASK.get(nearby):
                                    _CO_TASK[nearby] = _task_v
                            except Exception:
                                pass
                            try:
                                _pid_v = _CO_PID.pop(cid_phys, 0)
                                if _pid_v and not _CO_PID.get(nearby):
                                    _CO_PID[nearby] = _pid_v
                            except Exception:
                                pass
                            # 回收编号：只有当被丢弃的正是最后分配的那个才回退
                            if cid_phys == _CO_NEXT_ID - 1:
                                _CO_NEXT_ID -= 1
                                if _ACTIVE_STATE_PID in _PROC_STATES:
                                    _PROC_STATES[_ACTIVE_STATE_PID]["next_cid"] = _CO_NEXT_ID
                            cid_phys = nearby
                    if cid_phys not in shadow_cids:
                        item["cid"] = cid_phys
                        item["poll"] = _CO_POLL_SEQ.get(cid_phys, 0)
                        item["addr"] = hex(this_ptr)
                        item["state"] = _read_env_state(fname, this_ptr)
                        # [ardb-task-ptr-phys] 延迟分配完 cid 后补 task 身份
                        _tp_v = _CO_TASK.get(cid_phys) or _TASK_PTR_BY_THREAD.get(_thread_id())
                        item["task_ptr"] = hex(_tp_v) if _tp_v else ""
                        # [ardb-pid-deferred] 延迟分配的协程同样要把 pid 登记进
                        # _CO_PID，否则它只能靠快照顶层的 pid 兜底，协程表本身
                        # 缺这一条，后续按 cid 反查进程时查不到。
                        try:
                            if cid_phys not in _CO_PID:
                                _pid_v2 = item.get("pid") or _ACTIVE_STATE_PID or 0
                                if _pid_v2:
                                    _CO_PID[cid_phys] = int(_pid_v2)
                        except Exception:
                            pass
                        # [ardb-proc-min] 以 poll 时刻记录的 pid 为准
                        _rp = _CO_PID.get(cid_phys, 0)
                        if _rp:
                            item["pid"] = _rp
                            item["process_name"] = _pid_name(_rp)
                except Exception:
                    pass

        # Physical frames are captured in reverse order (deepest first),
        # so we reverse them before appending to the path.
        snapshot["path"].extend(reversed(phys_tail))
            
        # [ardb-pid-inherit] 同一快照内的节点应属于同一进程。
        # 物理栈节点没走过 poll 断点，pid 可能是 0，用顶层 pid 补上。
        # [ardb-pid-inherit-fix] 只给「没有 cid 的物理栈帧」补顶层 pid。
        # 有 cid 的协程节点自带的 pid 是 poll 时刻读到的真实值，
        # 例如内核自身的 fs_init 就是 pid=0；无条件补 p_id 会把它并进
        # 用户进程组，导致 kernel 分组消失。
        if _top_pid:
            for _node in snapshot.get("path", []):
                if _node.get("cid") is not None:
                    continue
                if not _node.get("pid"):
                    _node["pid"] = _top_pid
                    if not _node.get("process_name"):
                        _node["process_name"] = _top_name

        # [ardb-ai-export] 记录到会话序列（导出命令用）
        try:
            global _SESSION_STARTED_AT
            if not _SESSION_STARTED_AT:
                import time as _t
                _SESSION_STARTED_AT = _t.strftime("%Y-%m-%dT%H:%M:%S")
            _SESSION_SEQ[0] += 1
            snapshot["seq"] = _SESSION_SEQ[0]
            _SESSION_SNAPSHOTS.append(snapshot)
        except Exception:
            pass

        # Output pure JSON for the Debug Adapter
        json_output = json.dumps(snapshot) + "\n"
        gdb.write(json_output)
        
        # Also write to file if ASYNC_RUST_DEBUGGER_TEMP_DIR is set (for DA integration)
        temp_dir = os.environ.get("ASYNC_RUST_DEBUGGER_TEMP_DIR")
        if temp_dir:
            snapshot_path = os.path.join(os.getcwd(), temp_dir, "ardb_snapshot.json")
            try:
                with open(snapshot_path, "w", encoding="utf-8") as f:
                    f.write(json_output)
            except Exception:
                pass  # Best-effort file write, don't fail if it doesn't work

class ARDGetGroupedWhitelistCommand(gdb.Command):
    """
    Return the grouped whitelist JSON (crate-level grouping with user-crate detection).
    Reads poll_functions_grouped.json from the temp directory.
    Usage: ardb-get-whitelist-grouped
    """
    def __init__(self):
        super().__init__("ardb-get-whitelist-grouped", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        temp_dir = os.environ.get("ASYNC_RUST_DEBUGGER_TEMP_DIR")
        if not temp_dir:
            gdb.write('[ARD] ASYNC_RUST_DEBUGGER_TEMP_DIR is not set.\n')
            return

        grouped_path = os.path.join(os.getcwd(), temp_dir, "poll_functions_grouped.json")
        if not os.path.exists(grouped_path):
            gdb.write('[ARD] grouped whitelist not found. Run ardb-gen-whitelist first.\n')
            return

        try:
            with open(grouped_path, "r", encoding="utf-8") as fp:
                content = fp.read()
            # Ensure async symbol set is populated when grouped whitelist is read
            if _ASYNC_SYMBOL_SET is None:
                _load_async_symbol_set_from_grouped()
            gdb.write(content + "\n")
        except Exception as e:
            gdb.write(f'[ARD] failed to read grouped whitelist: {e}\n')


class ARDUpdateWhitelistCommand(gdb.Command):
    """
    Update the runtime whitelist based on enabled crates.
    Reads the grouped JSON, filters to enabled crates, writes flat poll_functions.txt,
    and reloads the whitelist.
    Usage: ardb-update-whitelist {"enabled_crates": ["my_app", "my_lib"]}
    """
    def __init__(self):
        super().__init__("ardb-update-whitelist", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        global _WHITELIST_EXACT, _WHITELIST_PREFIX, _WHITELIST_PATH

        temp_dir = os.environ.get("ASYNC_RUST_DEBUGGER_TEMP_DIR")
        if not temp_dir:
            gdb.write('[ARD] ASYNC_RUST_DEBUGGER_TEMP_DIR is not set.\n')
            return

        cwd = os.getcwd()
        grouped_path = _grouped_json_path()
        flat_path = os.path.join(cwd, temp_dir, "poll_functions.txt")

        if not os.path.exists(grouped_path):
            gdb.write('[ARD] grouped whitelist not found. Run ardb-gen-whitelist first.\n')
            return

        # Parse the enabled crates from the argument
        arg = arg.strip()
        if not arg:
            gdb.write('Usage: ardb-update-whitelist {"enabled_crates": ["crate1", ...]}\n')
            return

        # [ardb-apply-cardinality-py] 解析 function_symbols（用户逐个 Trace 的函数）
        _fn_syms = []
        try:
            _payload = json.loads(arg)
            _fn_syms = [str(s) for s in _payload.get("function_symbols", []) if s]
        except Exception:
            _fn_syms = []

        try:
            payload = json.loads(arg)
            enabled_crates = set(payload.get("enabled_crates", []))
        except Exception as e:
            gdb.write(f'[ARD] failed to parse argument: {e}\n')
            return

        # Read grouped JSON
        try:
            with open(grouped_path, "r", encoding="utf-8") as fp:
                grouped_data = json.load(fp)
        except Exception as e:
            gdb.write(f'[ARD] failed to read grouped whitelist: {e}\n')
            return

        # Write filtered flat whitelist
        idx = 0
        try:
            with open(flat_path, "w", encoding="utf-8") as fp:
                for crate_name, crate_info in grouped_data.get("crates", {}).items():
                    if crate_name not in enabled_crates:
                        continue
                    for sym_info in crate_info.get("symbols", []):
                        fp.write(f"{idx} {sym_info['name']}\n")
                        idx += 1
        except Exception as e:
            gdb.write(f'[ARD] failed to write filtered whitelist: {e}\n')
            return

        # Reload the whitelist
        try:
            wl_exact, wl_prefix = _load_whitelist_file(flat_path)
            _WHITELIST_EXACT = wl_exact
            _WHITELIST_PREFIX = wl_prefix
            _WHITELIST_PATH = flat_path
            _invalidate_whitelist_addrs()
        except Exception as e:
            gdb.write(f'[ARD] failed to reload whitelist: {e}\n')
            return

        # 白名单变了，已装的 callsite 断点全部过期：删除并清空集合，
        # 下次 poll 命中时按新白名单重扫重装（防重复插桩）。
        for bp in list(_CREATED_BPS):
            if isinstance(bp, CallSiteBP):
                try:
                    bp.delete()
                except Exception:
                    pass
                if bp in _CREATED_BPS:
                    _CREATED_BPS.remove(bp)
                if bp in _RUN_SCOPED_BPS:
                    _RUN_SCOPED_BPS.remove(bp)
        _CALLSITE_INSTALLED_FOR_FN.clear()
        _CALLSITE_ADDRS_BY_FN.clear()

        gdb.write(f'[ARD] whitelist updated: {len(enabled_crates)} crates enabled, {idx} symbols -> {flat_path}\n')


class ARDInferTraceRootCommand(gdb.Command):
    """
    Infer the trace root by walking the GDB stack from the current breakpoint position.
    Finds the outermost user-crate async function in the call stack.
    Usage: ardb-infer-trace-root
    """
    def __init__(self):
        super().__init__("ardb-infer-trace-root", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        from async_rust_debugger.static_analysis.gen_whitelist import (
            _extract_crate_name, KNOWN_FRAMEWORK_CRATES
        )

        all_async_frames = []
        outermost_user_async = None
        max_frames = 100

        try:
            frame = gdb.selected_frame()
            count = 0
            while frame and count < max_frames:
                fname = frame.name()
                if fname and ("{async_fn#" in fname or "{async_block#" in fname):
                    all_async_frames.append(fname)
                    # Check if this is a user-crate async function
                    crate_name = _extract_crate_name(fname)
                    if crate_name not in KNOWN_FRAMEWORK_CRATES:
                        outermost_user_async = fname  # keep overwriting → outermost wins
                frame = frame.older()
                count += 1
        except Exception:
            pass

        result = {
            "trace_root": outermost_user_async,
            "all_async_frames": all_async_frames,
        }

        gdb.write(json.dumps(result) + "\n")


class ARDSaveTraceStateCommand(gdb.Command):
    """Save current trace state so it can be restored after a group switch.
    Usage: ardb-save-trace-state <label>"""

    def __init__(self):
        super().__init__("ardb-save-trace-state", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        label = arg.strip()
        if not label:
            gdb.write("[ARD] Usage: ardb-save-trace-state <label>\n")
            return

        # 快照前先激活 label 桶：当前全局可能属于另一程序（例如内核断点刚命中过，
        # 门控已把全局切到 kernel 桶），直接序列化会把错程序的状态写进 label 槽。
        _activate_program(label)

        _DIAG_LOG(f"[DIAG] ardb-save-trace-state '{label}': BEGIN")
        _DIAG_LOG(f"[DIAG]   _CALLSITE_INSTALLED_FOR_FN = {sorted(_CALLSITE_INSTALLED_FOR_FN)}")
        _DIAG_LOG(f"[DIAG]   _ACTIVE_ROOTS = {sorted(_ACTIVE_ROOTS)}")
        _DIAG_LOG(f"[DIAG]   |_CREATED_BPS| = {len(_CREATED_BPS)}, PollEntryBP count = {sum(1 for bp in _CREATED_BPS if isinstance(bp, PollEntryBP))}, CallSiteBP count = {sum(1 for bp in _CREATED_BPS if isinstance(bp, CallSiteBP))}")

        # Snapshot PollEntryBP metadata before group switch deletes them.
        poll_entries: list[tuple[str, str, bool, str]] = []
        for bp in list(_CREATED_BPS):
            if isinstance(bp, PollEntryBP):
                poll_entries.append(
                    (str(bp.location), bp.poll_sym, bp.internal, getattr(bp, "program", ""))
                )

        _DIAG_LOG(f"[DIAG]   saving {len(poll_entries)} PollEntryBP entries")

        # Serialize coroutine tracking state so poll sequences, shadow stack,
        # and coro IDs survive new_objfile → _cleanup_run_scoped() across
        # breakpoint-group switches (kernel ↔ user).
        co_by_key_list = [
            [sym, int(ptr), int(cid)]
            for (sym, ptr), cid in _CO_BY_KEY.items()
        ]
        co_meta_dict = {
            str(cid): [sym, int(ptr)]
            for cid, (sym, ptr) in _CO_META.items()
        }
        co_poll_seq_dict = {
            str(cid): int(seq)
            for cid, seq in _CO_POLL_SEQ.items()
        }
        tls_stack_dict = {
            str(tid): [int(c) for c in stack]
            for tid, stack in _TLS_STACK.items()
        }

        state = {
            "active_roots": set(_ACTIVE_ROOTS),
            "callsite_installed": set(_CALLSITE_INSTALLED_FOR_FN),
            "callsite_addrs_by_fn": {
                fn: list(addrs) for fn, addrs in _CALLSITE_ADDRS_BY_FN.items()
            },
            "whitelist_exact": (
                set(_WHITELIST_EXACT) if _WHITELIST_EXACT is not None else None
            ),
            "whitelist_prefix": (
                list(_WHITELIST_PREFIX) if _WHITELIST_PREFIX is not None else None
            ),
            "whitelist_addr_map": dict(_WHITELIST_ADDR_MAP),
            "whitelist_addr_ready": _WHITELIST_ADDR_READY,
            "whitelist_objfile_names": sorted(_WHITELIST_ADDR_OBJFILES),
            "async_symbol_set": (
                set(_ASYNC_SYMBOL_SET) if _ASYNC_SYMBOL_SET is not None else None
            ),
            "poll_entries": poll_entries,
            # coroutine tracking (per-group)
            "co_by_key": co_by_key_list,
            "co_meta": co_meta_dict,
            "co_poll_seq": co_poll_seq_dict,
            "tls_stack": tls_stack_dict,
            "co_next_id": _CO_NEXT_ID,
            "active_pid": _ACTIVE_STATE_PID,
        }
        _SAVED_STATES[label] = state
        # 桶同步：当前全局状态即该程序的状态（引用交换，无序列化）
        global _active_program
        _PROGRAM_STATES[label] = _snapshot_bucket()
        _active_program = label
        _DIAG_LOG(f"[DIAG] ardb-save-trace-state '{label}': DONE. "
                  f"callsite_installed saved = {sorted(state['callsite_installed'])}")
        gdb.write(
            f"[ARD] saved trace state '{label}': "
            f"{len(poll_entries)} poll entries, "
            f"{len(_ACTIVE_ROOTS)} active roots, "
            f"{len(_CALLSITE_INSTALLED_FOR_FN)} scanned fns, "
            f"{len(co_by_key_list)} coros, "
            f"{_CO_NEXT_ID - 1} max cid\n"
        )


class ARDRestoreTraceStateCommand(gdb.Command):
    """Restore trace state previously saved by ardb-save-trace-state.
    Re-installs PollEntryBP instances under the current symbol table.
    Usage: ardb-restore-trace-state <label>"""

    def __init__(self):
        super().__init__("ardb-restore-trace-state", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        label = arg.strip()
        if not label:
            gdb.write("[ARD] Usage: ardb-restore-trace-state <label>\n")
            return

        _DIAG_LOG(f"[DIAG] ardb-restore-trace-state '{label}': BEGIN")
        state = _SAVED_STATES.pop(label, None)
        if state is None:
            _DIAG_LOG(f"[DIAG] ardb-restore-trace-state '{label}': NO SAVED STATE (pop returned None)")
            gdb.write(f"[ARD] no saved trace state for '{label}'\n")
            return

        saved_callsite = sorted(state.get("callsite_installed", set()))
        _DIAG_LOG(f"[DIAG]   state['callsite_installed'] = {saved_callsite}")
        _DIAG_LOG(f"[DIAG]   state['active_roots'] = {sorted(state.get('active_roots', set()))}")
        _DIAG_LOG(f"[DIAG]   state['poll_entries'] count = {len(state.get('poll_entries', []))}")
        _DIAG_LOG(f"[DIAG]   current _CALLSITE_INSTALLED_FOR_FN (before restore) = {sorted(_CALLSITE_INSTALLED_FOR_FN)}")

        # 1. Restore whitelist（地址表带锚点校验复用，见设计文档 §6.2）。
        global _WHITELIST_EXACT, _WHITELIST_PREFIX, _WHITELIST_ADDR_MAP
        global _WHITELIST_ADDR_READY, _WHITELIST_ADDR_OBJFILES, _ASYNC_SYMBOL_SET
        _WHITELIST_EXACT = state["whitelist_exact"]
        _WHITELIST_PREFIX = state["whitelist_prefix"]
        _ASYNC_SYMBOL_SET = state["async_symbol_set"]

        cached_map = state.get("whitelist_addr_map") or {}
        objfile_names = state.get("whitelist_objfile_names") or []
        reused = False
        reuse_delta = None
        if cached_map and len(objfile_names) == 1:
            # 单 objfile 才能安全地整体复用/平移；多 objfile 统一平移会改错另一侧地址
            delta = _resolve_anchor_delta(cached_map)
            if delta is not None:
                _WHITELIST_ADDR_MAP = _shift_addr_map(cached_map, delta)
                _WHITELIST_ADDR_OBJFILES = set(objfile_names)
                _WHITELIST_ADDR_READY = True
                reused = True
                reuse_delta = delta
        if not reused:
            _WHITELIST_ADDR_MAP = {}
            _WHITELIST_ADDR_OBJFILES = set()
            _WHITELIST_ADDR_READY = False
        _DIAG_LOG(f"[DIAG]   addr map reused={reused} "
                  f"(cached={len(cached_map)} entries, objfiles={len(objfile_names)})")

        # 2. Restore tracking bookkeeping.
        _ACTIVE_ROOTS.clear()
        _ACTIVE_ROOTS.update(state["active_roots"])
        _CALLSITE_INSTALLED_FOR_FN.clear()
        _CALLSITE_INSTALLED_FOR_FN.update(state["callsite_installed"])
        _DIAG_LOG(f"[DIAG]   _CALLSITE_INSTALLED_FOR_FN (after restore) = {sorted(_CALLSITE_INSTALLED_FOR_FN)}")

        # 3. Restore coroutine tracking state (must happen before PollEntryBP
        #    re-install so that _push_coro / _CO_POLL_SEQ lookup sees the
        #    saved CID namespace and poll sequences).
        _activate_process(int(state.get("active_pid") or _ACTIVE_STATE_PID or 0))
        global _CO_NEXT_ID
        _CO_BY_KEY.clear()
        for sym, ptr, cid in state.get("co_by_key", []):
            _CO_BY_KEY[(sym, int(ptr))] = int(cid)

        _CO_META.clear()
        for cid_str, pair in state.get("co_meta", {}).items():
            _CO_META[int(cid_str)] = (pair[0], int(pair[1]))

        _CO_POLL_SEQ.clear()
        for cid_str, seq in state.get("co_poll_seq", {}).items():
            _CO_POLL_SEQ[int(cid_str)] = int(seq)

        _TLS_STACK.clear()
        for tid_str, stack in state.get("tls_stack", {}).items():
            _TLS_STACK[int(tid_str)] = [int(c) for c in stack]

        _CO_NEXT_ID = max(_CO_NEXT_ID, int(state.get("co_next_id", 1)))
        if _ACTIVE_STATE_PID is not None:
            _PROC_STATES[_ACTIVE_STATE_PID].update(_snapshot_process_state())
            _PROC_STATES[_ACTIVE_STATE_PID]["next_cid"] = _CO_NEXT_ID

        # 4. Delete existing breakpoints before re-installing to avoid
        #    exponential duplication across repeated kernel↔user group switches.
        for bp in list(_CREATED_BPS):
            try:
                bp.delete()
            except Exception:
                pass
        _CREATED_BPS.clear()
        for bp in list(_RUN_SCOPED_BPS):
            try:
                bp.delete()
            except Exception:
                pass
        _RUN_SCOPED_BPS.clear()
        # Also clean up any orphan PollEntryBP instances that survived the
        # delete above.  This can happen on RISC-V (GDB 15) when a symbol
        # file was removed before the BP's delete() was called — GDB may
        # fail silently, leaving the BP behind.  Without this sweep, each
        # kernel↔user group switch accumulates one more orphan BP at the
        # same location.
        for bp in list(gdb.breakpoints()):
            if isinstance(bp, PollEntryBP):
                try:
                    bp.delete()
                except Exception:
                    pass

        # 5. Re-install PollEntryBP for every saved entry.
        restored = 0
        for entry in state["poll_entries"]:
            if len(entry) >= 4:
                location, poll_sym, internal, program = entry[0], entry[1], entry[2], entry[3]
            else:
                location, poll_sym, internal = entry
                program = ""
            try:
                PollEntryBP(
                    location,
                    poll_sym=poll_sym,
                    internal=internal,
                    temporary=False,
                    program=program,
                )
                restored += 1
            except Exception as e:
                gdb.write(
                    f"[ARD] restore: failed to re-install PollEntryBP "
                    f"at '{location}': {e}\n"
                )

        # 5.5 Re-install CallSiteBP from saved addresses（仅 delta==0，地址仍有效）。
        #     否则清空集合，下次 poll 命中时按当前符号表重扫重装。
        if reuse_delta == 0:
            callsite_restored = 0
            for addrs in state.get("callsite_addrs_by_fn", {}).values():
                for a in addrs:
                    try:
                        CallSiteBP(int(a), program=label)
                        callsite_restored += 1
                    except Exception:
                        pass
            _DIAG_LOG(f"[DIAG]   callsites restored: {callsite_restored}")
        else:
            _CALLSITE_INSTALLED_FOR_FN.clear()
            _CALLSITE_ADDRS_BY_FN.clear()
            _DIAG_LOG("[DIAG]   callsites NOT restored (delta!=0/unresolved) -> rescan on next poll")

        # 桶同步：恢复后的全局状态存入该程序的桶（旧序列化格式由此迁移）
        global _active_program
        _PROGRAM_STATES[label] = _snapshot_bucket()
        _active_program = label

        coro_count = len(_CO_BY_KEY)
        gdb.write(
            f"[ARD] restored trace state '{label}': "
            f"{restored}/{len(state['poll_entries'])} poll entries, "
            f"{coro_count} coros\n"
        )


class ARDSetCurrentProgramCommand(gdb.Command):
    """Set the event-driven current user program name.
    Usage: ardb-set-current-program <name>"""
    def __init__(self):
        super().__init__("ardb-set-current-program", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        global _CURRENT_USER_PROGRAM
        name = arg.strip()
        if not name:
            gdb.write("[ARD] Usage: ardb-set-current-program <name>\n")
            return
        _CURRENT_USER_PROGRAM = _normalize_program_name(name)
        gdb.write(f"[ARD] current user program set: {_CURRENT_USER_PROGRAM}\n")


class ARDSetMemoryRangesCommand(gdb.Command):
    """Set kernel/user memory ranges for program classification.
    Usage: ardb-set-memory-ranges {"kernel": [[lo, hi], ...], "user": [[lo, hi], ...]}"""
    def __init__(self):
        super().__init__("ardb-set-memory-ranges", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        global _KERNEL_RANGES, _USER_RANGES
        try:
            payload = json.loads(arg)
            k = payload.get("kernel")
            u = payload.get("user")
            if k:
                _KERNEL_RANGES = [(int(lo, 0), int(hi, 0)) for lo, hi in k]
            if u:
                _USER_RANGES = [(int(lo, 0), int(hi, 0)) for lo, hi in u]
            gdb.write(f"[ARD] memory ranges set: kernel={_KERNEL_RANGES} user={_USER_RANGES}\n")
        except Exception as e:
            gdb.write(f"[ARD] failed to parse memory ranges: {e}\n")


class ARDGetVcpuProgramsCommand(gdb.Command):
    """扫描各 GDB 线程（vCPU）的当前程序，输出 {"1": "hello_world", "2": "kernel"}。
    Usage: ardb-get-vcpu-programs"""
    def __init__(self):
        super().__init__("ardb-get-vcpu-programs", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        result = {}
        prev = None
        try:
            inf = gdb.selected_inferior()
            prev = gdb.selected_thread()
            for t in inf.threads():
                try:
                    t.switch()
                    pc = _current_pc()
                    if _in_addr_ranges(pc, _KERNEL_RANGES):
                        result[str(t.num)] = "kernel"
                    else:
                        result[str(t.num)] = _normalize_program_name(_CURRENT_USER_PROGRAM)
                except Exception:
                    result[str(t.num)] = "unknown"
            if prev is not None:
                try:
                    prev.switch()
                except Exception:
                    pass
        except Exception as e:
            gdb.write(f"[ARD] failed to scan vCPUs: {e}\n")
        gdb.write(json.dumps(result) + "\n")


class ARDResetTraceStateCommand(gdb.Command):
    """Discard saved trace state for a label.
    Usage: ardb-reset-trace-state <label>"""

    def __init__(self):
        super().__init__("ardb-reset-trace-state", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        label = arg.strip()
        if not label:
            gdb.write("[ARD] Usage: ardb-reset-trace-state <label>\n")
            return
        if label in _SAVED_STATES:
            del _SAVED_STATES[label]
            gdb.write(f"[ARD] cleared saved trace state '{label}'\n")
        else:
            gdb.write(f"[ARD] no saved trace state for '{label}'\n")


class ARDDiagCommand(gdb.Command):
    """Dump diagnostic state for debugging save/restore flow.
    Usage: ardb-diag"""

    def __init__(self):
        super().__init__("ardb-diag", gdb.COMMAND_USER)

    def invoke(self, arg, from_tty):
        gdb.write("=== ARDB Diagnostic State ===\n")
        gdb.write(f"_ACTIVE_ROOTS ({len(_ACTIVE_ROOTS)}): {sorted(_ACTIVE_ROOTS)}\n")
        gdb.write(f"_CALLSITE_INSTALLED_FOR_FN ({len(_CALLSITE_INSTALLED_FOR_FN)}): {sorted(_CALLSITE_INSTALLED_FOR_FN)}\n")
        gdb.write(f"_CREATED_BPS: {len(_CREATED_BPS)} total\n")
        poll_count = sum(1 for bp in _CREATED_BPS if isinstance(bp, PollEntryBP))
        call_count = sum(1 for bp in _CREATED_BPS if isinstance(bp, CallSiteBP))
        gdb.write(f"  PollEntryBP: {poll_count}, CallSiteBP: {call_count}\n")
        gdb.write(f"_RUN_SCOPED_BPS: {len(_RUN_SCOPED_BPS)}\n")
        gdb.write(f"_SAVED_STATES labels: {list(_SAVED_STATES.keys())}\n")
        for lbl, st in _SAVED_STATES.items():
            gdb.write(f"  '{lbl}': active_roots={len(st.get('active_roots',set()))}, "
                      f"callsite_installed={len(st.get('callsite_installed',set()))}, "
                      f"poll_entries={len(st.get('poll_entries',[]))}\n")
        gdb.write(f"_CO_BY_KEY: {len(_CO_BY_KEY)} entries, _CO_NEXT_ID={_CO_NEXT_ID}\n")
        gdb.write(f"_TLS_STACK: {dict((k,len(v)) for k,v in _TLS_STACK.items())}\n")
        gdb.write("=== End Diagnostic State ===\n")


# -------------------------
# Entry
# -------------------------

def install():
    global _EVENTS_INSTALLED

    gdb.execute("set pagination off", to_string=True)
    gdb.execute("set debuginfod enabled off", to_string=True)

    _refresh_task_offsets()  # [ardb-dwarf-offsets-2] 加载 ELF 后校正偏移
    ARDTraceCommand()
    ARDResetCommand()
    ARDProfileReportCommand()
    ARDLoadWhitelistCommand()
    ARDGenWhitelistCommand()
    ARDGetSnapshotCommand()
    ARDGetGroupedWhitelistCommand()
    ARDUpdateWhitelistCommand()
    ARDInferTraceRootCommand()
    ARDTraceUserCrateCommand()
    ARDSaveTraceStateCommand()
    ARDRestoreTraceStateCommand()
    ARDResetTraceStateCommand()
    ARDTraceSyscallHotCommand()  # [ardb-kernel-hot-syscall]
    # [ardb-ai-export-register]
    ARDExportSessionCommand()
    ARDSetCurrentProgramCommand()
    ARDSetMemoryRangesCommand()
    ARDGetVcpuProgramsCommand()
    ARDDiagCommand()

    if not _EVENTS_INSTALLED:
        try:
            gdb.events.exited.connect(_on_exited)
        except Exception:
            pass
        try:
            gdb.events.new_objfile.connect(_on_new_objfile)
        except Exception:
            pass
        _EVENTS_INSTALLED = True

    gdb.write("[ARD] installed. Commands: ardb-gen-whitelist, ardb-load-whitelist, ardb-trace, ardb-get-snapshot, ardb-reset, ardb-get-whitelist-grouped, ardb-update-whitelist, ardb-infer-trace-root, ardb-export-snapshot\n")