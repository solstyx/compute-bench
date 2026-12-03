# 典型场景测试步骤清单

四个场景共用同一套测试路径（`config/suites/heap-1g.json` + 两份 `*-heap-1g.json` 计划），差异只在环境描述里配哪些节点组、以及结果分析走哪段逻辑。先做通用前置，再按场景勾选；所有结论在封存证据上离线复算。

## 通用前置（四个场景都要做）

- [ ] 先检查计划模板；准备套件时通过运行绑定明确传入镜像 digest，再核对冻结后的工作负载。
- [ ] 按场景写好环境描述，执行 `env inspect --spec config/environments/<env>.json --out suite-env.json`，回读节点 UID、capacity、allocatable、内核与采集端点。
- [ ] 核对节点组与节点归属一一对应、无重叠；确认采集器可用（通用 cgroup 指标）。
- [ ] `suite validate --spec config/suites/heap-1g.json` 离线检查，再 `suite prepare --spec config/suites/heap-1g.json --binding run-binding.json --out suite`，生成冻结快照与作业定义。
- [ ] 用真实 kubeconfig，不复制云 API 密钥；确认无遗留测试 Pod 与本次标签冲突。

## 场景一 · 原生节点与标准节点的差异

**用例说明**：同一机型下，标准节点（ordinary）与原生节点关闭压缩与放大（plain）跑相同冻结负载，比较性能与内存效率。

**环境配置**：同一 `instance_type` 配 `ordinary`、`plain` 两组，`compression=false`、`memory_ratio=1`、`cpu_ratio=1`。

**测试步骤**：

- [ ] 环境描述只保留 `ordinary`、`plain` 两组；`env inspect` 后确认两组机型、规格一致。
- [ ] 依次执行 `suite run --stage smoke` → `--stage explore` → `suite select --stage formal` → `--stage formal` → `--stage long`（或 `suite run --all`）。
- [ ] 确认冒烟准入通过、三轮正式与长稳完整；blocked/skipped 全部保留。
- [ ] 离线 `evaluate()`：两组生成等 QPS（equal_qps）对比，核对 QPS 比、P99、错误率、节点 CPU、物理与不可用内存 P95。

**判定口径**：等 QPS 对比的一致性由成功 QPS 差异（容差 2%）与程序指纹共同判定；指标全为通用指标。

**边界**：标准节点含操作系统和内核差异，不把性能差异全部归因于原生能力；本场景不做压缩/放大归因。

## 场景二 · 内存压缩与节点放大的前后差异

**用例说明**：同一机型内，以关闭组为基线，分别得出压缩效果与放大带来的密度收益。

**环境配置**：`plain`（关闭）、`compressed`（仅压缩）、`amplified`（压缩＋内存与 CPU 同比例 2×）三组。

**测试步骤**：

- [ ] 环境描述配 `plain`、`compressed`、`amplified`；确认 `amplified` 的 `memory_ratio=2`、`cpu_ratio=2` 同比例。
- [ ] 执行 smoke → explore → select → formal → long 全流程。
- [ ] 压缩：`feature_effect`（factor=compression）配对 `plain` vs `compressed`——核对同机型、同计划、同轮次、QPS 可比（容差 2%），节点类型字段唯一差异为压缩开关；取 Pod cgroup 内存 P95 的相对差异。
- [ ] 放大：在密度/节点承载阶段做等内存密度（equal_memory_density）对比，核对实测 Pod 密度与固定 12 Pod 的最少节点数，读取密度变化率（verified_density_change_ratio）。
- [ ] 确认放大收益同时满足调度证据与业务 SLO；物理容量判定用不可用内存实际计量，不用放大后的虚拟容量。

**判定口径**：压缩降幅用 Pod cgroup 内存 P95，标注"配对通用指标差异、非整业务内存节省率"，压缩后内存更高时如实报告；放大收益以实测密度和节点数为准。

**边界**：放大组 `ratio≠1` 被压缩配对排除，不与压缩收益混算；出正式压缩数字前先定统计量口径（P95 与中位数不同）。

## 场景三 · 跨平台同规格节点对比

- [ ] 各侧记录实际被测配置、物理容量、运行栈、网络路径和采集条件；标明未控制的差异。
- [ ] 各自准备环境快照，用相同镜像与测试路径；离线用 `technical_comparisons()` 判定可比等级，不归因为单一特性。

## 场景四 · 跨机型对比

- [ ] 选择两种机型，保持节点类型、能力开关与放大比例一致，并记录实际硬件和软件条件。
- [ ] 各自冻结和执行同一套件；依据封存证据判定可比程度，不把机型差异计入特性单因素效果。

## 通用收尾（四个场景都要做）

- [ ] 封存 setup / selections / runs 的 SHA256；每档保留 Pod UID / imageID、业务统计、请求窗口、节点与 cgroup 指标、失败诊断、清理回读。
- [ ] 分阶段导出 JSON / CSV / HTML；blocked / skipped 显式保留。
- [ ] 完成回传后核对归档 SHA256 与全部源包 manifest，离线复算结果。
- [ ] 正式测试与 8 小时长稳完成前，不把冒烟、探索或历史负载结果称为本批完整结论。