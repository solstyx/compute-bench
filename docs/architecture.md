# Compute Bench 架构

Compute Bench 的项目名、Python 包和 CLI 分别为 `compute-bench`、`compute_bench` 和 `compute-bench`。环境、计划和运行配置独立版本化。

## 概念模型

六个对象构成一条单向流水线，职责边界如下。测试方案与环境描述是纯输入，执行计划是二者的绑定与校验点，测试执行只消费计划，结果分析只消费证据。

| 概念 | 回答的问题 | 输入 | 产物 | 环境相关性 |
| --- | --- | --- | --- | --- |
| 测试方案 Test plan | 怎么测才算有效 | 冻结的负载模型 | plan JSON + test-plan.md | 环境无关 |
| 环境构建 Environment build | 环境怎么来、怎么实现 | 机型、节点类型、压缩/放大、地域、集群 | 已检视环境 | 实现面 |
| 环境描述 Inspected environment | 环境怎么用 | 环境构建的产出 | 连接方式 + 节点筛选 + 实测能力事实 | 只暴露使用面 |
| 执行计划 Execution plan | 这次跑什么、在哪跑、环境是否合规 | 冻结方案 + 已检视环境 | setup：job + 一次性校验结论 | 绑定二者 |
| 测试执行 Execution | 按计划跑、采证据 | 执行计划 | 封存的原始证据 | 只见使用面 |
| 结果分析 Analysis | 数据说明什么 | 封存证据 | verdict / 对比 / 报告 | 离线 |

### 使用面与实现面

环境有两面。**实现面**由环境构建负责：platform、provider / adapter、机型、压缩与放大开关、地域集群、Terraform 与平台能力 configure。**使用面**是测试执行唯一可见的部分：connection_ref + context（怎么连）、node_groups 的 selector / nodes（怎么筛）、cluster_uid / node uid / capacity / architecture（实际是什么）、metrics_source（怎么采）。inspect 把实现面折算为使用面，并同时核验能力是否按声明生效；测试执行不读实现面字段，不因 platform 不同走不同分支。

### 校验归属

- **规格合法性**（ratio ≥ 1、compression 为布尔、group id 格式）属实现面自身，留在环境构建的 spec 校验。
- **能力与声明一致性**（压缩是否真的生效、ratio 是否为声明值）由环境构建的 inspect 完成，结论随使用面一起封存。
- **执行就绪**（身份唯一、分组完整、节点数满足计划、能力校验结论全通过）在执行计划阶段一次性完成并封存；测试执行不再重复判断环境是否合规。
- 执行时仅保留**最小漂移检测**：node uid 与物理 capacity 是否与执行计划封存值一致，用于保护证据完整性；它只读使用面字段，不含 platform / compression / ratio 语义。

## 模块

| 模块 | 概念 | 职责 |
| --- | --- | --- |
| `plans.py` | 测试方案 | 平台无关配置校验、用例展开与选择（`cases` / `selected_cases`）、不可变制品检查及计划冻结 |
| `scenarios.py` | 测试方案 | 场景注册表：每种场景的计划规则、执行前约束、节点级判定、两两对比和边界轴／方向 |
| `environments.py`、`tke.py`、provider adapter | 环境构建 | 规格校验、环境发现、采集器配置、资源构建；把实现面折算为使用面（含 `usage` 块） |
| `suite.py`、`boundaries.py` | 执行计划 | 按套件配置绑定冻结方案与已检视环境、一次性就绪校验并封存、阶段编排、统一边界选点 |
| `execution.py` | 测试执行 | `Trial` 分阶段流水线：准入、部署或只读接入、就绪、准备、收敛、测量、取证、释放、封存 |
| `workloads.py`、`kubernetes.py` | 测试执行 | 部署渲染器与钩子注册表、调度失败分类、固定 context 的 Kubernetes 传输 |
| `drivers.py` | 测试执行 | 驱动注册表：独立到达速率的 HTTP 流量及可执行驱动契约 |
| `agent.py`、`metrics.py` | 测试执行 | 指标源注册表：只读 Linux/cgroup、Prometheus 和兼容 JSON 采样及汇总 |
| `assessment.py` | 结果分析 | 单个试验的完整性检查与 SLO 判定 |
| `comparisons.py` | 结果分析 | 两两可比性、单因素特性效果、已验证密度前沿 |
| `results.py`、`reporting.py` | 结果分析 | 汇总判定（verify/report/suite/scoring 共用）与 HTML/CSV/SVG 输出 |
| `scoring.py` | 结果分析 | 复核封存证据、固定锚点分项评分、选型排名及权重敏感性检查 |

依赖方向单向：方案层（plans、scenarios）不依赖执行层；执行层只读环境使用面；分析层只读封存证据；套件编排只调用以上公开函数。

## 扩展点

每类扩展只需新增一处注册，不改通用模块。`tests/test_extension_points.py` 用临时扩展验证这一点。

