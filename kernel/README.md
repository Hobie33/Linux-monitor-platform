# Linux 内核态监测与资源限流

## 课程设计对应关系

本扩展把 Linux 调度机制观察、字符设备和用户态验证连起来。内核模块注册调度事件回调，统计指定线程从唤醒到实际上 CPU 的延迟。字符设备向用户态导出只读快照。现有 FastAPI 服务把近时快照附到本机 CPU 告警。CPU 限流由 Linux cgroup v2 的 CPU 控制器执行。

| 环节 | 实现与验收 |
| --- | --- |
| 观察 Linux 调度 | 自编 C 模块在内核侧接收 `sched_wakeup` 和 `sched_switch`。同一线程的有效事件对增加样本数 |
| 字符设备 | `misc_register` 注册虚拟字符设备。用户态读取 `/dev/linux_monitor_sched`，模块通过 `seq_file` 返回累计统计，另以 `/dev/linux_monitor_sched_events` 返回逐次配对样本 |
| 告警 | 本机 CPU 上限触发时，读取近 5 秒有活动的内核快照，保存到 SQLite，并在证据对话框中展示 |
| 限流 | systemd 为实验进程建独立 cgroup，设置 CPU 配额。通过 `cpu.max`、实耗 CPU 时间和 `nr_throttled` 验证 |
| 调试与退出 | 核对目标内核、模块加载错误和设备输出。卸载时注销设备和回调，等待在途回调退出，再释放 PID 对象 |

## 编译并测试内核模块

在有实际运行内核的匹配头文件和模块构建目录的 Linux 虚拟机中运行。代码针对 Linux 6.6 调度 tracepoint 的回调签名。内核配置需支持模块及相关 tracepoint。使用 WSL 时检查微软内核版本和匹配构建目录，Ubuntu 的发行版版本不能代替 `uname -r`。也可用安装了对应头文件的标准 Linux 虚拟机。

```sh
uname -r
test -f "/lib/modules/$(uname -r)/build/Makefile"
make -C kernel
sudo sh kernel/verify_module.sh kernel/linux_monitor_sched.ko
```

如果构建树不在默认位置，可以传入 `make -C kernel KDIR=/path/to/matching/kernel/build`。测试脚本只追踪它启动的短时休眠任务，检查两路设备返回的 TID、非零样本、环覆盖和读取方漏读计数，结束时卸载该模块和回收任务。

本次实机运行的是 `6.6.87.2-microsoft-standard-WSL2`，开启了 `CONFIG_MODVERSIONS`，系统未提供默认的模块构建目录。验证时下载 [微软匹配的 WSL 内核源码](https://github.com/microsoft/WSL2-Linux-Kernel/releases/tag/linux-msft-wsl-6.6.87.2)，以 `/proc/config.gz` 为配置基础，在独立目录编译内核构建产物。用 `make vmlinux` 生成的 `vmlinux.symvers` 提供本模块所用内建符号的版本信息，将它作为该构建树里的 `Module.symvers`，再用 Kbuild 生成模块。只运行 `modules_prepare` 无法生成该符号表。运行中的 WSL 内核无需更换。

接入平台演示时，使一个受控线程定期睡眠并醒来，传入它的 TID 加载模块。将字符设备通过本地设备权限授予指定监控服务账号的只读访问，再以该账号设置 `MONITOR_KERNEL_EVIDENCE=1` 启动服务。触发一次本机 CPU 上限告警，检查事件历史里的进程证据。默认设备权限是 0440。采集设备缺失、访问受限或样本已过期时仍保存 CPU 告警。

模块只追踪一个线程，用持有引用的 PID 对象识别它。数字 TID 被重用时，记录不会接到新线程上。唤醒回调和调度回调使用同一个单调时钟；自旋锁下更新时间戳、累计统计和环内的一条记录，读设备时复制有界快照，释放锁后格式化。最大值和样本数从模块加载开始累计。当前指标覆盖唤醒到上 CPU，不包含线程被抢占后持续 runnable 的全部等待。

## 调度事件接口

`/dev/linux_monitor_sched_events` 首行为 `v1 <tid> <加载单调时间_ns> <已覆盖总数> <记录数>`，后续每行依次为 `<序号> <上CPU单调时间_ns> <唤醒等待_ns>`，按序号升序排列。固定环为 256 个 24 字节条目，内核探针中无动态分配，来不及读走的记录会在环回后被覆盖。读取时在同一把锁下复制最多 6 KiB，格式化在锁外进行。旧版统计设备保持原格式。

## CPU 配额对照实验

```sh
python3 kernel/quota_demo.py --quota 25 --seconds 3
# 有 systemd 系统管理器但无用户总线时，指定普通账号
sudo python3 kernel/quota_demo.py --system-user "$(id -un)" --quota 25 --seconds 3
```

脚本依次启动基线和限额任务。配额 25% 对应每 100 ms 最多消耗约 25 ms 的 CPU 时间，按单逻辑核容量计。任务有运行时限，结束后由 systemd 回收，脚本也会打印实际 `cpu.max`。平台不通过 HTTP 修改系统配额。调度延迟、CPU 用量和限流次数回答不同问题，需结合时间和目标任务解释。

在 WSL 2 的一次三秒实验中，单核 CPU 占用从 99.9% 变为 24.8%，限流次数由 0 变为 31。内核模块单独通过了加载、采样和卸载实验。一次约一秒的观测收集到 47 次唤醒到运行样本，最后一次延迟 10,102 ns，当次实验最大延迟 25,141 ns。卸载后模块与设备节点均已清理。这是加载与采集验收，延迟数字仅代表该次受控实验。

## CPU 诊断对照实验

用同一个周期任务跑三组，每组把目标线程绑定在同一个逻辑核。竞争组同时运行一个同核忙循环，配额组给目标任务所在临时 cgroup 配置 25% 单核配额。每组加载一次模块，输出线程级唤醒到运行统计和 cgroup 级 CPU 计数差值，然后卸载模块。

```sh
sudo python3 kernel/triage_demo.py kernel/linux_monitor_sched.ko --seconds 5
```

一次 WSL 2 实机运行记录如下。延迟单位是毫秒。占用用整个 cgroup 的 CPU 时间除以该组实际墙钟时间，竞争组包含忙循环的用量。

| 场景 | 采样窗口 | 唤醒样本数 | 最大唤醒到运行 | cgroup 单核占用 | 被限流周期 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 基线 | 5.001 s | 248 | 0.051 ms | 59.5% | 0 |
| 同核竞争 | 5.011 s | 158 | 6.175 ms | 100.0% | 0 |
| 25% 配额 | 5.008 s | 106 | 0.044 ms | 25.0% | 50 |

竞争组靠唤醒等待体现差异。配额组的忙循环可能在已经 runnable 时被限流，这段持续等待超出了当前模块的唤醒观测口径，因此要结合 `cpu.max` 和 `nr_throttled`。三组数值是一次受控实验的记录。竞争与限流可以同时出现，缺少观测时应保留不确定性。

对照结果由实验脚本打印。控制台已有的 CPU 告警仍按本机上限规则触发，并在启用内核证据时附上调度快照。

[Linux 调度事件追踪](https://docs.kernel.org/trace/events.html) · [cgroup v2 CPU 控制器](https://docs.kernel.org/admin-guide/cgroup-v2.html)
