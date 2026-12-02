#!/usr/bin/env bash
# k3-retry-until-uboot.sh — 反复尝试引导直到 Full U-Boot 出现
# 用法: ./k3-retry-until-uboot.sh [最大重试次数]
set -euo pipefail

MAX="${1:-10}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FIRMWARE_DIR="${SCRIPT_DIR}/firmware"

echo "=== 最多重试 ${MAX} 次，等待 Full U-Boot fastboot 出现 ==="

for ((i=1; i<=MAX; i++)); do
    echo ""
    echo "========== 第 ${i}/${MAX} 次 =========="

    # 确认设备在 — 如果不在，提示断电上电
    if ! lsusb -d 361c:1001 > /dev/null 2>&1; then
        echo ">>> K3 未检测到。请给 K3 完全断电，然后上电，按回车继续..."
        read
    fi

    # Step 1: FSBL
    echo "[${i}] 等待 BootROM..."
    for ((w=0; w<60; w++)); do
        if sudo fastboot devices 2>/dev/null | grep -q "."; then
            break
        fi
        sleep 0.5
    done

    sudo fastboot stage "${FIRMWARE_DIR}/FSBL.bin" 2>&1 || { echo "FSBL stage 失败"; continue; }
    sudo fastboot continue 2>&1

    # Step 2: 等 SPL
    echo "[${i}] 等待 SPL..."
    sleep 3
    SPL_SERIAL=""
    for ((w=0; w<30; w++)); do
        OUT=$(sudo fastboot devices 2>/dev/null)
        if echo "$OUT" | grep -q "." && ! echo "$OUT" | grep -q "DFU"; then
            SPL_SERIAL=$(echo "$OUT" | awk '{print $1}')
            break
        fi
        sleep 1
    done

    if [ -z "$SPL_SERIAL" ]; then
        echo "[${i}] SPL 未出现，重试"
        continue
    fi
    echo "[${i}] SPL: ${SPL_SERIAL}"

    # Step 3: Stage ITB
    sudo fastboot -s "${SPL_SERIAL}" stage "${FIRMWARE_DIR}/k3-jtag-ram-opensbi-uboot.itb" 2>&1
    sleep 2
    sudo fastboot -s "${SPL_SERIAL}" continue 2>&1

    # Step 4: 等 Full U-Boot
    echo "[${i}] 等待 Full U-Boot (最多 120s)..."
    for ((w=0; w<120; w++)); do
        OUT=$(sudo fastboot devices 2>/dev/null)
        if echo "$OUT" | grep -q "." && ! echo "$OUT" | grep -q "DFU"; then
            UB=$(echo "$OUT" | awk '{print $1}')
            VER=$(sudo fastboot -s "${UB}" getvar version 2>/dev/null || true)
            echo ""
            echo "========== 成功！第 ${i} 次引导到 Full U-Boot =========="
            echo "设备: ${UB}"
            echo "版本: ${VER}"
            echo "现在可以 telnet/picocom 连接串口，或者继续加载内核。"
            exit 0
        fi
        sleep 1
        if [ $((w % 10)) -eq 0 ]; then
            echo -n "."
        fi
    done

    echo ""
    echo "[${i}] Full U-Boot 未出现，断电重试..."
    echo ">>> 请给 K3 完全断电，按回车继续..."
    read
done

echo "重试 ${MAX} 次均失败。可能需要检查硬件或更换固件。"
exit 1