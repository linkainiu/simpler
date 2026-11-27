# 从零接手昇腾 950 到 960 的 SWA 迁移

你的任务是把 DeepSeek V4.1 Flash 第 0 层的 SWA 子图从昇腾 950（仓库里叫 A5）迁到昇腾 960（A6）。前一版留下的源码、任务计划、固定输入和参考结果已同步到主仓。本文以 `a6-migrate-case` 的 `e56ed1cea` 和其 005 归档为基础，跟着正文可完成源码走读、离线检查、上板复现、限核和分析。当前主仓在 960 使用随仓快照重组 callable，950 历史对照使用能解析旧 callable 的原迁移版本。[当前主仓 8C8V 验收命令](../../tests/fdwic/a6_dsv41_scheduler/doc/usage.zh-CN.md#960-8c8v-单卡验收)

## 1. 先弄清楚手头这版做到哪了

| 归档 | 已经证实 | 对接手有什么用 |
| --- | --- | --- |
| 004 旧图 | 960 单卡跑通，16 个计算任务、616 次核调用、30 个缓冲区通过校验。L0 AICore 窗口 290.068 µs | 证明旧图在归档环境中能端到端跑通，可参考当时如何适配和测量。[004 报告](../../tests/fdwic/a6_dsv41_scheduler/results/004-a6-swa-output-tiles/README.zh-CN.md) |
| 005 新图，950 | 同一份新图和输入已通过 25 个缓冲区的校验。15 个计算任务，632 次核调用 | 作为 005 的正确性参考，并用留存的 L1/L2 学习看图。[005 报告](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/README.zh-CN.md) |
| 005 新图，960 | 19 个业务核已组包，默认计划 660 次核调用。归档里默认方案在 `t0` 超时，`--five-block-t0` 诊断方案通过 `t0` 后在 `qkv_quant` 超时 | 先确认新环境是否复现，若复现就定位具体 block 停在哪一步。归档中尚无这版的整层校验通过记录。[005 故障证据](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/README.zh-CN.md) |

004 与 005 的任务图、分片与校验范围不同。登记性能时为各自保留版本号。当前仓库的 950 套件还有其他模型子图，独立 A6 用例的范围是 SWA 单卡回放。原始双卡 forward 用于生成快照，运行随仓 SWA 快照只需一张卡。[独立用例范围](../../tests/fdwic/a6_dsv41_scheduler/README.zh-CN.md) · [快照来源](../../tests/fdwic/a6_dsv41_scheduler/doc/usage.zh-CN.md)

一份迁移结果要能回答三个问题。**能启动**看目标卡能否加载正确的三端产物、发现核组并执行任务。**算对**看 005 夹具的 25 个设备缓冲区是否和参考一致。**够快**在通过校验后测 L0，并记录卡号、调用次数和核组数。能编译 19 个核仅验证了工具链和装载格式所需的一部分条件。005 的默认计划与五块诊断计划各自保留结果，后者的任务分片与正式默认计划不同。

## 2. SWA 算的是什么

**Token** 是模型处理的一个位置，每个位置用一组数字表示。Attention 用当前位置的 **Q（query）** 与历史位置的 **K（key）** 比较，得到匹配分数。将这些分数经 softmax 转为权重，再按权重汇总对应位置的 **V（value）**。**KV cache** 保存历史计算出来的 K/V，后续位置可以读取。硬件章节里的 **V 核**指向量核，与注意力公式里的 V 值分别读。

**SWA（Sliding Window Attention，滑动窗口注意力）**限制当前 query 可看的历史范围。以包含当前位置、宽度为 4 的因果窗口举例，位置 10 读取位置 7～10，下一位置读取 8～11。真实用例中，要关注核函数收到的窗口索引、KV 缓冲区布局和有效长度。**Head（注意力头）**是 attention 的一个并行分组，迁移代码会把不同 head 交给不同分片计算。[SWA 编排和窗口参数](../../tests/fdwic/dsv41_scheduler/workloads/pypto_lib_latest/vendor/orchestration.cpp) · [实际 attention 核](../../tests/fdwic/dsv41_scheduler/kernels/pypto_lib_latest/vendor/external/sparse_gather_vf.cpp)

### 手算一次窗口 Attention

假设一个 head 的窗口里只有两个有效位置。缩放后的 Q/K 匹配分数分别是 `0` 和 `ln(3)`，两个位置的 V 值分别是 `2` 和 `6`。本例用单个数字表示 V，实际是向量。

1. 对分数取指数，得到 `1` 和 `3`。
2. 除以指数之和 `4`，softmax 权重为 `0.25` 和 `0.75`。
3. 对 V 加权相加，输出为 `0.25 × 2 + 0.75 × 6 = 5`。窗口外位置不参与这个计算。

按张量来读，单个 head 可把 `Q` 想成 `[query 数, 维度]`，把其窗口内的 `K` 想成 `[key 数, 维度]`。用 `Q × Kᵀ` 得到每个 query 对各 key 的分数，经 softmax 后再乘 `V`。一个 query 的概率归一化分母由它的有效 key 决定。因此把工作按 head 拆开时，两半 head 的结果可写到各自的位置。若把同一个 head 的 key 范围拆给多个计算分片，则需要合并局部最大值、分母和局部加权结果。读 `sparse_gather_vf.cpp` 时，先区分 head 半区分配与它的 `Balanced` 局部结果合并路径。005 固定 plan 捕获的 `t22` 使用 `balanced=0`。实际 kernel 还有 sink、数据格式和流水线处理，手算用来理解窗口、softmax 与加权汇总的关系。[Attention 工作划分](../../tests/fdwic/dsv41_scheduler/kernels/pypto_lib_latest/vendor/external/sparse_gather_vf.cpp#L278) · [005 捕获参数](../../tests/fdwic/a6_dsv41_scheduler/adapt_plan.cpp#L36)

这里的 `swa` 用例是一个子图，包含 attention 前后的处理。拆开看有如下几段。

| 阶段 | 做什么 | 可以搜的名字 |
| --- | --- | --- |
| 输入准备 | 折叠和归一化输入，补齐张量，量化后交给投影 | `hc_collapse_norm`、`zero_bf16_padding`、`qkv_quant` |
| Q/KV 投影 | 用矩阵乘变换输入，生成 Q 和 KV。归一化及 RoPE（旋转位置编码）处理也在这一段 | `_proj_q_a`、`_proj_q_b_aic`、`_proj_kv`、`norm_rope_publish` |
| 窗口 Attention | 按索引读窗口里的 KV，计算匹配分数与加权汇总 | `_gather_sparse_vf_rows_aic`、`_gather_sparse_vf_rows_aiv` |
| 输出与旁路合并 | 输出量化、两段输出投影，最后与另一条 mHC 分支合并 | `mhc_sinkhorn`、`_quant_o_vf`、`_o_proj_a_aic`、`_o_proj_b_hc_post_aic` |

**投影**通常是矩阵乘。**量化**将值映射到更低精度的表示，此时还要追踪缩放系数 `scale`。**归一化**根据输入统计量调整数值幅度。接手时对这些操作先学会核对输入输出的 `shape`（形状）、`dtype`（数据类型）、布局、步长和数值范围。读 `edges.tsv` 可以看到主计算链与旁路在融合输出处汇合。该表里的数字是局部索引，按 `tasks.tsv` 的数据行从 0 开始计数。[计算任务表](../../tests/fdwic/dsv41_scheduler/workloads/pypto_lib_latest/swa/tasks.tsv) · [依赖边表](../../tests/fdwic/dsv41_scheduler/workloads/pypto_lib_latest/swa/edges.tsv)

### 计算图里的三条数据路径

```mermaid
flowchart LR
    t8["t8 输入归一化"] --> t9["t9 补零"] --> t12["t12 QKV 量化"]
    t12 --> t16["t16 Q-A"] --> t17["t17 Q 归一化量化"] --> t18["t18 Q-B"] --> t22["t22 Attention"]
    t12 --> t19["t19 KV 投影"] --> t20["t20 归一化与 RoPE"] --> t22
    t8 --> t20
    t22 --> t30["t30 输出量化"] --> t33["t33 O-A 投影"] --> t34["t34 O-B 与 mHC post 融合"]
    t24["t24 HC RMS"] --> t27["t27 mHC Sinkhorn"] --> t34
    t26["t26 HC Linear"] --> t27
```

图中的编号是源码任务号。从依赖表可以核对源 `t12` 的两个直接后继是 `t16` 和 `t19`，分别进入 Q 和 KV 路径。`t22` 必须等 Q 和 KV 两条路径都满足依赖。mHC 旁路也有自己的前驱，在最终 `t34` 汇合。这解释了为什么泳道上会出现互相独立的任务重叠，或者两个一开始就能跑的任务在超时快照里同时未完成。[005 任务表](../../tests/fdwic/dsv41_scheduler/workloads/pypto_lib_latest/swa/tasks.tsv) · [005 依赖边](../../tests/fdwic/dsv41_scheduler/workloads/pypto_lib_latest/swa/edges.tsv)

### 从源码所见的数字到实际内存

用一个小张量练习。假设行优先张量的形状是 `[3, 4]`，每行在内存中按 8 个元素留位，view 的 `start_offset=2`。逻辑元素 `[1, 2]` 对应底层第 `2 + 1 × 8 + 2 = 12` 个元素。若元素是 2 字节的 BF16，字节偏移是 `24`。`shape` 描述可见区域，`stride` 描述沿一个维度移动时跨过几个元素，`start_offset` 指 view 从底层缓冲区的哪里开始。布局可能有补齐和分块，核内地址公式要与张量描述符、编排时的 view 一起读。[QKV 入口读 view 偏移的实例](../../tests/fdwic/dsv41_scheduler/kernels/pypto_lib_latest/vendor/aiv/qkv_quant.cpp#L724)

量化先用一个整数演示。若用 `scale=0.5`、按 `round(x/scale)` 编码，输入 `1.1` 会得到 `2`，按 `2 × 0.5` 恢复成 `1.0`。实际 `qkv_quant` 的输入是 BF16，输出分成 FP8 E4M3 的数据和 E8M0 的缩放系数，编码、舍入和边界处理以核实现为准。调试时要分别核对数据与 scale，还要确认一段 scale 覆盖的是哪一块数据。若上板后只有补齐区不一致，也要查这块由量化核还是上游 `zero_bf16_padding` 初始化。[QKV 参数类型与入口](../../tests/fdwic/dsv41_scheduler/kernels/pypto_lib_latest/vendor/aiv/qkv_quant.cpp#L707)

## 3. 看懂卡、核组、task 和 block

| 名称 | 在本项目中的含义 | 看日志时用来判断什么 |
| --- | --- | --- |
| Host | 运行 Python、原生 runner 和编排代码的 CPU | 是环境、组包、建图还是参数绑定失败 |
| AICPU | 设备侧的控制 CPU。HBG 中负责握手、发现 worker、开启执行、监控和退出 | 是否已通过 bootstrap 并放行计算 |
| AICore | 执行业务核的计算单元。AIC/CUBE 做矩阵运算，AIV/VECTOR 做向量运算、归约等 | 哪一种核领到了任务、跑了多久 |
| `cluster` / 核组 | 一组配对的 C/V 执行资源。归档 950 为 32 组 `1C2V`，960 为 54 组 `1C1V` | 一个 MIX block 的 C/V 配合和可同时驻留的 block 数 |
| `task` | 图中一次提交，描述核函数、参数、分片数、参与的核角色和依赖 | 对应哪一步计算、上游提供哪些数据 |
| `block` | 一个 task 的逻辑分片。`block_idx` 是分片号，`block_num` 是分片总数 | 哪些 token、head、行或列由该分片处理，是否漏算或重叠 |
| `worker` / `owner` | 本轮运行中接活的 AICore 逻辑身份。通过握手记录可关联物理核 | 超时到底是哪一个执行者持有该 block |
| 一次核调用 | 一个 block 在一个核角色上的一次函数执行 | 例如 48 个 `1C1V` block 合计 96 次核调用 |

读核源码时常看到 **GM**（全局内存，装张量和调度状态）、**UB**（向量核片上缓冲区）、**L1**（核内存储层级）、**SSBUF**（本用例用作组内共享区）。**Tile** 是核函数每次搬运或计算的一小块数据。一个 block 可以循环处理很多 tile。检查 950 到 960 的适配时，要看 tile 大小、对齐、片上缓冲区使用和搬运顺序。本文后面说的 **L0/L1/L2 采集等级**属于 profiler 的编号。[芯片分层](../hardware/chip-architecture.md) · [960 拓扑与存储](../../tests/fdwic/a6_dsv41_scheduler/doc/a6-evidence-2026-11-17)

以一个向量 block 为例，常见的顺序是 `TLOAD` 从 GM 搬数据到 UB 中的 tile，向量流水做计算，`TSTORE` 再把结果写回 GM。`TASSIGN` 对应给 tile 指定片上缓冲区位置。核源码里的 `set_flag`、`wait_flag`、`pipe_barrier` 约束异步搬运和计算之间的顺序。例如缓冲区 `UB0` 正在被写回读取时，如果下一个 tile 提前把输入覆盖进 `UB0`，可能只在并发较高时出错。读同步时写下哪个流水发事件、哪个流水等、保护的是哪个缓冲区、下一次复用是哪一轮。C/V 各自的核内流水，以及 HBG 保证整个前驱 task 完成的图依赖，是两个不同层级的同步。[平台存储模型](../hardware/chip-architecture.md) · [QKV 的搬运和同步实例](../../tests/fdwic/dsv41_scheduler/kernels/pypto_lib_latest/vendor/aiv/qkv_quant.cpp#L319)

## 4. 从一次运行理解调度与同步

```text
Host 读取快照和任务计划 → 恢复张量和图依赖 → 上传运行图与参数
    → AICPU 握手并放行 → AICore 认领 block → 等依赖和同步条件
    → 调用业务 kernel → 发布完成贡献 → 后继可执行 → Host 校验输出
```

任务图里的每条边表示一个执行依赖。例如 A 产生 B 要读的张量，A 有两个 block。B 的 worker 可能已经领到 block，得等 A 的两个分片都完成记账后才能读取 A 的输出。复测时区分 **认领（`CLAIMED`）**、**允许进入（ready）**、**业务核返回**和**完成计数发布**。MIX 的同一分片还需要 C/V 之间协调。开启 `sync_start` 的任务要求其分片作为一批同时驻留。普通任务通常可以分多批执行。改变 `block_num` 后要重新证明每个分片的数据覆盖，调整启动宽度时要核对同步任务的容量约束。[HBG 执行槽](../../src/a5/runtime/host_build_graph/docs/RUNTIME_LOGIC.md) · [MIX 和同步启动约束](../../src/a5/runtime/host_build_graph/docs/SUBMIT_BY_CLUSTER.md)

**HBG（`host_build_graph`）**用任务目录管理领活顺序，并由 Host 为每次核调用准备 `PreparedCall`。worker 按目录领分片，检查依赖并执行。A6 路径用 GM 记录完成状态。**Percounter**也由 Host 建图，但会先按 C/V 资源、依赖和分片数做简化排程，再由 worker 按列表用计数器领票。普通任务的分片共用参数向量，当前调用的 block 上下文放在 SSBUF。两种运行时的 kernel 参数接口不同，950 对照要用各自编译的 kernel 和回放包。当前迁移分支 960 的运行入口提供 HBG，Percounter 对照在 950 套件做。[HBG 实现](../../src/a5/runtime/host_build_graph/docs/RUNTIME_LOGIC.md) · [Percounter 实现](../../src/a5/runtime/percounter/README.md) · [950 对照与 ABI](../../tests/fdwic/dsv41_scheduler/README.md) · [960 入口](../../tests/fdwic/a6_dsv41_scheduler/run.py)

### 一次认领怎样变成一次调用

假设只有两个核组，任务 A 是纯 V，分 4 个 block。任务 B 的 C block 需要读 A 的输出。A 的两名 V worker 每次各领一个分片，第一批做完后继续认领。等 A 的四个分片都已有归属时，HBG 中满足认领条件的 B 可能已有 owner。B 仍会检查 A 是否完成记账，然后才读取数据。此时 A 的 `next_block` 可表示任务已发完，`remaining` 仍可能大于零。在 A6 的 GM 路径，普通调用成功返回贡献一份完成。MIX 的组内记账会核对参与角色的成功完成。由此可以分别解释为什么 worker 已 `CLAIMED` 但泳道还没有 kernel 条带，以及为什么条带结束后 task 仍未 `DONE`。[HBG 认领、供应封口和完成记账](../../src/a5/runtime/host_build_graph/docs/RUNTIME_LOGIC.md#7-discovery-dispatch-and-completion)

Percounter 对这个例子也会等 A 的数据就绪。差别在于 Host 在准备列表时用真实 C/V 资源和单位 block 成本模拟任务何时首次有资源开跑。运行时，worker 在有空槽时按列表抢票，领到以后在本地槽里检查依赖。若单 block 任务连续出现，可以用一次计数区域表示这段列表的领取进度。这里有三种不同的量要分清。

| 计数或字段 | 回答的问题 | 例子 |
| --- | --- | --- |
| 领号进度 | 哪些分片已有人负责 | A 的 4 个 block 都已领出 |
| 完成进度 | 前驱的输出是否可被后继使用 | 4 个里还差一个核调用未记完成 |
| 同步启动到达数 | 要同步启动的 cohort 是否都已到齐 | `sync_start` 的 block 全部满足入口约束后放行 |

这也是为什么比较两种调度时要固定同一份任务图、输入和资源额度，再根据 L0、L2 判断差异来自哪里。950 的 2026 年 11 月 19 日实测，SWA L0 核窗口为 HBG `198.426 µs`、Percounter `155.792 µs`。这是当时的同卡数据。005 归档还有其他版本的 HBG 数字，均随各自提交、样本和计时口径使用。[Percounter 发票与集合入口](../../src/a5/runtime/percounter/README.md) · [950 实测条件](../../tests/fdwic/dsv41_scheduler/RESULTS.md)

## 5. 按任务号找到真正执行的 .cpp

| 先查什么 | 文件 | 读哪一列或字段 |
| --- | --- | --- |
| 模型编排如何提交任务 | [原始 Host 编排](../../tests/fdwic/dsv41_scheduler/workloads/pypto_lib_latest/vendor/orchestration.cpp) | 搜核名、`rt_submit_*`、参数及输出张量 |
| 这个任务有哪些核和分片 | [005 `tasks.tsv`](../../tests/fdwic/dsv41_scheduler/workloads/pypto_lib_latest/swa/tasks.tsv) | `source_task_id`、`kernel_names`、`lane_mask`、`block_num` |
| 核名到源码的对应关系 | [kernel manifest](../../tests/fdwic/dsv41_scheduler/kernels/pypto_lib_latest/manifest.json) | 先匹配 `name`，再看 `func_id`、`source`。`source` 相对 manifest 所在目录 |
| 960 用哪份源码和编译目标 | [编译入口](../../tests/fdwic/a6_dsv41_scheduler/compile_kernels.py) | `compile_kernel_set` 对照目标平台，A6 的 `hc_collapse_norm` 有单独源码 |
| 960 计划改了哪些分片 | [分片转换](../../tests/fdwic/a6_dsv41_scheduler/adapt_plan.cpp) | `partitions` 按源码任务号给出原始形状与目标分片数 |
| 从日志或泳道查回源码任务号 | `rank0/runN/source-task-map.txt`（运行时生成，首轮 `N=0`） | 每行是 `源码任务号 回放任务号`。按本轮产物映射 |

005 诊断日志里的回放 `t4` 是源码 `t12`。在任务表可查到 `qkv_quant`，在 manifest 查到 `func_id=8`，进入 `vendor/aiv/qkv_quant.cpp`。A5 计划有 64 个 V 分片，A6 转换后有 54 个。第一次读这份源码时，直接跳到文件末尾的 `kernel_entry`。`args[0]` 是输入张量，`args[1]` 和 `args[2]` 是量化数据和缩放系数的输出张量，`args[3]` 和 `args[4]` 是 token 数和补齐行数。继续追 `get_block_idx` 和 `get_block_num`，看分片号怎样影响循环和写回范围。`edges.tsv` 用局部索引，运行日志用回放 ID，核表用 `func_id`，按上表的文件换算。[量化源码](../../tests/fdwic/dsv41_scheduler/kernels/pypto_lib_latest/vendor/aiv/qkv_quant.cpp#L707) · [回放映射写入位置](../../tests/fdwic/dsv41_scheduler/production/replay.cpp)

### 亲手查一遍四种编号

在仓库根目录执行。最后两条用正向和反向依赖分别查看 `qkv_quant` 的上游和后继。

```bash
suite=tests/fdwic/dsv41_scheduler
workload="$suite/workloads/pypto_lib_latest/swa"
kernel_dir="$suite/kernels/pypto_lib_latest"
awk '!/^#/ {printf "local=%d source=t%s kernel=%s mask=%s blocks=%s\n", local++, $1, $2, $3, $4}' \
  "$workload/tasks.tsv"
awk '!/^#/ && $2 == 2 {print "fanin local index:", $1}' "$workload/edges.tsv"
awk '!/^#/ && $1 == 2 {print "fanout local index:", $2}' "$workload/edges.tsv"
grep -n -B 2 -A 21 '"name": "qkv_quant",' "$kernel_dir/manifest.json"
```

输出中 `local=2 source=t12 kernel=qkv_quant mask=2 blocks=64` 是原始 A5 任务表。`mask=2` 二进制为 `010`，三位从低到高依次表示 C、V0、V1。依赖表的局部索引 `1 → 2` 与 `2 → 3、6`，映射成 `t9 → t12` 与 `t12 → t16、t19`。拿到一次真实回放产物时，再在该轮 `source-task-map.txt` 里查 `12 4`。改变快照或切片后以新产物为准。用 `func_id=8` 注册 kernel 和用 `block_idx=8` 描述执行分片也是两个独立编号。[掩码解码](../../tests/fdwic/a6_dsv41_scheduler/compile_kernels.py#L34)

### 按数据方向读 `qkv_quant.cpp`

1. **入口和类型。** `kernel_entry` 从 `args` 恢复 Tensor 描述符和标量。输入地址加 `start_offset` 后是一个 `bfloat16_t*`，两个输出地址分别按 FP8 数据和 scale 解码。修改参数顺序时，核对 Host 的提交顺序、回放里的参数顺序和核入口，逐个位置对表。
2. **工作切分。** 生成代码里 `v9/v10` 是入口传入的 block 编号和总数，函数内部 `v63/v64` 接收这两个值。有效 tile 编号从 `v63` 起，每轮按 `v64` 递增。捕获的补齐行数为 `80`，这段代码按 `(80 / 16) × 20 = 100` 算 tile 编号上界。A6 的 block 8 在宽度 54 时处理 tile 编号 `8、62`，A5 宽度 64 时是 `8、72`。这些是展开后的 tile 编号，实际行列偏移在核体里进一步拆解。这个算例展示了改变逻辑分片数会改变某个 block 的工作，而只缩减物理核组、保持任务宽度 54 时，该 block 仍按 `8、62` 计算。
3. **核内计算。** 从 `TLOAD` 顺着 tile 变量追踪输入，再找量化 VF 的调用。manifest 给出 VF 附件 `vendor/vf/qkv_quant/__pypto_vf_qkv_quant_0.ll`。先认清调用前读什么、调用后产生什么，再深入生成代码中的临时变量和向量指令。
4. **写回。** 找到写数据和 scale 的两处 `TSTORE`。分别核对起始地址、步长、处理范围，以及尾部同步是否等到 store 可见。板端出现半截数据、尾行异常或只有 scale 不同时，可以直接回到相应分支核查。[QKV 分片和循环](../../tests/fdwic/dsv41_scheduler/kernels/pypto_lib_latest/vendor/aiv/qkv_quant.cpp#L181) · [QKV 主循环](../../tests/fdwic/dsv41_scheduler/kernels/pypto_lib_latest/vendor/aiv/qkv_quant.cpp#L356) · [QKV 的两个写回](../../tests/fdwic/dsv41_scheduler/kernels/pypto_lib_latest/vendor/aiv/qkv_quant.cpp#L635)

## 6. 950 到 960 具体迁了什么

### 核源码与数据分工

950 的一个 MIX block 可以用 `C+V0+V1`。移到 960 后，一个核组只有一条 V lane，原来两条 V lane 的工作仍要覆盖。以源码 `t22` 为例，950 用 24 个 `1C2V` block。960 用 48 个 `1C1V` block。960 核里用 `block_idx / 2` 还原工作分组，用 `block_idx % 2` 选择 head 的一半。以 A6 的 block 6、7 为例，两者属于同一逻辑工作分组 3，分别负责两半 head。理解这个例子后就能看出，迁移时只改任务配置里的 lane 或分片数会丢掉原分工，核内索引和计划要配套调整。[Attention 核源码](../../tests/fdwic/dsv41_scheduler/kernels/pypto_lib_latest/vendor/external/sparse_gather_vf.cpp) · [单 V 适配说明](../../tests/fdwic/a6_dsv41_scheduler/doc/a6-migration.zh-CN.md)

把公式代入 005 捕获的 `72` 个 token 与 `64` 个 head。`work_blocks = 48 / 2 = 24`，`Balanced=false` 分支按 `token = work_block + query × work_blocks` 选择 token。block 6 的 `work_block=3`、`head_half=0`，覆盖 token `3、27、51` 的 head `0～31`。block 7 取同样三个 token，覆盖 head `32～63`。把分组 `0～23` 和两半 head 遍历一遍，正好覆盖 72 个 token 的全部 64 个 head。按物理执行次数，950 是 `24 × 3 = 72`，960 是 `48 × 2 = 96`，向量调用仍为 48 次，矩阵调用从 24 增至 48。测试时分别确认输出覆盖、单次核时间和整 task 的首尾跨度。[Attention token 计算公式](../../tests/fdwic/dsv41_scheduler/kernels/pypto_lib_latest/vendor/external/sparse_gather_vf.cpp#L278) · [C/V 调用数对照](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/README.zh-CN.md#任务号核体时间与分片)

| 005 源任务号 | 计算内容 | 950 | 960 |
| --- | --- | --- | --- |
| `t12` | QKV 量化 | 64 个纯 V block | 54 个纯 V block |
| `t22` | 窗口 attention | 24 个 `1C2V` block | 48 个 `1C1V` block |
| `t30` | 输出量化 | 64 个纯 V block | 54 个纯 V block |
| `t33` | O-A 投影 | 32 个 `1C2V` block | 54 个 `1C1V` block |
| `t34` | O-B 投影与 mHC post 融合 | 32 个 `1C2V` block | 54 个 `1C1V` block |

005 转换代码核对捕获的原始形状、核角色和标量，再改这五项分片及对应 V1 槽。`--five-block-t0` 另把源码 `t8`（回放 `t0`）的 20 个纯 V 分片改为 5 个，供排障对照，总调用数从 660 变为 645。平台层也有适配，例如 960 编译目标、物理核发现、控制窗口和 GM 完成计数。核能编译只是其中一个验收点，后续还要验证启动、分片、数值和退出。[005 实际分片表](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/README.zh-CN.md) · [960 平台验证](../../tests/fdwic/a6_dsv41_scheduler/doc/a6-evidence-2026-11-17)

接手一个平台差异时，按改动范围定位。两套平台共用的数学计算和分片依赖在算子目录，按目标芯片选择编译和提取方式在 `compile_kernels.py`，修改捕获的 block 数和 lane 列表在 `adapt_plan.cpp`，启动和握手在平台及运行库。早期迁移中，O-A 投影把原来两条 V lane 分担的列处理改成单条 V lane 分两次处理。Attention 则在任务粒度把两半 head 分给两个 `1C1V` block。这两种做法都要确认输出覆盖和原来的跨核交接条件。[O-A 单 V 源码](../../tests/fdwic/dsv41_scheduler/kernels/pypto_lib_latest/vendor/external/o_proj_a.cpp) · [平台适配记录](../../tests/fdwic/a6_dsv41_scheduler/doc/a6-migration.zh-CN.md)

### 只允许用 8 核时怎么算

先确认资源额度的单位。如果给的是 **8 个核组**，就是 8 C + 8 V，启动宽度填 `8`。如果给的是 **C/V 合计 8 个 AICore worker**，配成 4 C + 4 V，启动宽度填 `4`。工作区里的 `SIMPLER_A6_BLOCK_DIM` 是接手期间新增的本地开关，需要含这项改动的 A6 HBG 运行库。其 8 核组板端验收仍待完成。

启动宽度决定最多有多少组同时参与。分片数决定一共要算多少份。005 随仓回放的 15 个计算任务实测解码均为 `sync_start=0`，所以限 8 组时可以先保持 48 个 attention 分片，由 HBG 分批执行。若捕获了新的原始 forward，要重新解码对应计划的 `sync_start` 和 block 数。验收同时看 Host 的 `block_dim resolved to 8`、设备核发现日志和结果校验。[限核命令与日志](swa-a5-to-a6-runbook.md#在-960-上限制为-8-个核组) · [回放如何恢复同步标志](../../tests/fdwic/dsv41_scheduler/production/replay.cpp)

对单个 `t22` 的理想容量做估算，48 个 MIX block 用 8 个核组至少需要 `48 / 8 = 6` 批。实际 HBG 会在核组可用时继续派发，组间可能有不同时间的启动与退出，性能观察以板端轨迹为准。若未来有 `sync_start=true` 的 48-block MIX，在 8 组资源上无法满足同时驻留约束，Host 会在准备阶段拒绝这类形状。重做这类任务的分片时，要按实际数据范围和同步协议设计并重新验证结果。[混合分片与同步约束](../../src/a5/runtime/host_build_graph/docs/SUBMIT_BY_CLUSTER.md)

## 7. 第一次复现按什么顺序做

先认清构建链。**CANN** 提供运行时、设备编译器、链接器和头文件。**PTO-ISA** 提供核源码使用的硬件指令接口，由 `pto_isa.pin` 锁定版本。**Simpler** 负责把 Host 编排和设备侧运行时接起来，调度已编译的核。**PyPTO/PTOAS** 位于上游生成链，随仓快照和 C++ 核源码可以直接进入构建与回放。**ABI** 是调用双方对参数布局、参数位置和调用方式的约定，runner、运行库与核二进制要匹配。[构建链与依赖](../../tests/fdwic/a6_dsv41_scheduler/doc/execution.zh-CN.md) · [当前指令库 pin](../../pto_isa.pin)

1. **定版本。** 记录 `git rev-parse HEAD` 和 `git status --short`，确认目标平台、卡号、CANN 版本、驱动以及仓库的 `pto_isa.pin`。能取得上一轮可复现环境时，先用那套环境。归档的 960 环境记录了 CANN 9.3.0 和当时使用的编译工具链。[归档环境](../../tests/fdwic/a6_dsv41_scheduler/doc/a6-evidence-2026-11-17)
2. **离线查快照。** 在迁移仓库根目录执行代码块中的第一条 Python 命令。它检查随仓夹具、二进制任务记录转换和参考覆盖，可以在没有 NPU 的机器上执行。[离线测试](../../tests/fdwic/a6_dsv41_scheduler/test_fixture.py)
3. **在 950 建立一个参考，在 960 单卡跑 L0。** 使用匹配目标芯片和运行时的编译产物。同一实验使用同一个快照。先看 `result.json` 中 `snapshot_inputs`、`validated_against_fused_prefix`，并保留 `console.log`。默认 005 的 960 计划在 `build.json` 应记录 15 个计算任务和 660 次核执行。[组包和单卡验收](../../tests/fdwic/a6_dsv41_scheduler/doc/usage.zh-CN.md)
4. **跑通后再采性能。** 同一版本、同一张分配卡、同一快照下先测 L0，再采 L1/L2。复现超时则按故障判读定位，并保留失败轮的原始日志。[采集脚本和指标说明](swa-a5-to-a6-runbook.md)

### 准备环境并做离线核对

在迁移仓库根目录运行。`ASCEND_HOME_PATH` 应来自当前机器上与目标芯片匹配的 CANN `set_env.sh`。下例从已经加载该环境的 shell 开始。仓库还需要 CMake、C++ 编译器、CANN 设备侧工具链和 `pto_isa.pin` 指定的 PTO-ISA。若是新工作树，可用 `python3 -m venv --system-site-packages .venv` 建立项目环境，激活后按仓库安装说明执行 `python -m pip install --no-build-isolation -e .`。当 `prepare.py` 提示 `_task_interface` 版本和源码不一致时，在本工作树的 venv 重新安装再组包。[安装说明](../getting-started.md) · [005 环境与构建](../../tests/fdwic/a6_dsv41_scheduler/doc/usage.zh-CN.md)

```bash
source .venv/bin/activate
export PYTHONNOUSERSITE=1
printf 'CANN=%s\n' "${ASCEND_HOME_PATH:?请先加载目标平台的 CANN 环境}"
case_dir=tests/fdwic/a6_dsv41_scheduler
git rev-parse --short HEAD
git status --short
cat pto_isa.pin
python -I "$case_dir/test_fixture.py"
```

离线夹具测试会编译小型 Host 工具并检查原始 plan 是否匹配、转换是否仅触及预期字段、参考是否覆盖可写设备缓冲区。通过后可以开始构建目标平台的核与运行库。完整构建时遇到 SDK 头文件或链接错误，抓日志中的第一个错误，核对实际被编译器使用的 `ASCEND_HOME_PATH`。本地此前完整构建遇到 9.2 SDK 缺少 `HcclChannelConfig` 的问题，复现时需要提供与仓库和 PTO-ISA 匹配的 SDK。

### 组包并在目标机执行 L0

以下构建命令在对应平台的 shell 运行。950 设 `platform=a5`，960 设 `platform=a6`。每次新实验用 `mktemp` 生成独立构建目录和输出父目录，便于保留两端产物和失败日志。继续执行后面示例时，沿用同一 shell 的 `replay`、`runtime`、`run_root` 变量。

```bash
platform=a6
mkdir -p build outputs
replay=$(mktemp -d "$PWD/build/swa-005-$platform-XXXXXXXX")
run_root=$(mktemp -d "$PWD/outputs/swa-005-$platform-XXXXXXXX")
runtime="$PWD/build/lib/$platform/onboard"
git rev-parse HEAD > "$run_root/commit.txt"
git status --short > "$run_root/git-status.txt"
printf 'replay=%s\nrun_root=%s\n' "$replay" "$run_root"

python simpler_setup/build_runtimes.py --platforms "$platform" --runtime host_build_graph \
  --profiling-dfx 1 --profiling-orch 0 --profiling-sched 0 --profiling-tensormap 0
python -I "$case_dir/prepare.py" build --platform "$platform" --pto-isa build/pto-isa \
  --build-dir "$replay"
python -m json.tool "$replay/build.json"
```

在 950 端运行下面这条。站点有 `task-submit` 时，包装脚本可以申请单卡，也可在已经分配好 `TASK_DEVICE` 的会话使用。确认 950 的 HBG 参考先能通过。

```bash
python -I "$case_dir/run.py" --build-dir "$replay" --runtime-lib "$runtime" \
  --runtime host_build_graph --warmup 1 --rounds 1 --output "$run_root/smoke"
```

`TASK_DEVICE` 是分配给当前作业的逻辑卡号，`rank0` 是单卡回放中的第一个进程编号。默认宽度随运行流的可用资源，归档的整卡宽度为 54 个核组。配额允许默认核组宽度时，可以运行下方命令对照归档。配额只有 8 个核组时，直接使用本节的限核命令。

```bash
device=${TASK_DEVICE:?请设置已分配的 960 逻辑卡号}
mkdir -p "$run_root/ascend-default"
(
  unset SIMPLER_A6_BLOCK_DIM SIMPLER_HBG_A6_PROBE_WORKER
  ASCEND_PROCESS_LOG_PATH="$run_root/ascend-default" \
    python -I "$case_dir/run.py" --build-dir "$replay" --runtime-lib "$runtime" \
    --device "$device" --warmup 0 --rounds 1 --output "$run_root/smoke"
)
```

运行结束时检查实际产物。`snapshot_inputs` 为 `true` 表示用的是随包输入，`validated_against_fused_prefix` 为 `true` 表示参考校验通过。失败时先读 `console.log` 和设备日志，再看首轮是否已生成任务映射。限核实验把下方 `smoke` 换成 `smoke-8groups`。

```bash
tail -n 45 "$run_root/smoke/rank0/console.log"
if [[ -f "$run_root/smoke/rank0/result.json" ]]; then
  python -m json.tool "$run_root/smoke/rank0/result.json"
fi
find "$run_root/smoke" -name source-task-map.txt
```

### 在已分配的 960 上限制到 8 个核组

使用当前主仓编译的 `libhost_runtime.so` 和 005 回放包。`--8c8v` 为本次回放进程设置 8 个核组。如果 C/V 合计只能用 8 个 AICore worker，改用环境变量 `SIMPLER_A6_BLOCK_DIM=4`，并同步修改输出目录名与核发现预期。

```bash
mkdir -p "$run_root/ascend-8groups"
ASCEND_GLOBAL_LOG_LEVEL=1 ASCEND_PROCESS_LOG_PATH="$run_root/ascend-8groups" \
  python -I "$case_dir/run.py" --8c8v --build-dir "$replay" --runtime-lib "$runtime" \
  --device "${TASK_DEVICE:?请设置已分配的 960 逻辑卡号}" --warmup 0 --rounds 1 \
  --output "$run_root/smoke-8groups"
grep -RhE 'block_dim resolved to|Core discovery complete' \
  "$run_root/smoke-8groups/rank0" "$run_root/ascend-8groups"
```

预期看到 `block_dim resolved to 8` 和 `Core discovery complete: 8 AIC, 8 AIV`。若只看到 `max_block_dim=54`，那条日志记录的是流的核组上限，还应核对实际生效的宽度。若实际发现的核组数仍为 54，核对运行库路径、开关是否已编入，以及环境变量是否传给启动进程。等待任务完成后再检查 `result.json`。若有限核诊断需要，按本轮重新选 `owner`，54 组归档里的 `worker62` 无法用在 16 个 worker 的运行中。[启动宽度实现](../../src/common/platform/onboard/host/device_runner_base.cpp#L4130)

### 直接核对生成的 plan

可以用组包时编出的 `record-tool` 解码。下面只打印 15 个计算 task，防止把完整二进制记录的控制项当成额外算子。

```bash
"$replay/host/record-tool" --records-json "$replay/bundle/plan-rank0.bin" |
python -c 'import json, sys
for row in json.load(sys.stdin):
    if row["op"] == 2 and 8 <= row["id"] <= 34:
        print(row["id"], row["blocks"], row["kernels"], "sync_start=", row["sync"])'
```

默认 A6 的 `t12` 应打印为 `12 54 [-1, 8, -1] sync_start= 0`，`t22` 应打印为 `22 48 [16, 17, -1] sync_start= 0`。列表中的 `-1` 表示该角色没有业务核。按每行 `block 数 × 参与角色数` 累加为 660 次核调用。组包用的任务表、回放二进制里的分片数、上板实际核组数可以分别核对。

把常用产物认全，后面能直接告诉别人你跑了什么。

| 产物 | 里面有什么 |
| --- | --- |
| `build.json` | 平台、任务数、分片配置、核调用总数及产物指纹 |
| `bundle/plan-rank0.bin` | 给回放用的任务记录、参数和依赖 |
| `bundle/callable.bin` | 供 runner 注册的编排与核镜像包 |
| `bundle/rank0.txt`、`bundle/reference/` | 张量输入清单、文件对应关系和参考字节 |
| `rank0/console.log`、设备日志 | Host 启动、报错、退出和设备阶段证据 |
| `rank0/runN/source-task-map.txt`、`rank0/result.json` | 第 N 轮的任务号映射和成功运行后汇总的计时、验证信息 |
| `rank0/runN/chip_swimlane_records.json`、导出的 `*.json.xz` | 打点运行的每轮原始记录与可打开的代表轮泳道 |

改 `adapt_plan.cpp`、核源码或参数接口时重组包。只改 HBG 调度实现时，确认接口兼容后可复用计划与算子包并重编运行库。比较前后结果时保存 `build.json`、运行库指纹和实际命令，便于核对产物对应哪一次修改。[组包边界](../../tests/fdwic/a6_dsv41_scheduler/doc/usage.zh-CN.md) · [板端指纹记录](../../tests/fdwic/a6_dsv41_scheduler/doc/a6-environment.zh-CN.md)

## 8. 超时和精度错误分别怎么查

| 现象 | 第一份证据 | 下一步 |
| --- | --- | --- |
| 工具链编译报错 | 编译日志中的第一个 `error`、目标架构、软件版本 | 核对 CANN 与 PTO-ISA 是否匹配。例如当前工作区的 CANN 9.2 SDK 曾缺 `HcclChannelConfig` 等接口，完整 A6 HBG 构建在此处受阻 |
| 未见 worker 核发现或计算放行 | Host 的 `block_dim`、设备握手及 bootstrap 日志 | 核对启动宽度、镜像、设备初始化、发现核数和退出回执 |
| 某 task 长时间不结束 | 同一轮 `remaining`、`block_idx`、`owner`、`CLAIMED`、任务号映射 | 查前驱是否 `DONE`。再定位调用前、核返回后和完成贡献后的三处标记 |
| 跑完但参考不一致 | `validation-failure-buffer-<i>.bin` 和对应 `reference/<i>.bin` | 按清单确认张量与 dtype，定位最早错的中间结果，回到写它的 task 和 block |

**超时实例。** 005 的五块诊断计划中，首次通过 `t0` 后，回放 `t4` 的 `qkv_quant` 显示 `total=54 remaining=1`、`block=8 owner=62`、`CLAIMED`。可知还有一份未记完成。比较同一轮中出问题的分片与同类正常分片的三个标记。调用前有标记、返回后无标记时，查核体及调用边界。返回后有标记、完成贡献无标记时，查运行时完成路径。若本轮仍停在更早任务，则按实际快照定位。[005 原始观察](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/README.zh-CN.md) · [诊断命令及三个标记的判读](../../tests/fdwic/a6_dsv41_scheduler/doc/a6-environment.zh-CN.md)

**精度实例。** 当前 runner 对被校验的设备缓冲区做逐字节比较。若参考文件只有一个字节，表示整个缓冲区应重复这个字节。先确认失败缓冲区的编号、形状、dtype 和对应写入者，再找首处不同元素。整块一半像没写过时，检查 A6 的 head 或列分工及有效 block 范围。差异集中在量化边界时，检查 scale、转换和舍入。增加具有代表性的非零输入，可以覆盖固定夹具没有触发的路径。更换输入时用匹配的原始 forward 重新生成参考，并记下校验范围。[runner 比较实现](../../tests/fdwic/dsv41_scheduler/production/runner.cpp) · [刷新参考快照](../../tests/fdwic/a6_dsv41_scheduler/doc/usage.zh-CN.md)

### 复现 `worker62` 并划分故障区间

005 先后记录过不同阶段的问题。最初的 `271` 是 A6 选择完成计数后端时误走了 A5 的 `CntNotify` 路径，失败指令写到了零地址，适配中已为 A6 恢复 GM 完成记账。`t0` 的 `331` 来自向量 VF 配置问题。改用 C++ 核后已有记录能避开该报错，但 20-block 计划仍有未完成分片。测试时先看本轮设备日志中的首发异常、任务进度与失败阶段。不同提交上的错误需要分别对照产物与日志。[271、331 与重测记录](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/README.zh-CN.md)

按归档条件重做 `worker62` 对照需要已经分配且允许使用默认核组宽度的 960 卡。下面在第 7 节的 A6 构建环境中，用原来的运行库另组一个 `--five-block-t0` 包。保持 L2、1 次预热、10 次正式轮次；若第一轮超时，提取失败证据。若站点只允许 8 个核组，先用合规的限核命令复现，再按实际发现的 AIV worker 和本轮失败 owner 选择诊断目标。

```bash
probe_replay=$(mktemp -d "$PWD/build/swa-005-a6-probe-XXXXXXXX")
probe_out="$run_root/probe-L2"
probe_rank="$probe_out/rank0"
mkdir -p "$probe_rank/ascend"
python -I "$case_dir/prepare.py" build --platform a6 --five-block-t0 \
  --pto-isa build/pto-isa --build-dir "$probe_replay"
python -m json.tool "$probe_replay/build.json"
sha256sum "$probe_replay/host/native-runner" "$probe_replay/bundle/"{callable.bin,plan-rank0.bin} \
  "$runtime/host_build_graph/"{libhost_runtime.so,libaicpu_kernel.so,aicore_kernel.o} \
  "$runtime/../dispatcher/libsimpler_aicpu_dispatcher.so" > "$probe_out/sha256.txt"
(
  unset SIMPLER_A6_BLOCK_DIM SIMPLER_HBG_AICPU_DETAIL_ENABLE \
    SIMPLER_HBG_BIND_BREAKDOWN_ENABLE SIMPLER_HBG_HOST_PHASE_RECORDS_ENABLE
  runner_rc=0
  SIMPLER_HBG_A6_PROBE_WORKER=62 ASCEND_GLOBAL_LOG_LEVEL=2 \
    ASCEND_PROCESS_LOG_PATH="$probe_rank/ascend" \
    "$probe_replay/host/native-runner" "$probe_replay/bundle" "$runtime" \
    "${TASK_DEVICE:?请设置已分配的 960 逻辑卡号}" 0 "$probe_out/rootinfo" \
    "$probe_rank" 2 1 10 --runtime=host_build_graph > "$probe_rank/console.log" 2>&1 || runner_rc=$?
  printf '%s\n' "$runner_rc" > "$probe_out/runner-exit.txt"
)
grep -RhE 'A6 execution probe|unfinished task=|prepared cell|timeout site=' \
  "$probe_rank/console.log" "$probe_rank/ascend" > "$probe_out/probe.log" || true
cat "$probe_out/probe.log"
```

五块包的 `build.json` 应显示 `t0_blocks=5`、`tasks=15`、`executions=645`。先找 Host 的 `A6 execution probe enabled worker=62 cells=645` 和设备侧的 `A6 execution probe snapshot`。再找同一 `epoch` 的 `t4` block 8 与同类正常 block 0 或 1。三列 `pre/post/complete` 存的是 `worker + 1`，零表示没观察到标记。只有同轮启用和正常对照都能核实时，下面的判断才成立。[探针启动条件](../../src/a5/runtime/host_build_graph/host/runtime_maker.cpp#L1811) · [快照字段写出](../../src/a5/runtime/host_build_graph/aicpu/aicore_scheduler_error.h#L259)

| worker62 的 `pre/post/complete` | 当轮可以确认的范围 | 下一处要查的代码 |
| --- | --- | --- |
| `0 / 0 / 0` | 已认领且没读到调用前标记 | 入口许可、执行槽或标记写回前的路径 |
| `63 / 0 / 0` | 调用前已到达，未读到返回后标记 | 量化业务核、核内 flag/barrier、执行包装中的 store barrier 和返回标记 |
| `63 / 63 / 0` | 执行包装已经返回，未读到完成贡献标记 | GM 完成贡献、调用控制记录转换、标记发布 |
| `63 / 63 / 63` | 该分片贡献完成 | 核对实际遗漏的其他分片、`remaining` 和最后完成者的退休状态 |

若同轮正常对照也全零，先查是否用到了带探针运行库、日志等级和采集范围。若实际先挂在 `t0`，归档本轮真实 `t0` 行，并记录 `t4` 是否到达。若开探针反而跑通，保留两份结果，报告该配置下有无复现。用于确认功能修复的无探针轮保留原输入、原计划、原卡号，只替换变更的产物。[故障对照判读](../../tests/fdwic/a6_dsv41_scheduler/doc/a6-environment.zh-CN.md)

### 把一次字节校验失败追到写入者

假设错误消息点名 `buffer 17`。从当前运行的 `rank0` 目录拿 `validation-failure-buffer-17.bin`，从本轮包中拿 `reference/17.bin`。用下面的方法找第一个不一样的字节。示例里的 `17` 替换为实际失败编号，`rank_dir` 也要指向实际失败轮的 rank 输出目录。

```bash
buffer_index=17
rank_dir="$run_root/smoke/rank0"
python - "$rank_dir/validation-failure-buffer-$buffer_index.bin" \
  "$replay/bundle/reference/$buffer_index.bin" <<'PY'
from pathlib import Path
import sys

actual = Path(sys.argv[1]).read_bytes()
reference = Path(sys.argv[2]).read_bytes()
if len(reference) == 1:
    reference = reference * len(actual)
assert len(actual) == len(reference), (len(actual), len(reference))
for offset, (actual_byte, reference_byte) in enumerate(zip(actual, reference)):
    if actual_byte != reference_byte:
        print(f'first different byte offset={offset}, actual=0x{actual_byte:02x}, expected=0x{reference_byte:02x}')
        break
else:
    print('Buffers match byte for byte')
PY
```

拿到字节偏移后，先根据 `bundle/rank0.txt` 的缓冲区清单与 Host 传参定位数据，再根据 dtype、布局和 stride 转成逻辑行列。只有确认是连续布局时，才能直接用字节偏移除以元素大小。例如对连续 BF16 张量，字节偏移 24 落在元素 12。再从 plan 的张量地址与参数用途找到第一个写这块数据的任务。若该任务的上游中间结果已经有差异，优先修更早写坏的地方。对半区缺写查 head/列分工，对尾部异常查 `block_idx`、补齐和 store 范围，对反复运行结果变化查共享缓冲区重用与 flag/barrier。重新组包后先重复相同固定输入的校验，然后再使用已有匹配参考的补充输入。[参考比较与失败产物](../../tests/fdwic/dsv41_scheduler/production/runner.cpp#L489)

## 9. 从泳道判断性能瓶颈

泳道是一张按时间排列的图，每个 worker 有自己的行。先用归档的 950 L2 看懂一轮，再用本轮 960 输出做同样的分析。解压后在 Perfetto 选择 **Open trace file**。

```bash
mkdir -p outputs
xz -dc tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/swa-a5-main-hbg-L2.json.xz \
  > outputs/swa-005-a5-L2.json
```

### 读一条真实的 QKV 泳道事件

在 Perfetto 展开 `Worker View`，搜索 `t4-qkv_quant_spmd`。同一个 task 有多条记录，各自对应一个 block。点击 `block_idx=0`、`CoreId=32` 的那条。归档里这次调用在 `75.729 µs` 开始，`79.653 µs` 结束，核体用时 `3.924 µs`。详情里的 `dispatch-time-us=74.393`、`receive-time-us=75.238`、`kernel-start-time-us=75.729` 可以拆出从派发到接收 `0.845 µs`、接收到开算 `0.491 µs`。想查它依赖什么，看 `fanin-hint` 中的 `t1、t2、t3`，再到对应 worker 行核对这些前驱的完成时间。然后切到 `AICore Schedule (L2)` 看具体的派发、领取和执行槽活动。这条是 950、L2、单次 block 的记录，取平均时需要汇总同口径的 block 与正式轮次。[归档泳道文件](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/swa-a5-main-hbg-L2.json.xz) · [按任务聚合后的统计](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/swa-l1-kernel-times.csv)

### 用自己的 960 回放采 L0、L1、L2

默认 005 的整层校验通过后，在同一张获配卡、同一 bundle 下执行下面这段。沿用第 7 节的 `case_dir`、`replay`、`runtime` 和 `run_root`，用一个新实验目录。`native-runner` 的参数依次是 `BUNDLE RUNTIME_LIB DEVICE RANK ROOTINFO OUTPUT LEVEL WARMUP ROUNDS`。`0` 是 rank，`level` 选择采集等级，`1 10` 是 1 次预热和 10 次正式轮次。`performance.py` 校验的正是这个轮次口径。只允许使用 8 个核组时，把 `cluster_width=8` 写进下方子 shell，并使用含限核开关的运行库。需要采五块计划时，将 `replay` 指向相应诊断包，同时在 `profile_options` 中启用 `--five-block-t0`。

```bash
(
  set -euo pipefail
  unset SIMPLER_A6_BLOCK_DIM SIMPLER_HBG_A6_PROBE_WORKER \
    SIMPLER_HBG_AICPU_DETAIL_ENABLE SIMPLER_HBG_BIND_BREAKDOWN_ENABLE \
    SIMPLER_HBG_HOST_PHASE_RECORDS_ENABLE
  cluster_width=''
  if [[ -n "$cluster_width" ]]; then export SIMPLER_A6_BLOCK_DIM="$cluster_width"; fi
  profile_options=()
  device=${TASK_DEVICE:?请设置已分配的 960 逻辑卡号}
  profile_out=$(mktemp -d "$run_root/measure-XXXXXXXX")
  for level in 0 1 2; do
    out="$profile_out/L$level"
    rank="$out/rank0"
    mkdir -p "$rank/ascend"
    if ! ASCEND_PROCESS_LOG_PATH="$rank/ascend" "$replay/host/native-runner" \
      "$replay/bundle" "$runtime" "$device" 0 "$out/rootinfo" "$rank" "$level" 1 10 \
      --runtime=host_build_graph > "$rank/console.log" 2>&1; then
      tail -n 45 "$rank/console.log"
      exit 1
    fi
    trace_options=()
    if [[ "$level" == 2 ]]; then trace_options=(--trace "$profile_out/swa-a6-L2.json.xz"); fi
    PYTHONPATH=.:python python "$case_dir/performance.py" "$out" --platform a6 --level "$level" \
      --json "$out/metrics.json" "${profile_options[@]}" "${trace_options[@]}" | tee "$out/summary.log"
  done
  printf '输出目录为 %s\n' "$profile_out"
)
```

拿到 `swa-a6-L2.json.xz` 后用 `xz -dc` 解压，再在 Perfetto 打开 JSON。`rank0/run0/` 是预热，`run1/` 到 `run10/` 是正式轮。`metrics.json` 留下逐轮指标，导出器取 Device wall 最接近正式轮中位数的一轮生成泳道。若某一轮失败，保留对应 `console.log` 和设备日志。待整组正式轮成功、参考校验及覆盖检查均通过后，才能用导出器生成完整的代表轮泳道。[导出器的轮次与校验](../../tests/fdwic/a6_dsv41_scheduler/performance.py)

### L0 到 L4 怎样选

| HBG 采集等级 | 记录什么 | 什么时候开 |
| --- | --- | --- |
| L0 | 关闭芯片泳道打点，保留结果和计时 | 先做功能验收，用同口径计时比较优化收益 |
| L1 | AICore 的每次业务核执行时间 | 看哪种 kernel 最长、某个 task 的分片是否拖尾 |
| L2 | 每 task 调度阶段与 AICPU 生命周期 | 看领活到开算的间隙、C/V 合作、计算前的握手和计算后的退出 |
| L3 | 更细的调度阶段、无任务时的循环区间 | L2 指向调度器内部后，继续查看相关阶段 |
| L4 | Host 编排、绑定细节和驻留调度协议数据 | 查 Host 建图、参数绑定或复杂协议问题 |

采集等级越细，打点所需的构建开关与运行开销也要单独确认。归档里的 950 纯主线 005，同图 L0 核窗口为 156.784 µs，L2 为 167.483 µs。性能结论用 L0，L1/L2 用来归因。上述 005 导出脚本接受等级 0～3，其中 `--trace` 用于 L2/L3。HBG 的 L4 是通用诊断等级，按运行时诊断文档启用编排及协议记录并使用对应工具读取。[HBG 等级定义与构建开关](../../src/a5/runtime/host_build_graph/docs/profiling_levels.md) · [005 实际采集代价](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/README.zh-CN.md)

1. 看首个业务核到最后一个业务核的 **AICore wall**。它包含业务核之间的空档。**Device wall** 还覆盖设备侧前后阶段，区分两种口径有助于判断慢在业务图内还是启动退出。
2. 打开 `Worker View`，按 `source-task-map.txt` 找同一个 task。比较 C/V 核条带有多长、每次执行是否差不多、末尾是否有第二批分片。有些核同时算，有些核在等依赖，读并行的总时间时看时间区间的覆盖与末端，别直接把所有核时长相加。
3. 若业务核之间有空档，把下游任务与它的所有前驱对齐。上游尚未完成时查依赖链。上游已完成时再对照调度阶段，看依赖检查、MIX 配对、同步启动或执行槽是否限制了进度。若时间集中在业务核之前或之后，展开 `AICPU Lifecycle`。
4. 限核实测记录 54 或 8 核组、实际被发现的 C/V 数，以及计划的核调用数。保持输入、计划和采集等级一致，才能把差异归因到并发资源或分片配置。改了分片算法时另建一组对照并重新校验输出。[泳道导出和分析命令](swa-a5-to-a6-runbook.md#采集泳道并导出图)

### 从一个慢现象设计一组对照

| 泳道现象 | 先用什么证据判断 | 一次实验改什么 |
| --- | --- | --- |
| 算子尾部只有少量 V 核在运行 | 查该 task 的 block 数、每个 block 的时长和末尾一批的分布 | 若是固定列/行切分的尾批，设计覆盖相同数据的均匀分片，重新校验输出 |
| 只有一条依赖链在前进，其他核大段空着 | 对齐所有前驱的完成时间，找最长一条链 | 优先缩短链上耗时最大的任务，或按实际数据依赖调整可重叠的部分 |
| 前驱已完成，后继仍迟迟未开算 | 检查 L2 的认领、入口许可、MIX C/V 配对和 `sync_start` | 固定 kernel 与 plan，只换 runtime，比较 L2 等待区间和 L0 总时间 |
| 同一个核函数在 A6 上单次时长变长 | 看该 block 是否承担了更多 token、行或列，再看 kernel 时间 | 固定工作量做可比对照，检查 UB 使用、搬运对齐和核内流水 |
| L0 的 AICore wall 接近，Device wall 差很多 | 展开 L2 `AICPU Lifecycle`，确认时间集中在握手、bootstrap 还是退出 | 固定业务图，做运行时前后对照，同时保留首核前和末核后的设备证据 |

004 是一个完整例子。旧图的 HC post 在 960 有 64 个 V block，54 个 V 核跑完首批后仍需一小批。把分片重新划为 54 个，并调整每个 block 内的工作与数据复用后，L3 的任务跨度从 `56.147 µs` 缩到 `18.052 µs`。旧图还将独立的 O-B 投影扩大到 54 个切片。组合配置在同卡 L0 从 `316.570 µs` 降到 `290.068 µs`，30 个参考缓冲区校验通过。005 的 O-B 与 mHC post 已经融合，重新从当前任务图和实际泳道决定改哪一项。[004 对照和逐任务分析](../../tests/fdwic/a6_dsv41_scheduler/results/004-a6-swa-output-tiles/README.zh-CN.md)

## 10. 接手时的学习路线

| 顺序 | 动手练习 | 完成标志 |
| --- | --- | --- |
| 先跑离线 | 用 `test_fixture.py` 验证快照，打开归档 950 的 L2 | 能说清一个 task、一个 block 和一次核调用的区别 |
| 读一条链 | 从回放 `t4` 找到源 `t12`、再找到 `qkv_quant.cpp`，顺着依赖找其上游和后继 | 能从日志定位到代码和对应的张量 |
| 跑一次单卡 | 先用 950 已归档方案做参考，再在 960 跑默认 005 | 留下环境、命令、版本、产物指纹、校验或具体失败点 |
| 验证 960 | 超时先区分握手、业务执行和完成记账。跑过后记录输出校验 | 能用同一轮证据说明卡在哪里，或证明整层跑通 |
| 做限核和性能 | 按核组额度复测 L0，再用 L1/L2 找变化出在哪个 task 或调度阶段 | 性能数据有明确的图、分片、核组数、样本和计时边界 |

最后把一次实验的结论写到能被别人复查。记录提交和工作区状态、芯片及 CANN 版本、实际发现的 C/V 数、输入和计划指纹、runner 与运行库指纹、task/block/worker、校验结果，以及 L0/L1/L2 的采集配置。对失败实验，写到已观察到的阶段，例如 `005 five-block，A6 默认宽度，run0，t4 block8 owner62，剩 1 次完成，探针的同轮正常 block 1 已有三列标记`。对成功实验，附上 `result.json` 与对应轮次的性能指标。三端更多细节可按当前问题查原始记录。[HBG 交互图](../../tests/fdwic/a6_dsv41_scheduler/doc/hbg-scheduler-guide.zh-CN.html) · [960 平台适配记录](../../tests/fdwic/a6_dsv41_scheduler/doc/a6-migration.zh-CN.md) · [操作手册](swa-a5-to-a6-runbook.md)
