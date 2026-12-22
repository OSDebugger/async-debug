#!/usr/bin/env bash
#
# k3-jtag-boot.sh — K3 引导脚本（从断电到内核启动，一站式）
#
# 用法: ./k3-jtag-boot.sh
# 前提: k3-power-relay.py 在后台运行（电源自动化）；否则需设置手动电源命令
#       默认在 U-Boot 就绪后插 J-Link。实验 C 用 K3_JLINK_PRECONNECTED=1 提前连接。
# 退出码: 0 = 引导完成，内核已启动；1 = 失败

set -euo pipefail

# ============================================================
# 配置项
# ============================================================

SERIAL_DEV="${K3_SERIAL_DEV:-/dev/ttyUSB0}"
SERIAL_BAUD="${K3_SERIAL_BAUD:-115200}"

# 电源控制（默认走 k3-power-relay TCP 桥接）
POWER_ON_CMD="${K3_POWER_ON_CMD:-echo '{\"key\":1,\"messageId\":\"k3-on-'\$(date +%s)'\",\"type\":\"event\"}' | nc -w 3 127.0.0.1 ${K3_CONTROL_PORT:-9090}}"
POWER_OFF_CMD="${K3_POWER_OFF_CMD:-echo '{\"key\":0,\"messageId\":\"k3-off-'\$(date +%s)'\",\"type\":\"event\"}' | nc -w 3 127.0.0.1 ${K3_CONTROL_PORT:-9090}}"

FASTBOOT="${K3_FASTBOOT:-fastboot}"
FIRMWARE_DIR="${K3_FIRMWARE_DIR:-/srv/k3-debug/firmware}"
FSBL_FILE="$FIRMWARE_DIR/FSBL.bin"
ITB_FILE="$FIRMWARE_DIR/k3-jtag-ram-opensbi-uboot.itb"

OPENOCD_BIN="${K3_OPENOCD_BIN:-openocd}"
OPENOCD_CFG_DIR="${K3_OPENOCD_CFG_DIR:-/srv/k3-debug/openocd}"
OPENOCD_IF_CFG="$OPENOCD_CFG_DIR/interface/jlink.cfg"
OPENOCD_TARGET_CFG="$OPENOCD_CFG_DIR/target/spacemit-k3.cfg"

# 内核镜像和设备树
KERNEL_BIN="${K3_KERNEL_BIN:-/home/iris/data/async-os_images/k3/coroutine_test.bin}"
DTB="${K3_DTB:-/home/iris/data/async-os_images/firmware/k3.dtb}"

USB_RECOVERY_CMD="${K3_USB_RECOVERY_CMD:-}"

MAX_RETRY="${K3_MAX_RETRY:-3}"
STEP_TIMEOUT="${K3_STEP_TIMEOUT:-30}"

LOG_DIR="${K3_LOG_DIR:-/tmp/k3-boot}"
SERIAL_LOG="$LOG_DIR/serial.log"
BOOT_LOG="$LOG_DIR/boot.log"

# ============================================================
# 内部变量
# ============================================================

SERIAL_CAT_PID=""
OPENOCD_PID=""
ATTEMPT=0

# ============================================================
# 工具函数
# ============================================================

log() {
    local msg="[$(date '+%H:%M:%S')] $*"
    echo "$msg" | tee -a "$BOOT_LOG"
}

die() {
    log "[FATAL] $*"
    cleanup
    exit 1
}

cleanup() {
    if [[ -n "$SERIAL_CAT_PID" ]] && kill -0 "$SERIAL_CAT_PID" 2>/dev/null; then
        kill "$SERIAL_CAT_PID" 2>/dev/null || true
        wait "$SERIAL_CAT_PID" 2>/dev/null || true
    fi
    stop_openocd
}

trap cleanup EXIT

# ============================================================
# 电源控制
# ============================================================

manual_confirm() {
    log ">>> $1，完成后按回车继续（Ctrl+C 退出） <<<"
    read -r || die "输入已关闭，取消引导"
}

power_off() {
    if [[ ${K3_MANUAL_POWER:-0} == 1 ]]; then
        manual_confirm "请拔掉 K3 电源和 J-Link USB 线，保留串口线和下载线"
        sleep 2
        return 0
    fi
    log "断电"
    eval "$POWER_OFF_CMD"
    sleep 2
}

