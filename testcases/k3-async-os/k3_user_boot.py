"""Measure K3 continue -> reader through ARD. Use only with matching user_boot images.

Run after npm run compile and manual boot. The K3 profile defers overdue
timer interrupts. The board stays halted on disconnect. Boot afresh per run.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path, help="async-os-original source directory")
    parser.add_argument("--port", type=int, default=3333)
    parser.add_argument("--khz", type=int, choices=(100, 1000), default=1000)
    parser.add_argument("--through-fault", action="store_true", help="also check kernel READ and StorePageFault")
    args = parser.parse_args()
    cwd = args.workspace.resolve()
    config = json.loads((HERE / "config/user_boot.json").read_text())
    config.update(cwd=str(cwd), target=f"localhost:{args.port}")
    config["executable"] = str(Path(config["executable"].replace("${workspaceFolder}", str(cwd))).resolve())
    config["autorun"] = [f"monitor adapter speed {args.khz}" if cmd.startswith("monitor adapter speed ")
                         else cmd for cmd in config["autorun"]]
    source = cwd / "user_apps/pipetest/src/implementation/async_await.rs"
    adapter = ROOT / "out/debugAdapterStandalone.js"
    for file in (source, adapter, Path(config["executable"])):
        if not file.is_file():
            raise FileNotFoundError(file)
    output = Path(tempfile.mkdtemp(prefix="ard-k3-"))
    print("ARD", output, flush=True)
    env = dict(os.environ, PYTHONPATH=str(ROOT), ARDB_TEMP_DIR=str(output) + "/",
               ARDB_PROFILE="1", ARDB_PROFILE_DETAIL="1")
    proc = subprocess.Popen(["node", adapter], cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    events = (output / "events").open("w", buffering=1)
    start = time.monotonic()
    seq = 0

    def wait(name):
        while True:
            header = proc.stdout.readline()
            if not header:
                raise EOFError("ARD exited")
            if not header.startswith(b"Content-Length:"):
                continue
            proc.stdout.readline()
            msg = json.loads(proc.stdout.read(int(header.split()[1])))
            msg["elapsed"] = round(time.monotonic() - start, 3)
            print(json.dumps(msg, ensure_ascii=False), file=events)
            if msg.get("success") is False or msg.get("event") == "terminated":
                raise RuntimeError(msg)
            if msg.get("event") == name or msg.get("command") == name:
                return msg

    def request(name, /, **params):
        nonlocal seq
        seq += 1
        data = json.dumps(dict(seq=seq, type="request", command=name, arguments=params)).encode()
        proc.stdin.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
        proc.stdin.flush()
        return wait(name)

    def cli(cmd):
        return request("ardb-execute-command", command=cmd)["body"]["result"]

    def advance():
        resume = request("continue", threadId=1)
        stop = wait("stopped")
        elapsed = stop["elapsed"] - resume["elapsed"]
        regs = cli("info reg pc priv sepc scause sie stval")
        snapshot = request("ardb-get-snapshot")["body"]["snapshot"]
        print(f"{elapsed:.3f} s", regs, snapshot, flush=True)
        return regs, snapshot

    request("initialize", adapterID="ardb", linesStartAt1=True, columnsStartAt1=True, pathFormat="path")
    wait("initialized")
    request("attach", **config)
    wait("initialized")
    try:
        request("setBreakpoints", source=dict(path=str(source), name=source.name), breakpoints=[dict(line=30)])
        request("configurationDone")
        cli("info break")
        request("ardb-gen-whitelist")
        request("ardb-update-whitelist", enabledCrates=["pipetest", "trampoline"])
        regs, snap = advance()
        path = snap["path"]
        if (snap.get("program") != "pipetest" or "reader::" not in regs or len(path) != 2
                or "pipe_test::" not in path[0]["func"] or "reader::" not in path[1]["func"]
                or path[0]["cid"] == path[1]["cid"] or any(node["poll"] != 1 for node in path)):
            raise RuntimeError("unexpected reader snapshot")
        if args.through_fault:
            cli("tbreak modules/trampoline/src/task_api.rs:84")
            if "user_task_top" not in advance()[0]:
                raise RuntimeError("missed kernel source breakpoint")
            cli("ardb-trace syscall::trap::handle_syscall::{async_fn#0}")
            cli("tbreak modules/syscall/src/syscall_fs/ctype/pipe.rs:144")
            regs, snap = advance()
            if (snap.get("program") != "kernel" or "pipe::" not in regs
                    or not any("handle_syscall" in n["func"] for n in snap["path"])):
                raise RuntimeError("unexpected kernel snapshot")
            cli("tbreak modules/trampoline/src/lib.rs:48")
            regs, snap = advance()
            if "drop_in_place" in regs:  # second location of the Rust line breakpoint
                regs, snap = advance()
            if "trampoline::trampoline" not in regs or int(cli("p/x $scause").split()[-1], 16) != 15:
                raise RuntimeError("expected StorePageFault")
    finally:
        # Remove internal Python probes as well as visible software breakpoints.
        cli("ardb-profile-report")
        cli("ardb-reset")
        cli("delete")
        cli("disconnect")
        request("disconnect")
        events.close()
        proc.stdin.close()
        proc.wait(timeout=10)


if __name__ == "__main__":
    main()
