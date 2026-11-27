# 005 · 黄区 A6 任务单：定位 qkv_quant 在 worker62 少的一票

**本轮先跑一次带三个调度器标记的 5-block L2，回传同轮 worker62 和正常 worker 的记录。** 上一轮无标记包已验证 `platform=a6, t0_blocks=5, tasks=15, executions=645`。第一轮 t0 完成，随后回放 t4 `qkv_quant` 的 54 个 block 还差 1 个。缺的是 `block=8 owner=62`，prepared cell 为 `CLAIMED`。整层没走到 25 个输出校验，也没有 result.json、L2 泳道或 L0 数据。

| 已跑的对照 | 板端结果 |
| ---------- | -------- |
| 005，20-block t0，原版／寄存器归约版 | 每版 1 轮，均在 t0 block 2、worker62 缺 1 票 |
| 005，5-block t0，无标记 | t0 通过，t4 block 8、worker62 缺 1 票 |
| 临时修改 `SchedulerWorkerContext` 的标记版 | 在 t0 读到三个 0；未复现 t4 block 8，也缺少同轮正常 worker 的标记对照 |
| 004 历史泳道 | worker62 成功执行过 qkv_quant block 18；004 的 t0 没有分到 worker62 |

这次复用 5-block 业务计划和核实现。每个被跟踪的执行实例都有独占的 128 字节 GM 槽，位于调度器状态区，保留原 `SchedulerWorkerContext` 布局。每个槽分开保留调用前、调用返回后、成功提交完成贡献后三个值。AICore 用旁路写和 DDR 屏障发布，AICPU 失效缓存后按同一轮的 prepared call 显示任务、block 和实际 owner。目标 worker 上的普通纯 V 执行，以及其他 worker 上同类任务的 block 0、1 都有标记。[三个打点的位置](../../../../src/a5/runtime/host_build_graph/aicore/resident_scheduler_impl.h) · [完成贡献](../../../../src/a5/runtime/host_build_graph/runtime/scheduler/scheduler_completion.h) · [快照读回](../../../../src/a5/runtime/host_build_graph/aicpu/aicore_scheduler_error.h)

## 组包

在仓库根目录打开 Bash，加载本机 A6 CANN 和仓库 venv。下列代码块在同一 shell 执行。子进程如果报 `_task_interface was built from` 其他提交，在当前 venv 执行 `python -m pip install --no-build-isolation -e .` 后重新组包。

```bash
source .venv/bin/activate
set -eo pipefail
export PYTHONNOUSERSITE=1
case_dir=tests/fdwic/a6_dsv41_scheduler
mkdir -p "$case_dir/build"
work_dir=$(mktemp -d "$case_dir/build/005-worker62-XXXXXXXX")
replay="$work_dir/replay"
runtime=build/lib/a6/onboard
echo "$work_dir"
git rev-parse HEAD > "$work_dir/commit.txt"
python simpler_setup/build_runtimes.py --platforms a6 --runtime host_build_graph \
  --profiling-dfx 1 --profiling-orch 0 --profiling-sched 0 --profiling-tensormap 0
python -I "$case_dir/prepare.py" build --platform a6 --five-block-t0 \
  --pto-isa build/pto-isa --build-dir "$replay"
python - "$replay/build.json" <<'PY'
import json, sys
from pathlib import Path
build = json.loads(Path(sys.argv[1]).read_text())
assert (build["platform"], build["t0_blocks"], build["tasks"], build["executions"]) == ("a6", 5, 15, 645)
print("plan", build["plan_sha256"], "callable", build["callable_sha256"])
PY
```

## 本轮上板与回传

使用同一张已分配的 A6 卡，保持之前的 L2、1 轮预热、10 轮正式配置。环境变量只传给这一次 runner。若首轮超时，仍继续下面的日志提取。

