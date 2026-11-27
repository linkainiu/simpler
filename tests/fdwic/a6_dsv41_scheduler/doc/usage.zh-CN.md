# SWA 005 的构建与运行

005 对应主线 `48fd8fef3` 的 PyPTO-lib 原生 SWA。A5 的测量对照使用同一份单卡快照，纯主线与迁移版分别加载自己的 HBG 运行库。[005 结果和复测入口](../results/005-main-swa/README.zh-CN.md)

## 960 8C8V 单卡验收

在主仓根目录加载完整的 960 CANN SDK。下面用随仓 005 快照编译 19 个业务核、重组当前 callable、运行一轮单卡 HBG SWA。`--device` 填站点分配的逻辑卡号，或在已设置 `TASK_DEVICE` 的会话省略它。构建需要 CMake、Ninja、C++ 和目标 CANN 编译器，PTO-ISA 采用当前仓库的 `pto_isa.pin`。

```bash
source /usr/local/Ascend/cann/set_env.sh
case_dir=tests/fdwic/a6_dsv41_scheduler
replay=build/swa-a6-replay-main
run=outputs/swa-a6-8c8v-$(date +%Y%m%d-%H%M%S)
mkdir -p "$run/ascend-log"
python simpler_setup/build_runtimes.py --platforms a6 --runtime host_build_graph \
  --profiling-dfx 1 --profiling-orch 0 --profiling-sched 0 --profiling-tensormap 0
python -I "$case_dir/prepare.py" build --platform a6 --pto-isa build/pto-isa --build-dir "$replay"
ASCEND_GLOBAL_LOG_LEVEL=1 ASCEND_PROCESS_LOG_PATH="$PWD/$run/ascend-log" \
  python -I "$case_dir/run.py" --8c8v --device "${TASK_DEVICE:-0}" --build-dir "$replay" \
  --runtime-lib build/lib/a6/onboard --output "$run/replay"
```

同一工作树已经完成组包时，直接执行最后一条命令。更换源码或工具链后用新的构建目录重组回放包。每次运行选择新的输出目录。

- Host 日志 `replay/rank0/host/host.*.log` 应含 `block_dim resolved to 8`。AICPU 日志应含 `Core discovery complete: 8 AIC, 8 AIV`。
- `replay/rank0/result.json` 的 `snapshot_inputs` 和 `validated_against_fused_prefix` 都应为 `true`。启动或数值校验失败时先查 `replay/rank0/console.log`。
- 8C8V 表示 8 个 1C1V 核组，共 16 个 worker。默认 005 计划仍有 15 个计算任务、660 次核调用，HBG 在 8 组上调度这些分片。
- 有整卡配额时可省略 `--8c8v` 复测，启动宽度按 AICore 流的资源上限解析。若重用归档的 `native-runner` 采集脚本，给子进程设置 `SIMPLER_A6_BLOCK_DIM=8` 以使用相同宽度。

## 950 历史对照

归档的 950 复测流程使用能解析旧 callable 的原始迁移版本。当前主线回放 A5 需要从兼容当前 callable 格式的 forward 刷新快照。采集 A5 的 L0/L1/L2 对照、同步下界和代表轮泳道，使用 [005 的同卡脚本](../results/005-main-swa/collect-pair.sh)。

## 从原始 forward 刷新单卡快照

在 A5 上构建生产工具和匹配的运行库。原始 forward 需要两张卡同步起跑，使用测试套件的 device-start gate。SWA 前缀输入和最终参考随后在单卡上生成。请保留 gate 对应的原始运行库，供单卡准备使用。[生产套件构建说明](../../dsv41_scheduler/README.md#prepare-and-run)

```bash
suite=tests/fdwic/dsv41_scheduler
bash "$suite/build.sh" --pto-isa "$PWD/build/pto-isa"
python "$suite/production/device_start_gate.py" --runtime-dir build/lib/a5/onboard \
  --output-dir build/005-gate
python "$suite/production/prepare.py" build/005-gate/runtime/a5/onboard build/005-prepared \
  --case swa --build-dir "$suite/build/portable"
python -I "$case_dir/prepare.py" build --platform a6 \
  --bundle build/005-prepared/cases/pypto_lib_latest/swa --build-dir build/005-swa-a6-fresh
```

A5 复用原 callable 的注册位置并比较 19 个活跃核的指令区。A6 从源代码重编这 19 个核，按实际 1C1V 改写五个任务的分片。输入和参考取自同一快照。只改调度时可沿用快照和算子包，重编运行库再测；图、算子或 ABI 有变化时应重新校对计划、输入和参考。

## 离线检查

```bash
python -I "$case_dir/test_fixture.py"
python -I "$case_dir/compile_kernels.py" --platform a6 --output build/005-a6-kernels-check
python -I "$case_dir/prepare_plan.py" --plan build/005-prepared/cases/pypto_lib_latest/swa/plan-rank0.bin \
  --record-tool "$suite/build/portable/host/record-tool" --output build/005-a6-plan-check
```

004 的 `post54-ob54` 是旧图分片。005 的 t34 已经融合 O-B 和 mHC post，当前 A6 组合固定为每轮 660 次业务核执行。旧图对照见 [004 归档](../results/004-a6-swa-output-tiles/README.zh-CN.md)。