power_on() {
    if [[ ${K3_MANUAL_POWER:-0} == 1 ]]; then
        if [[ ${K3_JLINK_PRECONNECTED:-0} == 1 ]]; then
            manual_confirm "保持 K3 断电，先接好 J-Link USB 线"
            manual_confirm "保持 J-Link 已连接，接通 K3 电源"
        else
            manual_confirm "请接通 K3 电源，暂时不要插 J-Link"
        fi
        return 0
    fi
    log "上电"
    eval "$POWER_ON_CMD"
}

# ============================================================
# 串口
# ============================================================

start_serial_monitor() {
    mkdir -p "$LOG_DIR"
    : > "$SERIAL_LOG"
    stty -F "$SERIAL_DEV" "$SERIAL_BAUD" raw -echo -echoe -echok -echoctl -echoke
    cat "$SERIAL_DEV" >> "$SERIAL_LOG" &
    SERIAL_CAT_PID=$!
    log "串口监控已启动: $SERIAL_DEV @ $SERIAL_BAUD (PID $SERIAL_CAT_PID)"
}

wait_serial_marker() {
    local marker="$1"
    local timeout="${2:-$STEP_TIMEOUT}"
    local elapsed=0
    log "等待串口标志: \"$marker\" (超时 ${timeout}s)"
    while (( elapsed < timeout )); do
        if grep -qF "$marker" "$SERIAL_LOG" 2>/dev/null; then
            log "串口标志命中: \"$marker\" (${elapsed}s)"
            return 0
        fi
        sleep 0.5
        elapsed=$(( elapsed + 1 ))
    done
    log "[TIMEOUT] 串口标志未出现: \"$marker\""
    return 1
}

reset_serial_log() {
    : > "$SERIAL_LOG"
}

# 往串口发 U-Boot 命令
send_uboot_cmd() {
    local cmd="$1"
    log "U-Boot 命令: $cmd"
    printf '%s\r\n' "$cmd" > "$SERIAL_DEV"
    sleep 1
}

# ============================================================
# fastboot
# ============================================================

wait_fastboot_device() {
    local timeout="${1:-$STEP_TIMEOUT}"
    local elapsed=0
    log "等待 fastboot 设备 (超时 ${timeout}s)"
    while (( elapsed < timeout )); do
        # K3 BootROM shows as "DFU download", not "fastboot" — check any device
        if "$FASTBOOT" devices 2>/dev/null | grep -q "."; then
            local dev
            dev=$("$FASTBOOT" devices 2>/dev/null | head -1)
            log "fastboot 设备就绪: $dev (${elapsed}s)"
            return 0
        fi
        sleep 0.5
        elapsed=$(( elapsed + 1 ))
    done
    log "[TIMEOUT] fastboot 设备未出现"
    return 1
}

wait_fastboot_gone() {
    local timeout="${1:-10}"
    local elapsed=0
    while (( elapsed < timeout )); do
        if ! "$FASTBOOT" devices 2>/dev/null | grep -q "."; then
            log "fastboot 设备已断开 (${elapsed}s)"
            return 0
        fi
        sleep 0.5
        elapsed=$(( elapsed + 1 ))
    done
    log "[WARN] fastboot 设备未在 ${timeout}s 内断开"
    return 1
}

wait_fastboot_device_spl() {
    local timeout="${1:-$STEP_TIMEOUT}"
    local elapsed=0
    log "等待 SPL/U-Boot fastboot 设备重新枚举 (超时 ${timeout}s)"
    while (( elapsed < timeout )); do
        if "$FASTBOOT" devices 2>/dev/null | grep -q "."; then
            local dev
            dev=$("$FASTBOOT" devices 2>/dev/null | head -1)
            log "SPL/U-Boot fastboot 设备就绪: $dev (${elapsed}s)"
            return 0
        fi
        sleep 0.5
        elapsed=$(( elapsed + 1 ))
    done
    log "[TIMEOUT] SPL/U-Boot fastboot 设备未出现"
    return 1
}

fb_cmd() {
    log "fastboot $*"
    if ! "$FASTBOOT" "$@" 2>&1 | tee -a "$BOOT_LOG"; then
        log "[ERROR] fastboot $* 失败"
        return 1
    fi
}

# fastboot 发送文件（自动等设备 → stage → continue）
fastboot_send() {
    local file="$1"
    local desc="$2"

    wait_fastboot_device "$STEP_TIMEOUT" || return 1
    log "发送 $desc: $file ($(du -h "$file" | cut -f1))"
    fb_cmd stage "$file" || return 1
    fb_cmd continue || return 1
}

