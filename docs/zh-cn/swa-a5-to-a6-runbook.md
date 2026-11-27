# SWA 从昇腾 950 到 960 的复现与排查手册

## 迁移范围

迁移对象是 DeepSeek V4.1 Flash 第 0 层的 SWA（滑动窗口注意力）子图。`dsv41_scheduler` 提供 950（A5）的七组调度基准、模型算子和生产回放工具。`a6_dsv41_scheduler` 从中取出 `swa`，保存输入和参考输出，为 950 和 960（A6）各自组装单卡回放包。SWA 是一段包含多项计算的子图，涉及量化、投影、注意力和输出融合。005 版本包含 15 个计算任务、19 个注册核入口。950 的七组基准可对比 HBG 和 Percounter，本文的跨芯片回放统一用 HBG，960 的用例入口固定使用 HBG。 [基准说明](../../tests/fdwic/dsv41_scheduler/README.md) · [单卡用例说明](../../tests/fdwic/a6_dsv41_scheduler/README.zh-CN.md)

| 归档版本 | 950（A5，Ascend950DT_9581） | 960（A6，Ascend960DT_966B7） |
| --- | --- | --- |
| 004 旧图 | 可参考该阶段同口径归档 | 16 个计算任务，616 次核调用，30 份输出通过校验，L0 核窗口 **290.068 µs** |
| 005 新图 | 32 组 `1C2V`，632 次核调用，25 份输出通过校验。纯主线与迁移版同卡 L0 分别为 **156.784 µs** 和 **156.190 µs** | 54 组 `1C1V`，默认 660 次核调用。五块诊断计划为 645 次，已通过首个任务，随后在 `qkv_quant` 卡住，整层校验和可用的 L0/L2 结果仍待完成 |

`C` 指矩阵核，`V` 指向量核。一个逻辑任务可以分成多个 block，一个 MIX block 可由 C/V 协同执行。核调用次数按各任务的 block 数乘有效核角色数汇总。004 与 005 的任务图和输出覆盖不同，各自在对应阶段内做性能对照。本文按分支 `a6-migrate-case` 的 `e56ed1cea` 和仓库归档编写。 [004 同卡报告](../../tests/fdwic/a6_dsv41_scheduler/results/004-a6-swa-output-tiles/README.zh-CN.md) · [005 结果](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/README.zh-CN.md) · [960 拓扑证据](../../tests/fdwic/a6_dsv41_scheduler/doc/a6-evidence-2026-11-17)

## 构建并运行单卡 SWA

