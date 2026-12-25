# 候鸟

**Linux CPU 调度诊断与告警平台**

候鸟从主机 CPU 告警出发，保留进程 CPU 用量与指定线程的调度等待证据，帮助排查 CPU 竞争和配额限流。FastAPI 与 psutil 提供本机指标，Categraf 心跳和夜莺 Callback 用于接入设备与外部告警。

内核模块通过字符设备导出调度统计。[CPU 对照实验](kernel/README.md#cpu-诊断对照实验)在同一个逻辑核上依次运行基线、竞争和限额组，记录调度等待与 cgroup 计数。

## 保留 CPU 告警前后的调度证据

后端启动时设置 `MONITOR_EVIDENCE_WINDOW=1`。模块在调度 tracepoint 中对指定线程的唤醒和首次上 CPU 配对，并在环形缓冲内保留最近 256 次匹配。后端约每 50 ms 读取 `/dev/linux_monitor_sched_events`，以模块加载代次和序号去重，并记录游标落后造成的漏读。旧版 `/dev/linux_monitor_sched` 保持最新值和累计统计接口，窗口也可使用旧模块采样。

本机 CPU 上限告警保留告警前 2 秒及后 2 秒证据，并按事件 ID 写入 SQLite。告警中心的「查看进程证据」展示分段峰值和采集质量，完整窗口通过 `GET /api/events/{event_id}/evidence-window` 查询。两段样本按上 CPU 的时刻归类。每个窗口最多 8192 条，最多 16 个并行待完成窗口。窗口完成代表收集按时间到期，数据质量需同时查看采样来源、缺测及容量字段。已有 SQLite 告警无需迁移。

`kernel_overwritten_total` 是当前模块代次内被内核环回收过的条目数，其中可能已被后端读取。`reader_missed_total` 是服务自启动以来根据序号确认漏读的累计条数。`unavailable_polls` 是读取环失败的累计次数。`capture_at_trigger` 和 `capture_at_close` 记录两时点的这些计数。配置读取权限时，同时为服务账号授予两个设备的只读访问。

### 与按线程过滤的 perf 同口径测试

先安装 `backend/requirements.txt` 并编译内核模块。实验目录需尚不存在，模块需事先卸载。用匹配 Linux 6.6 内核的测试机或虚拟机执行。

```sh
sudo python3 tools/benchmark_sched_ring.py --module kernel/linux_monitor_sched.ko \
  --raw /path/to/new-lab-run --output result.json --rounds 12 --repeats 9
```

实验同时比较内核环、旧版 50 ms 最新值采样，以及按线程过滤相同 tracepoint 的 `perf record`。三组按同一告警时点和窗口统计。以上 CPU 时间相差不超过 100 µs 为匹配条件，计算匹配数与延迟误差。固定工作量对照单独比较空白、内核环加轮询、仅运行过滤版 perf 三种模式。报告同时给出完整 perf 文件大小、告警落库 JSON 字节数，以及统一二元组口径的双方窗口数据大小。告警由实验控制器发出，用于单独验证留存链路。

### 与 ftrace 自动告警归档对照

```sh
sudo python3 tools/benchmark_ftrace_alerts.py --module kernel/linux_monitor_sched.ko   --raw /path/to/new-ftrace-run --output ftrace-result.json --rounds 12 --repeats 9 --buffer-kib 64
```

实验在 `tracefs` 中创建独立实例，仅开启同一目标线程的两个调度事件，按相同的告警时间进行归档。有快照接口时读取快照，缺少接口时在后窗口结束后暂停该实例、读取、恢复。候鸟和 ftrace 都按告警 ID 持久化到相同的 SQLite 表结构，并用过滤版 perf 核对事件。测量归档就绪时间、内核采集缓冲和归档大小。固定工作量轮次单独运行，稳态开销测试不含告警落库。`--buffer-kib` 每次设置 ftrace 的每 CPU 缓冲值，另用较小的值检查容量对结果的影响。运行前确认 `/sys/kernel/tracing/instances` 可用，脚本结束会卸载模块并移除专用实例。

### 持续采集的开销对照

```sh
sudo python3 tools/benchmark_stream_collectors.py --module kernel/linux_monitor_sched.ko --raw /path/to/new-stream-run --output stream-result.json --ftrace-kib 16 --windows 3 --repeats 3
```

候鸟持续读取内核环，ftrace 从独立实例的 `trace_pipe` 连续排空，两个采集器都按 50 ms 批量读取、维护相同时间范围的历史，并在收到同类型告警后保存到 SQLite。两组交错独立执行，分别用持续过滤的 perf 校验可比的样本保留率。脚本在已有 CPU、memory 控制器的 cgroup v2 层级下，为每次采集器运行建立独立的临时 cgroup，读取 `cpu.stat`、`memory.current` 和 PSS。内核缓冲大小独立报告，避免与 cgroup 内存重复加总。受其他任务上下文影响的内核采集成本不能靠采集器 cgroup 完整归因。

另运行 `tools/benchmark_stream_cpu.py` 可测固定工作量的组合 CPU。目标线程和采集进程进入同一个临时 cgroup，并加入无采集的空白组。采样区间内不执行 perf 和告警归档。

## CPU 告警归因

启用 `MONITOR_EVIDENCE_WINDOW=1`，使用逐次环版本的内核模块追踪一个存活线程。后端每约 200 ms 读取目标线程所在的 cgroup v2，包括 `cpu.stat`、`cpu.max`、`cpu.pressure`，并采集主机 CPU PSI 供查看。归因随窗口落库，告警中心可展开资源证据时间线。建议将目标服务置于专用 cgroup，保证服务账号对两路内核设备和相关 procfs、cgroup 文件有读取权限。同核竞争判定需要目标线程只允许运行在一个逻辑 CPU。

- **同核竞争**：同一个窗口有逐次唤醒等待，目标 cgroup CPU PSI 上升，且同核非空闲时间减目标 cgroup CPU 用量后仍有持续的外部活动迹象。
- **配额限流**：目标 cgroup 有直接配置的 CPU 配额，窗口内 `nr_throttled` 与 `throttled_usec` 均达到判定阈值。
- **两者同时出现**：两条证据链均成立，至少一个资源采样区间同时出现限流和外部繁忙信号。
- **归因证据不足**：覆盖低于窗口的 75%、观测对象变化、祖先配额影响难以分离，或证据未满足条件。它也是空闲对照的预期结果。

主机 PSI 供上下文查看。时间线中的外部活动估计基于逻辑 CPU 计数减去整个目标 cgroup 的用量，受 jiffy 和读数时差影响。结论针对观察窗口与目标 cgroup，同组其他工作负载、可迁移线程、祖先配额和短时缺测都可能限制判定。

```sh
sudo python3 tools/benchmark_cpu_diagnosis.py --module kernel/linux_monitor_sched.ko --database /tmp/bird-diagnosis.sqlite --output diagnosis.json --repeats 3
```

脚本用临时 cgroup 分别构造空闲、设配额但未耗尽、同核竞争、直接配额耗尽、竞争与限流并存五组场景，由实验控制器发出告警。输出保留预期标签、实际标签及证据，便于复核误判和不确定结果。运行前确保候鸟模块未被其他服务使用。

### 与 Coroot CPU Inspection 对照

先用 `tools/record_coroot_comparison.py` 实采相同的故障窗口，保留配套候鸟 JSON 与 SQLite。`tools/compare_coroot_replay.py prepare` 将同批窗口里的 Linux 计数换算成 Coroot 检查需要的速率。对照使用 [Coroot 提交 8046c056](https://github.com/coroot/coroot/tree/8046c0567342a3840d0adbe42d96b3e9f939bf8b)，把 `tools/coroot_cpu_replay_test.go` 作为新测试文件复制到上游 `auditor` 目录。Go 1.25.5 的构建环境运行 `go test -c -o bird-coroot-auditor.test ./auditor`。随后设定 `BIRD_COROOT_INPUT` 和 `BIRD_COROOT_OUTPUT`，执行生成的测试二进制并用 `-test.run ^TestBirdCPUReplay$` 选择回放。最后用 `compare_coroot_replay.py report` 输出故障标签和原生检查结果。

`tools/live_coroot_comparison.py` 为实时延迟测量预热同一二进制，通过 Docker 标准输入输入告警窗口数据，并把检查输出存进另一个 SQLite 数据库。两边使用相同的告警时点与后窗口预算。对照针对 Coroot CPU 审计本身，使用采集和速率适配，没有部署完整的 Coroot 采集、通知或 RCA 管线。原生告警与实验标签的映射详见报告。

## Agent 工具执行预算与审计

本地执行器模拟 Agent 调用两个预登记工具。每次调用有独立的执行 ID、systemd 临时服务和 cgroup v2。CPU 配额限制可消耗的 CPU 时间，运行时限到达后 systemd 终止整个任务组。控制台的「工具审计」通过只读接口查看状态、最近读取的内核计数及任务组清理结果。

```sh
# 有 systemd 用户管理器的 Linux 上，以普通用户执行
python3 backend/agent_runner.py checksum --quota 25 --seconds 2
python3 backend/agent_runner.py bounded-worker --quota 25 --seconds 2

# WSL 用户总线未启动时，用系统管理器启动普通账号下的工具
sudo python3 backend/agent_runner.py checksum --system-user "$(id -un)" --quota 25 --seconds 2
sudo python3 backend/agent_runner.py bounded-worker --system-user "$(id -un)" --quota 25 --seconds 2
```

默认记录写入 `backend/data/agent-runs.sqlite3`。可以让后端和执行器使用同一个 `MONITOR_AGENT_DB_PATH`。如由系统管理员运行执行器，请给后端账号相应路径的只读访问权限。新记录先登记，结束后更新原执行 ID。执行器异常中断后若仅留下登记状态，应先核查对应的 systemd 单元。CPU 计数是任务组存活期间最后一次成功采到的累计值。任务组已经释放时仍可展示该样本。真正的结束原因取自 systemd，任务组是否清空取自 cgroup 状态。

一次 WSL 2 并行实测中，两组都设置 25% 单核配额和 2 秒时限。校验任务正常返回，最后一次观测记录 1 个被限流周期。另一个任务以 `timeout` 结束，记录 20 个被限流周期，执行期间观察到 1 个子进程，结束后确认 cgroup 已清空。偶发一次限流也可能出现在正常任务中，所以限流次数不单独用来判断是否超时。

本实验的执行边界是固定的本地工具。后端只提供读取接口，CPU 资源约束与不可信代码隔离分别由不同机制保障。

## 项目结构
```
linux-monitor-platform/
├─ backend/          # FastAPI + psutil 采集与接口
│  ├─ app.py
│  ├─ requirements.txt
│  └─ venv/          # 本地虚拟环境（已在 .gitignore）
├─ frontend/         # 前端仪表盘（纯静态 HTML/JS）
│  └─ index.html
├─ .gitignore
└─ README.md (已合并到根 README，仅保留此文档)
```

## 快速开始
后端（Python 3.10+）：
```bash
cd linux-monitor-platform/backend
python3 -m venv venv
source venv/bin/activate
pip install -U pip
pip install -r requirements.txt
uvicorn app:app --host 127.0.0.1 --port 8000 --reload
```

前端（本地静态服务）：
```bash
cd linux-monitor-platform/frontend
python3 -m http.server 8080
# 浏览器访问 http://127.0.0.1:8080
```
前端默认请求同主机的 8000 端口。换后端端口时，修改 `frontend/index.html` 中的 `API_BASE`。

### 一键命令（Makefile）
Linux / WSL 下，在项目根目录执行 Makefile 命令。
```bash
# 初始化并启动（创建虚拟环境、安装依赖、启动后端与前端）
make up

# 停止服务 / 重启
make down
make restart

# 安装与运行（单独使用）
make venv        # 创建后端虚拟环境
make install     # 安装后端依赖
make start       # 启动后端与前端（后台运行，日志写入 .run/）
make stop        # 停止后端与前端

# 诊断与信息
make status      # 查看后台进程与健康状态
make urls        # 显示访问地址（后端/前端）
make logs        # 查看最近日志（后端/前端）
make backend-log # 查看后端日志（最后 100 行）
make frontend-log# 查看前端日志（最后 100 行）
make health      # 打印后端健康接口
make demo        # 快速演示各 API 输出

# 清理
make clean       # 清理 .run/、__pycache__、*.pyc
```
运行产物与日志位于 `.run/`（已加入 `.gitignore`）。

## 验证
- 前端页面显示 CPU、内存、磁盘、网络 4 张实时曲线（每秒更新）。
- `http://127.0.0.1:8000/api/data` 返回实时采样数据（含网络 Mbps）。
- `/api/config` 返回阈值配置；前端卡片按阈值着色。
- 进程 Top-N 页面（滚动表格，按激活刷新）。
- 图表支持精确 tooltip（两位小数）、时间轴、点高亮；网络图展示收/发两条曲线（Mbps）。

## 常见问题
- 跨域：直接用 `file://` 打开 HTML 可能被策略拦截，建议启用本地静态服务。
- 端口占用：若 `8000` 被占用，可改 `--port 9000`，并同步调整前端的后端地址。

## 功能说明
- 后端 FastAPI 提供接口：
  - `GET /api/data` 最新与历史指标
  - `GET /api/top?by=mem&count=25` 进程 Top-N，可按 CPU 或内存排序
  - `GET /api/metrics` 统计窗口值
  - `GET /api/events` 最近事件列表
  - `GET /api/alerts` 每条告警的最新状态，支持按状态、设备、级别和来源筛选
  - `GET /api/events/stream` SSE 实时事件流
  - `GET /api/config` 当前阈值/规则配置
  - `GET /api/rules` 规则列表
  - `GET /api/health` 健康状态
- 前端页面：
  - 设备管理显示设备状态、分组阈值及 CPU 和内存历史趋势。
  - 本机概览显示 CPU、内存、磁盘和网络的实际采样趋势。
  - 进程排行支持 CPU 或内存排序，以及 Top 10、25、50。
  - 告警规则集中展示本机规则与各业务组策略。
  - 告警中心展示当前告警、待确认、已恢复和事件历史，支持级别、类别和关键词筛选。



### 正确停止与诊断
- 使用 `make down` 或 `make stop` 停止后端与前端（后台进程）
- 停止命令只处理本项目记录的 PID。如果端口仍被占用，可运行：
  - `make status` 查看进程与端口占用（含 8000/8080）
  - `pgrep -fa 'uvicorn|http.server'` 检查残留进程
  - `ss -lntp | awk 'NR==1 || /:(8000|8080)\b/'` 检查端口占用
- 前端页面在 `http://127.0.0.1:8080` 打开时，即使后端停止，也会继续显示历史曲线；但卡片与表格会停止更新，事件流显示“未连接”。

## 多设备监控

本机概览由 psutil 采集。设备管理层直接复用夜莺生态的 **Categraf 采集器**与其原生心跳格式，接收 CPU、内存和设备元信息。后端自行实现设备清单、历史窗口、业务组阈值、失联判定和统一事件记录。

```text
Categraf → POST /v1/n9e/heartbeat → 设备历史 + 业务组规则 → 统一事件流
本机 psutil → 本机阈值和进程证据 ──────────────────→ 统一事件流
夜莺 Callback ─────────────────────────────────→ 统一事件流
```

### 注册一台设备

1. 参考 `backend/config.fleet-example.json` 设置业务组，并填入预计接入的设备 ID。通过 `MONITOR_CONFIG_PATH` 选择这个配置文件。建议另设 `MONITOR_DB_PATH` 存放实验数据。
2. 设置 `FLEET_INGEST_TOKEN` 后启动后端。在设备上使用官方 [Categraf Release](https://github.com/flashcatcloud/categraf/releases) 并核对 SHA-256。本次验证使用 v0.5.26 Linux amd64 精简版。
3. 将 `integrations/categraf/config.toml` 放进一个单独的空目录。把 `hostname` 改成服务端配置中的设备 ID，填入接收地址与相同 token，然后执行 `./categraf --configs <该目录>`。此模板只启用心跳。完整指标接入继续交由夜莺或其他时序库的 Remote Write 管道处理。
4. 打开页面的「设备管理」。设备首次上报后进入在线状态。可以按业务组或状态筛选，选中设备后查看趋势及该组阈值，点击「查看本机事件」过滤到这台设备。

### 规则和运行边界

- 组策略仅由服务端配置确定。客户端传来的标签不影响所属组。当前按单管理员、可信采集网部署，共用接入 token，组名用于归属和规则范围。跨主机传输时可把接收端放在内部 HTTPS 代理之后，仅向采集器开放心跳路径。
- CPU 和内存检查要求连续若干条有效样本达到阈值。超出心跳间隔后的样本不会与断线前的样本合并计数。设备从未上报时显示「待上报」；曾上线的设备失联后生成告警，下次有效心跳关闭该告警。心跳失联意味着采集通路无数据，也可能由采集器停止造成。
- SQLite 保留配置时间范围内的心跳趋势，默认 24 小时；设备最近状态单独保留。按设备去重旧的毫秒时间戳，使用中心接收时间计算在线状态。历史接口默认返回最近 600 个点，上限 2000 个点。
- Categraf 配置模板从上游 `conf/config.toml` 改写，保留 [MIT 许可证](integrations/categraf/LICENSE)。采集器二进制由上游发布，项目压缩包内提供配置模板。本项目的分组设计参考了 [夜莺业务组](https://n9e.io/zh/docs/concepts/business-groups) 与 [对象心跳](https://n9e.io/zh/docs/data/categraf/targets)。

## 告警状态与续读

本地规则连续越线后产生触发事件。点击「确认」会写入一条确认记录，下一次有效采样回到阈值范围后写入恢复事件。缺失指标显示为「—」，不会作为恢复条件。夜莺告警由夜莺的恢复通知关闭。当前告警按告警标识聚合，已恢复的条目退出当前队列。触发、确认和恢复记录可以在「事件历史」里回看。

事件默认存放于 `backend/data/events.sqlite3`，可通过 `MONITOR_DB_PATH` 指定其他路径。重启后仍可查询。事件页显示最近 200 条。先读取 `GET /api/events?limit=200` 的 `cursor`，再连接 `GET /api/events/stream?after=<cursor>`，可接续读取之后的事件。浏览器重连时会用 `Last-Event-ID` 自动续读。删除数据库会重置序号，届时刷新事件页即可。

## CPU 告警的进程证据

本平台在本地 CPU 上限规则触发时附带近期进程证据，支持告警恢复后回看。后台每约 2 秒读取一次进程累计 CPU 时间，用 PID 和进程创建时间匹配两次样本，按 CPU 时间增量保留前 5 个进程。该采样任务独立于主机指标采样。进程退出、权限不足、计数回退或 PID 被复用时，不把这两次读数硬配对。

在「告警中心 → 事件历史」里点击对应触发记录的「查看进程证据」，可以看到采样窗口、证据距触发的时间、可比较的进程数，以及各进程消耗的 CPU 秒数和占逻辑 CPU 总容量的比例。证据随触发事件存入 SQLite，确认和恢复不会改写该快照。缺少近期可比较样本时，事件仍然保存，并显示证据缺失。进程排名提供排查线索，根因需结合日志和业务情况验证。

夜莺的回调可继续接入同一个事件页。本地进程快照只附加给本机 CPU 规则；夜莺通知可能来自其他机器，默认不附加本机进程信息。这一设计借鉴夜莺把事件处理挂到告警链路的思路，进程采样、匹配、计算和持久化在本仓库实现。[夜莺事件 Pipeline 文档](https://n9e.github.io/zh/docs/events/pipelines)

本地验证时可以用 `MONITOR_CONFIG_PATH` 指定另一份规则配置文件，配合 `MONITOR_DB_PATH` 隔离验证事件。默认规则仍读取 `backend/config.json`。

## 内核态课程实践扩展

自编的 C 内核模块观察单个线程的唤醒到运行延迟，通过字符设备把结果交给平台。CPU 配额实验通过 cgroup v2，由 Linux 内核对受控任务组执行。构建、卸载、演示步骤和验收边界见 [内核态扩展说明](kernel/README.md)。

## 接入夜莺 Callback

本项目接收夜莺默认的 Callback JSON 事件数组，不需要自定义请求体。参考 [夜莺 Callback 文档](https://n9e.io/zh/docs/notifications/callback)。

1. 在后台服务进程设置 `NIGHTINGALE_WEBHOOK_TOKEN` 并重启。使用与其他系统分开的随机 token，保存在本地环境或密钥管理服务中。未设置时接口默认关闭。
2. 在夜莺「告警通知 → 通知媒介」创建一个 Callback 媒介。请求方法选 `POST`，地址填夜莺进程可访问的 `http(s)://<monitor-host>/api/integrations/nightingale/webhook`，如果直连默认后端则使用 8000 端口。请求头设置 `Content-Type: application/json` 和 `Authorization: Bearer <token>`，请求体保留默认的 `{{ jsonMarshal $events }}`。
3. 把此媒介挂到目标通知规则，并启用恢复通知。通过一条实际告警验证触发和恢复都出现在事件页。接口响应包含 `accepted` 和 `ignored`，方便识别重复通知。单批最多 100 条，整个请求上限 1 MiB。
4. 如果夜莺在另一个容器或主机中，填写后端对夜莺可达的地址，勿使用容器自己的 `localhost`。首选通过反向代理只转发 Webhook 路径，其余 API 和操作页面保留在本机私有网络。Linux 上可用 `make start MONITOR_BIND=<私有接口IP>` 显式监听指定接口。跨主机建议由代理提供 HTTPS。

去重依据是夜莺实例所发事件的集群、`hash` 和 `first_trigger_time`，缺少首次时间时回退到 `trigger_time`。同一轮告警的重复投递会被忽略。如果恢复先到，迟到的触发也不会重新打开该告警。此接收端面向一个夜莺来源，两套独立实例建议分别配置接收端。事件确认发生在本平台，夜莺侧的确认状态独立。

### 运行回归测试

```bash
python -m pip install -r backend/requirements.txt pytest httpx
python -m pytest -q
```

回归覆盖夜莺请求鉴权、批量校验、告警去重和乱序处理、确认与恢复、SQLite 重读、超过 200 条事件后续读，以及采样故障与恢复。进程证据测试覆盖 PID 复用、计数回退、证据过期、临时采集失败及快照跨告警状态保留。

## 许可证

- 项目自有代码与文档默认采用 [MIT](LICENSE)，另有许可声明的文件按其各自声明授权。
- Linux 调度观测内核模块 [kernel/linux_monitor_sched.c](kernel/linux_monitor_sched.c) 开头标注为 GPL-2.0-only，完整条款见 [kernel/COPYING](kernel/COPYING)。
- [Categraf 示例配置](integrations/categraf/config.toml) 保留原作者版权声明和[上游许可证](integrations/categraf/LICENSE)。