| 要扩展的 | 怎么做 | 自动获得 |
| --- | --- | --- |
| 场景类型（如冷启动、突发） | 继承 `scenarios.Scenario`，实现 `validate / expand / pre_trial / node_gate / compare`，声明 `axis`、`direction`、`neighbors`，调用 `scenarios.register` | 计划校验、用例展开、执行前约束、判定、对比、套件边界选点 |
| 负载驱动（如 gRPC） | `drivers.register_driver(kind, Driver(load, validate, warmup))`；或直接用 `command` 驱动契约 | 计划校验、执行、结果契约校验 |
| 生命周期钩子 | `workloads.register_hook(kind, function)` | readiness / prepare / verify / setup / runtime_stats 均可用 |
| 部署方式 | `workloads.register_renderer(kind, renderer)` | 受控部署、节点亲和约束、清理 |
| 指标源 | `metrics.register_source(kind, function)`，返回 schema_version=1 节点快照 | 采样、汇总、证据缺口判定 |
| 云平台 / 节点特性 | 继承 `KubernetesEnvironment`，覆盖 `USAGE`、`validate_spec`、`inspect`、`configure`，可选 `provision`；注册或用 `adapter: module:Class` | 漂移检测、Pod 特性核验、单因素效果对比、调度保护识别 |
| 测试编排 | 只改套件配置（下节） | 任意计划数、阶段、节点分配、边界策略 |

### 使用面契约（`usage` 块）

适配器在环境描述中发布 `usage`，执行和分析只读这一块，不按平台名分支：

| 字段 | 含义 | TKE 取值 |
| --- | --- | --- |
| `virtual_resources` | 运行期会变化的虚拟容量键，漂移检测时排除 | `gocrane.io/cpu`、`gocrane.io/memory` |
| `feature_keys` | 标识节点类型的节点组字段，用于配对 | kind、instance_type、compression、memory_ratio、cpu_ratio |
| `pod_feature_checks` | 特性 → Pod 注解，测量开始与结束时须与节点期望一致 | compression → `gocrane.io/memory-compression` |
| `effect_factors` | 可单独归因的特性、前置条件和配对指标 | compression：仅原生、无放大，指标 `pod_memory_p95` |
| `policy_block_markers` | 表示负载保护（非物理容量）的调度消息 | `Exceed overload threshold` |

在引入 `usage` 块之前封存的环境描述，按其 platform 对应适配器的默认值回填，归档证据仍按原规则复算。

对照级别保存在 verdict 的 `comparison_level`：

- `descriptive`：仅描述同测量档、同负载下的观测差异；硬件、软件或网络证据不同／缺失时不能称同规格，JSON 中列出缺口原因。
- `same_specification`：进一步要求观测 CPU 型号、逻辑 CPU 数、架构、OS 可见内存（使用冻结容差）、OS、内核、容器运行时和 kubelet 一致，并在环境或各节点组显式声明同一类 `network_path`（组内声明优先）；名称相同不代表测过实际路径，逻辑 CPU 和可见内存也不证明物理宿主机相同。旧证据缺少字段会自动降级。
- `single_factor`（`feature_effect`）：再要求同一集群和平台、运行 Pod 程序身份相同、同用例同轮次且 QPS 可比、双方适配器声明同一归因规则，节点组特性只有目标字段不同。输出只代表这对受控试验在指定指标上的差异，不外推为硬件或整体业务收益。

密度结果按完整用例参数和冻结测量档分别汇总。所有轮次编号必须恰好为 1 至预期轮数且逐轮通过；重复、缺档、越界或测量档不符时不发布已验证密度，报告保留证据缺口。

## 套件配置（schema_version 2）

套件把「跑哪些计划、分几个阶段、每阶段在哪些节点上跑什么、正式复测怎么选点」全部写进配置，代码里不出现计划名、场景 id、阶段名或节点序号。

| 层级 | 字段 | 说明 |
| --- | --- | --- |
| 顶层 | `plans` | 任意个命名计划，名字即作业与报告后缀；每个计划只与自身跨节点组比较 |
| 顶层 | `plan_requirements` | 点路径约束：标量即相等，或 `{min, max, in}`，如 `profiles.formal.rounds: {"min": 3}` |
| 顶层 | `baseline` | 可选：先前 v2 工作区；要求同一环境、可选阶段已终态，计划只允许 `allowed_plan_changes` 中的字段不同；其不安全节点组整组阻塞 |
| 阶段 | `name`、`profile`、`requires` | 按声明顺序执行；`requires` 继承前一阶段的阻塞 |
| 阶段 | `gate: passed` | 作业判定必须 passed 才算完成（冒烟用） |
| 阶段 | `prerequisite` | `{phase, case}`：该用例在指定作业中每轮全部通过才放行（长稳用） |
| 作业模板 | `cases`、`values` | 用例 id；`values` 按场景轴筛选档位，`groups` 用通配符按节点组覆盖，空列表表示该组不跑 |
| 作业模板 | `nodes` | `dedicated`（每计划独占一台）、`group`（整组）、`{"slice": [a, b]}`、`{"pick": {计划: [序号]}}`；节点按内网 IP 排序 |
| 作业模板 | `serial_across_plans` | 同一节点池上不同计划串行，避免互相干扰 |
| 作业模板 | `split: per_case` | 每个档位单独一个作业，同组同计划内顺序执行 |
| 作业模板 | `boundary` | `{case, from_phase, strategy: strict/lenient, required}`；选点结果与静态 `cases` 合并 |