从 `simpler` 仓库根目录打开 Bash。准备匹配目标芯片的 CANN 和工具链、CMake、Ninja、C++、项目 `.venv` 以及 `build/pto-isa`，PTO-ISA 版本按当前 checkout 的 `pto_isa.pin`。下面的 CANN 配置路径按本机安装位置设置。编译和组包可在无卡环境完成，回放需要目标平台的一张已分配 NPU。当前主仓的 960 验收使用随仓快照重组 callable。950 历史结果对应原迁移版本，当前主仓复测 950 需要兼容新版 callable 的快照。 [构建指南](../getting-started.md) · [960 8C8V 验收](../../tests/fdwic/a6_dsv41_scheduler/doc/usage.zh-CN.md#960-8c8v-单卡验收)

### 先核对夹具并组包

以下命令块共用同一个 Bash 会话。在 950 环境设 `platform=a5`，在 960 环境设 `platform=a6`。`prepare.py build` 默认读取仓库里的 `fixtures/swa.tar.xz`。它核对固定输入和参考输出，编译目标核，并将 callable 与适配后的计划一同打包。 [组包实现](../../tests/fdwic/a6_dsv41_scheduler/prepare.py) · [夹具清单](../../tests/fdwic/a6_dsv41_scheduler/fixtures/fixture.json)

```bash
source /usr/local/Ascend/cann/set_env.sh
source .venv/bin/activate
export PYTHONNOUSERSITE=1
suite=tests/fdwic/dsv41_scheduler
case_dir=tests/fdwic/a6_dsv41_scheduler
platform=a6
mkdir -p build outputs
replay=$(mktemp -d "$PWD/build/swa-005-$platform-XXXXXXXX")
run_root=$(mktemp -d "$PWD/outputs/swa-005-$platform-XXXXXXXX")
runtime="$PWD/build/lib/$platform/onboard"

python -I "$case_dir/test_fixture.py"
PYTHONPATH=.:python python "$case_dir/test_performance.py"
python simpler_setup/build_runtimes.py --platforms "$platform" --runtime host_build_graph \
  --profiling-dfx 1 --profiling-orch 0 --profiling-sched 0 --profiling-tensormap 0
python -I "$case_dir/prepare.py" build --platform "$platform" --pto-isa build/pto-isa \
  --build-dir "$replay"
python -m json.tool "$replay/build.json"
```

`build.json` 记录平台、任务数、核调用次数和产物 SHA-256。保留它和 `git rev-parse HEAD` 的输出。只改调度代码时，可在核对 ABI 兼容后沿用回放包并重编 HBG。修改算子时重编 callable。若图、参数布局或边界数据变化，重新核对计划、输入和参考，必要时在 950 用 `production/prepare.py --case swa` 从双卡原始 forward 刷新快照。 [刷新快照步骤](../../tests/fdwic/a6_dsv41_scheduler/doc/usage.zh-CN.md#从原始-forward-刷新单卡快照)

### 跑一次功能验收

在 950 上，`run.py` 可通过 `task-submit` 自动分配一张卡。下面显式选择 HBG，跑一轮预热和一轮正式回放。 [单卡执行入口](../../tests/fdwic/a6_dsv41_scheduler/run.py)

```bash
python -I "$case_dir/run.py" --build-dir "$replay" --runtime-lib "$runtime" \
  --runtime host_build_graph --warmup 1 --rounds 1 --output "$run_root/smoke"
```

在 960 上，在站点分配的单卡会话执行以下命令。`TASK_DEVICE` 填实际获配的逻辑卡号。默认零预热、一次执行，适合先定位首轮故障。 [960 运行步骤](../../tests/fdwic/a6_dsv41_scheduler/doc/usage.zh-CN.md#单卡运行)

```bash
device=${TASK_DEVICE:?请先设置已分配的 960 逻辑设备号}
python -I "$case_dir/run.py" --build-dir "$replay" --runtime-lib "$runtime" \
  --device "$device" --output "$run_root/smoke"
```

输出目录中的 `console.log` 记录启动、校验和异常。正常结束时检查 `rank0/result.json` 中的 `snapshot_inputs` 与 `validated_against_fused_prefix`。950 包装脚本还会在 `host_build_graph/` 下分目录保存结果。每次使用新的输出目录，保留发生故障那轮的日志。 [运行日志与校验入口](../../tests/fdwic/a6_dsv41_scheduler/run.py)

### 在 960 上限制为 8 个核组

A6 的 `54` 是 `1C1V` 核组数。`run.py --8c8v` 为这次回放设置 `SIMPLER_A6_BLOCK_DIM=8`，启动 8 个 C 核和 8 个 V 核，共 16 个 AICore worker。如果额度是 C 核和 V 核加起来只能用 8 个，直接设置 `SIMPLER_A6_BLOCK_DIM=4` 运行。物理核编号由 CANN 分配。

加载 A6 CANN 环境并重编 A6 HBG 运行库。可沿用已组好的 005 A6 回放包。下面的命令沿用前文设置的 `case_dir`、`replay`、`runtime` 和 `run_root`。

```bash
python simpler_setup/build_runtimes.py --platforms a6 --runtime host_build_graph \
  --profiling-dfx 1 --profiling-orch 0 --profiling-sched 0 --profiling-tensormap 0
python -I "$case_dir/run.py" --8c8v --build-dir "$replay" --runtime-lib "$runtime" \
  --device "${TASK_DEVICE:?请先设置已分配的 960 逻辑设备号}" --output "$run_root/smoke-8groups"
```

在 Host 日志查找 `block_dim resolved to 8`，在 AICPU 日志查找 `Core discovery complete: 8 AIC, 8 AIV`。运行成功后检查 `smoke-8groups/rank0/result.json` 的数值校验。采 L1/L2 时，在 `native-runner` 命令前设置同一个环境变量，记录每轮的核组数并按前文口径对比。

启动核组数控制同时驻留的 worker 数，任务的 `block_num` 控制计算分片数。005 夹具里的 15 个计算任务均为 `sync_start=0`。例如 sparse attention 的源码任务 `t22` 仍有 48 个 `1C1V` 计算分片，HBG 在 8 个核组上分批调度，默认 005 仍应累计 660 次核调用。如果后续换成包含同步启动任务的回放包，HBG 会检查同步 cohort 能否同时驻留。

## 采集泳道并导出图

### 先打开仓库内的 950 示例泳道

归档提供 005 的 950 纯主线 HBG 代表轮，解压后用 Perfetto 的 **Open trace file** 加载 `swa-a5-archived-L2.json`。横轴是时间，`Worker View` 的条带表示各物理核上的业务核，`AICore Schedule (L2)` 显示调度活动，`AICPU Lifecycle` 显示启动、握手和退出。 [005 泳道说明](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/README.zh-CN.md#l2-泳道与采集开销) · [芯片泳道工具文档](../dfx/chip-swimlane-profiling.md)

```bash
mkdir -p outputs
xz -dc tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/swa-a5-main-hbg-L2.json.xz \
  > outputs/swa-a5-archived-L2.json
```

### 在目标设备采集自己的 L0/L1/L2

L0 用来比较性能，L1 看每次核调用及其耗时，L2 看业务核和调度活动的关系。正式对照各预热 1 轮，测 10 轮，保持输入、核二进制、运行库和卡号一致。在 950 上，整组采集放在同一次 `task-submit` 单卡分配中，也可以复用下文的 `collect-pair.sh`。960 的 `run.py` 功能验收固定用 L0，采 L1/L2 时使用下面的原生 runner。历史 `005` 在 960 的失败轮会留下日志，泳道导出器需要完整运行和通过校验的记录。 [960 采集说明](../../tests/fdwic/a6_dsv41_scheduler/doc/a6-environment.zh-CN.md#故障修复后采无标记-l2-与-l0)

```bash
(
  set -euo pipefail
  unset SIMPLER_HBG_A6_PROBE_WORKER
  unset SIMPLER_HBG_AICPU_DETAIL_ENABLE SIMPLER_HBG_BIND_BREAKDOWN_ENABLE
  unset SIMPLER_HBG_HOST_PHASE_RECORDS_ENABLE
  device=${TASK_DEVICE:?请在分配了单卡的会话中采集}
  for level in 0 1 2; do
    out="$run_root/L$level"
    if [[ "$platform" == a5 ]]; then
      DSV41_RUNNER="$replay/host/native-runner" DSV41_PYTHON="$(command -v python)" \
        bash "$suite/run.sh" "$replay/bundle" "$runtime" "$out" "$level" 1 10 \
        --runtime=host_build_graph
    else
      rank="$out/rank0"
      mkdir -p "$rank/ascend"
      ASCEND_PROCESS_LOG_PATH="$rank/ascend" "$replay/host/native-runner" \
        "$replay/bundle" "$runtime" "$device" 0 "$out/rootinfo" "$rank" "$level" 1 10 \
        --runtime=host_build_graph > "$rank/console.log" 2>&1 || {
          tail -n 30 "$rank/console.log"
          exit 1
        }
    fi
    trace_args=()
    if [[ "$level" == 2 ]]; then
      trace_args+=(--trace "$run_root/swa-$platform-L2.json.xz")
    fi
    python "$case_dir/performance.py" "$out" --platform "$platform" --level "$level" \
      --json "$out/metrics.json" "${trace_args[@]}"
  done
)
```

脚本按 Device wall 选取最接近中位数的一轮导图。每轮原始记录在 `L2/rank0/runN/chip_swimlane_records.json`，逐轮指标和按任务统计在 `metrics.json`。解压新生成的 `swa-<platform>-L2.json.xz` 后即可打开。只有确认 AICPU 和 AICore 使用同一设备计数器纪元时，才追加 `--shared-device-clock` 计算首核前、末核后的细分。五块诊断包需要为 `performance.py` 另加 `--five-block-t0`，使覆盖校验对应 645 次核调用。950 的主线与迁移版同卡对照可直接使用归档的 `collect-pair.sh`。 [导出器源码](../../tests/fdwic/a6_dsv41_scheduler/performance.py) · [950 同卡脚本](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/collect-pair.sh)

## 从泳道定位性能瓶颈

1. **先看 L0 的计时边界。** `AICore wall` 是首个业务核开始到最后一个业务核结束的区间，包含中间的空档。`Device wall` 还包括设备侧计算前后阶段。005 的 950 纯主线在 L0 的两个窗口分别是 156.784 和 240.316 µs，开启 L2 后分别变为 167.483 和 628.106 µs。对优化的性能结论记录 L0，阶段归因看带打点记录。 [L2 采集开销数据](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/README.zh-CN.md#l2-泳道与采集开销)
2. **再看 `Worker View` 的分片分布。** 选同一个源 task，核对 block 数、C/V 角色、首个 block 到最后一个 block 的跨度，以及是否有第二批 block 拖尾。用 `source-task-map.txt` 对照源任务号与回放任务号。多核区间求并集，可以看出有没有所有核都空闲的时间。若只有部分核空闲，再核对分片、任务依赖和 MIX 同步启动条件。 [SWA 任务表](../../tests/fdwic/dsv41_scheduler/workloads/pypto_lib_latest/swa/tasks.tsv) · [005 对照](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/README.zh-CN.md)
3. **用 L2 对齐领取、交接和开算。** 前驱已经完成、后继很久才开算时，核对其余前驱、入口许可以及 C/V 同步等待。业务条带自身很长时，从每 block 时长和核内同步找原因。若耗时集中在首核之前或末核之后，沿 `AICPU Lifecycle` 看握手、bootstrap、退出等待以及泳道汇总。需要看单个核内部的搬运与计算流水线时，参考仓库的 Core swimlane 工具说明，并按目标环境验证工具支持。 [芯片泳道](../dfx/chip-swimlane-profiling.md) · [核内泳道](../dfx/core-swimlane-profiling.md)
4. **保留依赖和资源约束，再估算调度空间。** `production/sync_bound.py` 使用同一回放包的 L1 各核耗时，保留 DAG、C/V 容量、MIX 和 `sync_start`，估算零调度开销的条件下界。报告写明求解状态、运行版本、卡号、样本数、输出校验和 L0 距下界比例。 [模型与命令](../../tests/fdwic/dsv41_scheduler/BOUND.md)

在 950 上有完整的 HBG L1 记录后，可以在 `.venv` 中运行以下命令。`summary.json` 保存逐轮求解状态和已证下界。L0 距下界的比例按 `L0 核窗口 ÷ 下界 − 1` 计算。 [下界解读](../../tests/fdwic/dsv41_scheduler/BOUND.md#interpret-and-present)

```bash
python -m pip install -r "$suite/production/requirements-bound.txt"
PYTHONPATH=.:python python "$suite/production/sync_bound.py" \
  "$replay/bundle" "$run_root/L1/rank0" "$run_root/sync-bound" --time-limit 30
```

004 的同卡实验展示了这套方法。原 HC post 有 64 个 block，960 只有 54 个 V 核，泳道上出现尾部第二批。把工作重新划成 54 个 block，并在每个 block 内复用输入和系数后，HC post 的 L3 任务跨度从 56.147 降到 18.052 µs。另将旧图独立的 O-B 投影从 32 个切片扩展到 54 个，让更多 C 核并行。组合配置在同卡 L0 从 **316.570 降到 290.068 µs**，30 份输出全部通过。005 已经融合 O-B 和 mHC post，按 005 的五项分片表做新的对照。 [004 性能归因](../../tests/fdwic/a6_dsv41_scheduler/results/004-a6-swa-output-tiles/README.zh-CN.md#哪个任务带来收益) · [005 分片表](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/README.zh-CN.md#a6-改动与验收边界)

## 排查功能和精度错误

### 启动失败或执行超时

| 现象 | 排查和处理 | 005 已记录的结论 |
| --- | --- | --- |
| 找不到运行库，或加载时报二进制版本不匹配 | 核对板型、CANN、目标平台、runner 和运行库的 SHA-256，按目标重新构建 Host、AICPU、AICore 和 dispatcher | 960 产物在 `build/lib/a6/onboard` 及相邻 `dispatcher/`，源码复用 A5 HBG |
| `271`，完成路径写零地址 | 检查 Host 发布的 CntNotify 映射和运行时完成路径。A6 在没有映射时走 GM 完成状态 | 修复后重新组包，已进入业务执行且复测未再报 `271` |
| `331`，首个 AIV 核报 VF 配置非法 | 对照目标编译产物，使用 A6 C++ `hc_collapse_norm`，保持 plan、输入、参考及其余核相同 | 原 VF 路径故障与之后的超时分别记录。替换后两个无标记的 20-block 变体仍在 `worker62` 少一次完成 |
| `site 95`，`remaining=1` | 从 `unfinished task` 读 task、block、owner 和 prepared cell 状态。用同轮正常 block 作对照，查调用进入、返回和完成登记三个位置 | 五块计划首个 `t0` 通过，随后回放 `t4`（源 `t12`）的 `qkv_quant` 在 `worker62` 缺 block 8，停在 `CLAIMED` |

需要复现最后一行时，用 `prepare.py build --platform a6 --five-block-t0` 生成新的 645 次核调用诊断包，记录其 SHA-256。按 960 任务单只对诊断轮设置 `SIMPLER_HBG_A6_PROBE_WORKER=62`，保存 `console.log`、设备日志和 `probe.log`。探针使用独立 GM 槽，以同轮同类正常 block 的标记作为可见性对照。对 `worker62`，对应标记值是 `63`。 [271、331 与超时记录](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/README.zh-CN.md#a6-完成计数故障-271) · [三点读回完整命令](../../tests/fdwic/a6_dsv41_scheduler/doc/a6-environment.zh-CN.md#本轮上板与回传)

| `pre / post / complete` | 同轮正常对照成立时的排查方向 |
| --- | --- |
| `0 / 0 / 0` | 检查认领之后、进入调用之前的许可与打点发布 |
| `63 / 0 / 0` | 检查业务核、返回前屏障及返回标记的发布 |
| `63 / 63 / 0` | 检查调用返回到完成贡献发布之间的路径 |
| `63 / 63 / 63` | 该 block 已登记，继续检查其余 block、任务余数和最后完成者退出 |

### 正常返回但结果不一致

1. 找 `console.log` 中的 buffer 编号与 `validation-failure-buffer-<N>.bin`，对照同一回放包的 `reference/<N>.bin`。runner 对可写 Device buffer 做逐字节比较。若参考文件只有一个字节，它表示该字节应填满整个 buffer，比较前按这个规则解读。 [原生校验实现](../../tests/fdwic/dsv41_scheduler/production/runner.cpp)
2. 按 buffer 编号查 `rank0.txt` 和计划记录中的形状、步长、偏移及读写者。结合 `source-task-map.txt` 找到产生首个异常输出的任务，再检查尾块、padding、列切分覆盖、MIX 的 C/V 分工以及同步。用同一固定快照只改一个核或一处分片，比较 callable 分段和输出。 [计划转换与覆盖检查](../../tests/fdwic/a6_dsv41_scheduler/prepare_plan.py)
3. 诊断标记使用独立空间。005 的早期核内 marker 曾覆盖 premix 的第 75–79 行，后续用无 marker 以及独立 GM 槽对照。修正后用无标记构建重新跑完 25 份参考校验，再用同一运行库采 L0/L2。005 的超时轮尚未进入输出校验，归档暂无该版本的 960 精度结论。 [005 对照记录](../../tests/fdwic/a6_dsv41_scheduler/results/005-main-swa/README.zh-CN.md#a6-的-t0-向量指令故障-331)
