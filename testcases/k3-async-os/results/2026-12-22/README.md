# K3 单核跨特权级调试数据

使用 [user_boot 配置](../../config/user_boot.json)和独立 DAP 客户端。每轮重新进入内存中的内核，调试期间使用 J-Link 和 OpenOCD 0.12.0。调试端口为 3344，部署脚本默认 3333。目标源码为 async-os-original（HEAD 154eebc），镜像以下方摘要为准。

- [jtag.csv](jtag.csv) 是 OpenOCD 本地 Tcl 请求的 5 次耗时和中位数。每轮读回内容一致，单位为毫秒。
- [switches.csv](switches.csv) 从 DAP 事件中提取首次继续响应、程序识别、每次切组开始及首次断点停止。时间为客户端启动后的单调时钟秒数，减去本轮 continue 得到等待时间。切组开始不代表探针已全部装好。
- [stops.json](stops.json) 按暂停顺序列出寄存器和快照，去除本机绝对路径。后续暂停之间包含人工操作，不能相减来计算调试开销。部分早期运行只保留首个快照。
- R3 为初步打通时的对照，R4 为直接切组版本，R6 在 R4 基础上调回 100 kHz。R7 使用仓库中的 [DAP 脚本](../../k3_user_boot.py)以 1 MHz 运行至异常。R5 在第一轮系统调用遇到前一会话异常退出遗留的内部软件断点，未进入计时对比。重新运行前比对了镜像并恢复原指令。

## 镜像 SHA-256

```text
2d8dc429791d987ea0a84edb3362e9d950e1623a093259b14092864ef44a1cee  user_boot.bin
e30c2caf4d3cfa781eab0009559b6320739d3ace1ede243da3a50ce7e658c50e  user_boot.elf
41182d169b27475bfd062ef6d6e5bad8e16f3dab5ca84ddd6ae890fa554cbff8  hello_world
f37ee1e89b88e07cc8de1ece3a3f19466b12fa496b49764289c32990cb7af235  pipetest
```

## R7 退出检查

脚本返回 0。断开后回读 `resume-start` 为空，CPU 仍停在 `0xffffffc1400883e8`。以下各处均按物理地址读取 4 个字节并与 `user_boot.bin` 对照。

| 物理地址 | 真板 | 镜像 |
|---|---|---|
| 0x1400f0dde | 73100310 | 73100310 |
| 0x14006f1d8 | 03453507 | 03453507 |
| 0x14008e8c0 | 94619865 | 94619865 |
| 0x1400565ea | 13010181 | 13010181 |
| 0x1400883e8 | 1385860f | 1385860f |
| 0x14006f4ba | 63fac514 | 63fac514 |
| 0x1400a0ffc | 63f0ad02 | 63f0ad02 |