```bash
device=${TASK_DEVICE:?请先设置已分配的 A6 逻辑设备号}
unset SIMPLER_HBG_AICPU_DETAIL_ENABLE SIMPLER_HBG_BIND_BREAKDOWN_ENABLE SIMPLER_HBG_HOST_PHASE_RECORDS_ENABLE
unset SIMPLER_HBG_A6_PROBE_WORKER
out="$work_dir/probe-L2"
rank="$out/rank0"
mkdir -p "$rank/ascend"
sha256sum "$replay/host/native-runner" "$replay/bundle/callable.bin" "$replay/bundle/plan-rank0.bin" \
  "$runtime/host_build_graph/"{libhost_runtime.so,libaicpu_kernel.so,aicore_kernel.o} \
  "$runtime/../dispatcher/libsimpler_aicpu_dispatcher.so" > "$out/sha256.txt"
rc=0
SIMPLER_HBG_A6_PROBE_WORKER=62 ASCEND_GLOBAL_LOG_LEVEL=2 ASCEND_PROCESS_LOG_PATH="$(realpath "$rank/ascend")" \
  "$replay/host/native-runner" "$replay/bundle" "$runtime" "$device" 0 "$out/rootinfo" \
  "$rank" 2 1 10 --runtime=host_build_graph > "$rank/console.log" 2>&1 || rc=$?
echo "$rc" | tee "$out/runner-exit.txt"
grep -RhE 'A6 execution probe|unfinished task=|prepared cell|timeout site=' "$rank" > "$out/probe.log" || true
cat "$out/probe.log"
```

回传 `commit.txt`、卡号与 CANN 版本、`replay/build.json`、`sha256.txt`、`runner-exit.txt`、`probe.log` 和原始 console/device 日志。日志应能看到 Host 的 `A6 execution probe enabled worker=62 cells=645` 和 AICPU 的 `A6 execution probe snapshot`。看同一 `epoch` 的 t4 block 8 原始行，同时找 t4 block 0 或 1、且 `worker!=62` 的行。正常 block 三列都等于它自己的 `worker+1`；worker62 的有效值是 63。若这次先停在 t0，就回传实际 t0 的目标行和对照行，注明 t4 是否到达。

| 目标行的 pre / post / complete | 有同轮正常对照时的判读 |
| ------------------------------ | ---------------------- |
| 0 / 0 / 0 | 已认领，但没有看到调用前标记；查从认领、入口许可到调用前标记发布的路径 |
| 63 / 0 / 0 | 最后可见位置是调用前。检查业务核、`execute_task()` 返回前自带的 store barrier，以及返回后标记的发布 |
| 63 / 63 / 0 | `execute_task()` 已返回；查返回后到完成贡献成功发布标记之间的路径 |
| 63 / 63 / 63 | 该 block 已成功贡献；核对同轮其余 block、任务余数和最后完成者的退休状态 |

缺启用行、缺目标行、正常对照也全零、数值与 owner 不符或标记顺序矛盾时，先核对运行库指纹、日志级别和原始快照。若带标记运行通过，回传结果校验及三点齐全的目标行，并注明带标记时未复现。以上诊断轮只用于划分故障区间。

## 故障修复后采无标记 L2 与 L0

在已分配的 A6 单卡会话设置 `TASK_DEVICE` 为逻辑设备号。先采 L2 并导出泳道，再采同一张卡的 L0 作为开销基准。两组共用同一 bundle、runner 和运行库，各预热 1 轮、正式 10 轮；两组都核验整层输出。A6 性能栏只填无标记且完成 25 个输出校验的运行。