# ============================================================
# OpenOCD
# ============================================================

stop_openocd() {
    if [[ -n "$OPENOCD_PID" ]] && kill -0 "$OPENOCD_PID" 2>/dev/null; then
        log "停止 OpenOCD (kill -9, PID $OPENOCD_PID)"
        kill -9 "$OPENOCD_PID" 2>/dev/null || true
        wait "$OPENOCD_PID" 2>/dev/null || true
        OPENOCD_PID=""
    fi
    pkill -9 -f "openocd.*spacemit-k3" 2>/dev/null || true
}

start_openocd() {
    stop_openocd
    # 每次启动（包括 halt 重试）先同步轮换日志，避免后台重定向与首次 grep 竞争。
    local current="$LOG_DIR/openocd.log" previous
    if [[ -s "$current" ]]; then
        previous=$(mktemp "$LOG_DIR/openocd.previous.XXXXXX") || return 1
        mv -- "$current" "$previous" || return 1
        log "上一轮 OpenOCD 日志: $previous"
    fi
    : > "$current" || return 1
    log "启动 OpenOCD"
    nohup "$OPENOCD_BIN" -f "$OPENOCD_IF_CFG" -f "$OPENOCD_TARGET_CFG" \
        -c "adapter speed 100" -c "set CLUSTERS {0}" -c "set CLUSTER0_COREIDS {0}" \
        >> "$current" 2>&1 &
    OPENOCD_PID=$!

    local timeout=15
    local elapsed=0
    while (( elapsed < timeout )); do
        if ! kill -0 "$OPENOCD_PID" 2>/dev/null; then
            log "[ERROR] OpenOCD 进程退出，日志:"
            tail -5 "$LOG_DIR/openocd.log" | tee -a "$BOOT_LOG"
            return 1
        fi
        if grep -qE "Examined RISC-V core|Found [0-9]+ triggers" "$current" &&
           grep -qF "Listening on port 3333 for gdb connections" "$current"; then
            log "OpenOCD 就绪 (PID $OPENOCD_PID): JTAG 扫描成功，GDB 端口已监听"
            return 0
        fi
        sleep 1
        elapsed=$(( elapsed + 1 ))
    done
    log "[ERROR] OpenOCD 启动超时"
    tail -10 "$LOG_DIR/openocd.log" | tee -a "$BOOT_LOG"
    stop_openocd
    return 1
}

# ============================================================
# 固件校验
# ============================================================

verify_firmware() {
    log "校验固件哈希"
    local fsbl_md5 itb_md5
    fsbl_md5=$(md5sum "$FSBL_FILE" | awk '{print $1}')
    itb_md5=$(md5sum "$ITB_FILE" | awk '{print $1}')
    if [[ "$fsbl_md5" != "60f212d0ed3cc73791a3c70e7b959baa" ]]; then
        die "FSBL.bin 哈希不匹配: $fsbl_md5"
    fi
    if [[ "$itb_md5" != "685d6f9f115c82844104d3d788d071e8" ]]; then
        die "ITB 哈希不匹配: $itb_md5"
    fi
    log "固件哈希校验通过"
}

# ============================================================
# halt CPU（容忍 J-Link 掉线）
# ============================================================

halt_cpu_robust() {
    local i out
    for i in 1 2 3 4 5; do
        out=$(printf 'halt\n' | timeout 3 nc localhost 4444 2>&1)
        if ! echo "$out" | grep -qi "error\|failed\|unavailable"; then
            log "CPU 已 halt（第 $i 次尝试）"
            return 0
        fi
        log "[WARN] halt 失败（第 $i 次），J-Link 可能掉线，重启 OpenOCD 刷新句柄"
        stop_openocd
        start_openocd || return 1
        sleep 1
    done
    log "[ERROR] 多次 halt 失败"
    return 1
}

# ============================================================
# 引导状态机
# ============================================================