边界选点只有一套算法（`boundaries.select`）：轴和方向来自场景注册表；`strict` 要求探索覆盖全部冻结档位、全部定论且单调，否则需要诊断；`lenient` 记录缺口（`frontier_verified=false`），仍复测已测点。两者都不虚构未测档位。

通用套件示例：[heap-1g.json](../config/suites/heap-1g.json)。用 `suite prepare --spec <suite.json> --binding <binding.json> --out <workspace>` 显式传入以下 JSON。绑定文件的相对路径以绑定文件所在目录为准。

| 绑定字段 | 说明 |
| --- | --- |
| `environment_ref` | 必填。`env inspect` 或 `env configure` 输出的环境快照路径，不是 Terraform 配置或 kubeconfig。 |
| `images` | 从计划名到完整镜像 digest 的映射；值也可按 `amd64`、`arm64` 等架构映射。仅声明 `"image_binding": true` 的计划可以且必须绑定。 |
| `max_workers` | 本批并发上限，默认 1，范围 1..20。 |

独立容量确认可按案例指定节点槽、档位和 `baseline`，仍使用同一套件引擎。旧 v2 套件的内联 `environment_ref`／`max_workers` 和已固定的镜像仍可使用，但不能混用内联运行设置和 `--binding`。

工作区布局：`setup/`（冻结计划、环境快照、各节点槽环境、作业定义，封存）、`selections/<阶段>/`（边界选点，封存）、`runs/`、`stage-<阶段>.json`、`bundles/`、`reports/`、`all-status.json`。旧版（v1）引擎已退役，其工作区会被拒绝，需按 v2 重新准备。

## 配置和冻结

环境描述固定 context、集群身份、节点 UID、物理容量、节点组、平台策略和指标源。连接仅以本地环境变量名引用。

计划冻结源码、数据及运行参数对应的镜像 digest、部署模板、请求及成功断言、钩子或驱动版本、QPS、采样及验收规则。Pod 模板及资源清单以 JSON 文件提供，在冻结时内嵌；所有 sidecar/init 镜像同样要求 digest。

运行配置只组合冻结计划、已准备环境、计划中的 profile、case_selection、seed 和输出位置。共享节点持有进程级文件锁；阶段之间不切换平台功能。

## 执行和资源归属

受控试验使用独立命名空间，通过节点亲和性交集限定允许节点，保留调度器路径。支持镜像、Pod 模板，以及包含单个 Deployment 或 StatefulSet 和相关 namespaced 资源的清单；已有程序可以只读接入。

流程为预检、空载采样、部署、就绪、数据准备及验证、收敛、预热、正式发压与采样、终态取证、UID 前置条件删除及等待、封存。异常试验同样保存原始证据；不复用失败目录。只读接入不删除既有资源。

## 测量与判定

HTTP 到达时间独立于响应速度，使用有界队列。排队延迟计入延迟，丢弃和超出窗口的收尾结果分别计数。正式窗口完成量用于成功 QPS；正式窗口内开始请求的延迟和错误包括收尾，避免忽略慢请求。客户端 CPU 与实际计数一并保存。

采样记录真实时间、节点 boot ID、Pod UID 及原始计数。内存分项不混算；节点整机物理内存已包含压缩后端。时间加权内存均值、P95 和采样峰值分别保留；CPU 标注实际差分窗口。缺样、计数器重置、身份变化和缺失 OOM 指标均不能被替换成零。

每个副本独立验收 QPS、P99、错误及余量。节点预算按每节点验证。结果分为 passed、failed、inconclusive；能力边界只来自实际测试步骤。smoke 与正式、长稳资格分开展示。

每次 run 的 frozen、trials、execution 和 manifest 均进入证据包，判定与报告写到包外。verify 只读核对全部文件，不创建新哈希基准；报告使用同一判定实现。

## 软件验证和现场验证

`make check` 验证配置边界、真实 Java/Go/自定义 HTTP、命令驱动、cgroup v1/v2、请求错误和丢弃、指标缺失、计数器重置、资源声明变化、封存复算等行为。模拟 Kubernetes 与节点数据仅用于软件验证。

Terraform validate 检查渲染配置与 Provider 模式；实际资源创建、组件生效及正式三轮和长稳另按所选环境执行。软件测试和离线 IaC 校验不能签发云上性能结论。