```bash
device=${TASK_DEVICE:?请先设置已分配的 A6 逻辑设备号}
unset SIMPLER_HBG_AICPU_DETAIL_ENABLE SIMPLER_HBG_BIND_BREAKDOWN_ENABLE SIMPLER_HBG_HOST_PHASE_RECORDS_ENABLE
unset SIMPLER_HBG_A6_PROBE_WORKER
for level in 2 0; do
  out="$work_dir/L$level"
  rank="$out/rank0"
  mkdir -p "$rank/ascend"
  if ! ASCEND_PROCESS_LOG_PATH="$(realpath "$rank/ascend")" "$replay/host/native-runner" \
       "$replay/bundle" "$runtime" "$device" 0 "$out/rootinfo" "$rank" "$level" 1 10 \
       --runtime=host_build_graph > "$rank/console.log" 2>&1; then
    tail -n 30 "$rank/console.log" >&2
    exit 1
  fi
  extra=()
  if [[ $level == 2 ]]; then extra+=(--trace "$work_dir/swa-a6-hbg-t0-5blocks-L2.json.xz"); fi
  python "$case_dir/performance.py" "$out" --platform a6 --five-block-t0 --level "$level" \
    --json "$out/metrics.json" "${extra[@]}" | tee "$out/summary.log"
done
```

导出器检查数值验证、十轮 L2 的调度打点、逐 task/block/核角色的执行覆盖，再取 Device wall 最接近十轮中位数的一轮，导出一张 `.json.xz`。如果已确认 AICPU 与 AICore 使用同一纪元的 1 GHz 设备计数器，可在上述分析命令追加 `--shared-device-clock`，同时显示设备计算前后时间。核窗口和全卡计算空隙可直接从 AICore 时钟计算。

## 和 A5 对照

十轮均值，耗时单位 µs。核窗口从首个业务核开始到末个业务核结束。L2 核窗口增幅按 `(L2.core / L0.core − 1) × 100%` 计算。全卡计算空隙是核窗口内所有核均未执行业务计算的时间。Device wall 还包括启动和退出，单独回填。[A5 测量口径与原始表格](../results/005-main-swa/README.zh-CN.md#l2-泳道与采集开销)

| 配置 | L0 核窗口 | L2 核窗口 | L2 核窗口增幅 | L2 全卡计算空隙 | L0 Device wall | L2 Device wall |
| ---- | --------: | --------: | ------------: | --------------: | -------------: | -------------: |
| A5 纯主线 | 156.784 | 167.483 | 6.82% | 15.924 | 240.316 | 628.106 |
| A5 迁移版 | 156.190 | 168.339 | 7.78% | 15.121 | 243.419 | 621.586 |
| A6 诊断，t0=5 | | | | | | |

从两组指标读取 A6 回填行，输出顺序与表头一致。

```bash
python - "$work_dir" <<'PYMETRICS'
import json, sys
from pathlib import Path
root = Path(sys.argv[1])
l0, l2 = (json.loads((root / level / "metrics.json").read_text())["means"] for level in ("L0", "L2"))
print(f"| A6 诊断，t0=5 | {l0['core']:.3f} | {l2['core']:.3f} | {(l2['core']/l0['core']-1)*100:.2f}% | "
      f"{l2['idle_all_cores']:.3f} | {l0['device']:.3f} | {l2['device']:.3f} |")
PYMETRICS
```

用 Perfetto 打开两张代表泳道。先在 **Worker View** 看同一源任务的首末 block 跨度、单个 C/V 核体时长及空档，再在 **AICore Schedule (L2)** 检查同一物理 lane 上的领取与绑定（Claim and bind）、前驱就绪和完成交接。A6 t0 的单个 block 承担 A5 的四倍行数，A6 MIX 每组 1C1V，A5 每组 1C2V。解释整层差异时同时列出这些分片和核数差异。[A5 纯主线 run2 泳道](../results/005-main-swa/swa-a5-main-hbg-L2.json.xz)

黄区回传本轮提交、板型与逻辑卡号、CANN 版本、`replay/build.json`、两组 `rank0/result.json` 和 `metrics.json`、L2 代表轮编号及上述一份泳道。诊断数据使用 **A6 t0=5** 标签，005 默认 20-block 的验收另行记录。