boot_sequence() {
    log "========== 引导 (尝试 $ATTEMPT/$MAX_RETRY) =========="
    stop_openocd

    # 1. 断电 → 上电
    power_off
    reset_serial_log
    power_on

    # 2. BootROM fastboot
    wait_fastboot_device "$STEP_TIMEOUT" || return 1

    # 3. FSBL
    fb_cmd stage "$FSBL_FILE" || return 1
    fb_cmd continue || return 1

    # 4. SPL
    wait_serial_marker "U-Boot SPL 2022.10" "$STEP_TIMEOUT" || return 1
    wait_fastboot_gone 15
    wait_fastboot_device_spl "$STEP_TIMEOUT" || return 1

    # 5. ITB
    fb_cmd stage "$ITB_FILE" || return 1
    fb_cmd continue || return 1

    # 6. Full U-Boot
    wait_serial_marker "U-Boot 2022.10" "$STEP_TIMEOUT" || return 1
    wait_fastboot_gone 15
    wait_fastboot_device_spl "$STEP_TIMEOUT" || return 1

    # 7. U-Boot 命令行
    fb_cmd continue || return 1
    wait_serial_marker "=>" "$STEP_TIMEOUT" || return 1
    log "U-Boot 命令行就绪"

    # 无论何时接线，都等到 U-Boot 就绪后才开始扫描。
    if [[ ${K3_JLINK_PRECONNECTED:-0} == 1 ]]; then
        log "J-Link 预连接模式，跳过插线提示"
    else
        manual_confirm "现在请插入 J-Link 的 USB 线"
    fi

    # 9. 启动 OpenOCD
    start_openocd || return 1

    # 10. 加载内核
    log "加载内核: $KERNEL_BIN"
    send_uboot_cmd "fastboot -l 0x140000000 -s 0x02000000 usb 0"
    fastboot_send "$KERNEL_BIN" "kernel" || return 1

    # 11. 加载 DTB
    log "加载 DTB: $DTB"
    send_uboot_cmd "fastboot -l 0x138000000 -s 0x00800000 usb 0"
    fastboot_send "$DTB" "dtb" || return 1

    # 12. 启动内核
    log "启动内核 (booti)"
    send_uboot_cmd "booti 0x140000000 - 0x138000000"

    # 13. 立刻 halt CPU。booti 的电源浪涌常把 J-Link USB 打掉线，
    #     OpenOCD 旧句柄失效会导致 halt/读寄存器失败（GDB '0E'）。
    #     失败时重启 OpenOCD 刷新句柄再重试。
    halt_cpu_robust || return 1

    log "========== 引导完成，内核已启动（CPU 已停） =========="
    return 0
}

# ============================================================
# 主入口
# ============================================================

main() {
    mkdir -p "$LOG_DIR"
    : > "$BOOT_LOG"

    log "K3 一站式引导脚本启动"
    log "串口: $SERIAL_DEV | 内核: $KERNEL_BIN"

    # 前置检查
    command -v "$FASTBOOT" >/dev/null 2>&1 || die "fastboot 未找到: $FASTBOOT"
    for f in "$FSBL_FILE" "$ITB_FILE" "$KERNEL_BIN" "$DTB" "$OPENOCD_IF_CFG" "$OPENOCD_TARGET_CFG"; do
        [[ -f "$f" ]] || die "文件不存在: $f"
    done
    [[ -c "$SERIAL_DEV" ]] || die "串口设备不存在: $SERIAL_DEV"

    verify_firmware
    start_serial_monitor

    while (( ATTEMPT < MAX_RETRY )); do
        ATTEMPT=$(( ATTEMPT + 1 ))
        if boot_sequence; then
            echo "[READY] serial=$SERIAL_DEV gdb_port=3333 openocd_pid=$OPENOCD_PID"
            log "OpenOCD 日志: $LOG_DIR/openocd.log"
            log "引导日志: $BOOT_LOG"
            log ""
            log ">>> 请使用与 $KERNEL_BIN 对应的 ELF 连接 localhost:3333 <<<"
            if [[ -n "$SERIAL_CAT_PID" ]]; then
                kill "$SERIAL_CAT_PID" 2>/dev/null || true
                wait "$SERIAL_CAT_PID" 2>/dev/null || true
                SERIAL_CAT_PID=""
            fi
            trap - EXIT
            exit 0
        fi
        log "[RETRY] 第 $ATTEMPT 次引导失败"
        if (( ATTEMPT < MAX_RETRY )) && [[ ${K3_MANUAL_POWER:-0} != 1 ]]; then
            power_off
            sleep 3
        fi
    done

    die "引导失败，已重试 $MAX_RETRY 次。"
}

main "$@"