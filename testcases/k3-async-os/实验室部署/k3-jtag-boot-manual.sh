#!/usr/bin/env bash
# 手动供电，按提示插拔电源和 J-Link。默认运行 async-os-original 的 user_boot。
# 换内核示例：K3_KERNEL_BIN=/path/to/coroutine_test.bin ./k3-jtag-boot-manual.sh
set -euo pipefail

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
export K3_MANUAL_POWER=1
export K3_FIRMWARE_DIR="${K3_FIRMWARE_DIR:-$here/firmware}"
export K3_OPENOCD_CFG_DIR="${K3_OPENOCD_CFG_DIR:-$here/openocd}"
export K3_DTB="${K3_DTB:-$K3_FIRMWARE_DIR/k3.dtb}"
export K3_KERNEL_BIN="${K3_KERNEL_BIN:-$HOME/data/async-os_images/k3/user_boot.bin}"
exec bash "$here/k3-jtag-boot.sh" "$@"
