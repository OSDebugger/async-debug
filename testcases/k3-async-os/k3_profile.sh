#!/usr/bin/env bash
# ============================================================================
# K3 ARDB 性能诊断一键脚本
#
# 前提: k3-jtag-boot.sh 已完成（内核已 boot 且 CPU halted, OpenOCD 在线）
#
# 用法:
#   终端 1: ./实验室部署/k3-jtag-boot.sh          # 一站式引导
#   终端 2: ./k3_profile.sh                       # 性能诊断（本脚本）
#
# 输出:
#   - 终端: 性能报告
#   - logs/k3_profile_YYYYMMDD_HHMMSS.log: 完整日志
# ============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
LOG_DIR="$SCRIPT_DIR/logs"
GDB_SCRIPT="$SCRIPT_DIR/k3_profile_auto.gdb"

ELF="${K3_PROFILE_ELF:-/home/iris/data/async-os-original-k3-baseline/artifacts/k3-host-dwarf/asyncos.elf}"
GDB="${K3_PROFILE_GDB:-gdb-multiarch}"

mkdir -p "$LOG_DIR"
TIMESTAMP="$(date +%Y%m%d_%H%M%S)"
LOG_FILE="$LOG_DIR/k3_profile_${TIMESTAMP}.log"

echo "=== K3 ARDB 性能诊断 ==="
echo ""

# 检查 OpenOCD
if ! nc -z localhost 3333 2>/dev/null; then
    echo "[错误] OpenOCD 未在 localhost:3333 监听"
    echo "       请先在另一个终端运行: ./实验室部署/k3-jtag-boot.sh"
    exit 1
fi
echo "[OK] OpenOCD 在线"

# 检查 ELF
if [[ ! -f "$ELF" ]]; then
    echo "[错误] ELF 不存在: $ELF"
    exit 1
fi
echo "[OK] ELF: $ELF"

# 检查 GDB
if ! command -v "$GDB" &>/dev/null; then
    echo "[错误] GDB 未找到: $GDB"
    exit 1
fi
echo "[OK] GDB: $($GDB --version | head -1)"

echo ""
echo "启动 GDB 性能诊断..."
echo "日志: $LOG_FILE"
echo ""

cd "$REPO_ROOT"
"$GDB" -x "$GDB_SCRIPT" 2>&1 | tee "$LOG_FILE"

echo ""
echo "=== 完成 ==="
echo "日志: $LOG_FILE"