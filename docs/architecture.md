# Compute Bench 架构

Compute Bench 的项目名、Python 包和 CLI 分别为 `compute-bench`、`compute_bench` 和 `compute-bench`。环境、计划和运行配置独立版本化。

## 概念模型

六个对象构成一条单向流水线，职责边界如下。测试方案与环境描述是纯输入，执行计划是二者的绑定与校验点，测试执行只消费计划，结果分析只消费证据。

| 概念 | 回答的问题 | 输入 | 产物 | 环境相关性 |
| --- | --- | --- | --- | --- |
| 测试方案 Test plan | 怎么测才算有效 | 冻结的负载模型 | plan JSON + test-plan.md | 环境无关 |
| 环境构建 Environment build | 环境怎么来、怎么实现 | 实例规格、节点实现、平台能力与策略、地域和集群 | 已检视环境 | 实现面 |
| 环境描述 Inspected environment | 环境怎么用 | 环境构建的产出 | 连接方式 + 节点筛选 + 实测能力事实 | 只暴露使用面 |
| 执行计划 Execution plan | 这次跑什么、在哪跑、环境是否合规 | 冻结方案 + 已检视环境 | setup：job + 一次性校验结论 | 绑定二者 |
| 测试执行 Execution | 按计划跑、采证据 | 执行计划 | 封存的原始证据 | 只见使用面 |
| 结果分析 Analysis | 数据说明什么 | 封存证据 | verdict / 对比 / 报告 | 离线 |

### 使用面与实现面

环境有两面。**实现面**由环境构建负责：platform、provider / adapter、实例规格、能力声明与策略、地域集群、Terraform 与平台能力 configure。**使用面**是测试执行唯一可见的部分：connection_ref + context（怎么连）、node_groups 的 selector / nodes（怎么筛）、cluster_uid / node uid / capacity / architecture（实际是什么）、metrics_source（怎么采）。inspect 把实现面折算为使用面，并同时核验能力是否按声明生效；测试执行不读实现面字段，不因 platform 不同走不同分支。

### 校验归属

- **规格合法性**（字段类型、取值范围、节点组标识格式）属实现面自身，留在环境构建的 spec 校验。
- **能力与声明一致性**（实际组件、策略和节点能力是否符合声明）由环境构建的 inspect 完成，结论随使用面一起封存。
- **执行就绪**（身份唯一、分组完整、节点数满足计划、能力校验结论全通过）在执行计划阶段一次性完成并封存；测试执行不再重复判断环境是否合规。
- 执行时仅保留**最小漂移检测**：node uid 与物理 capacity 是否与执行计划封存值一致，用于保护证据完整性；它只读使用面字段，不解释平台名或具体特性字段的语义。

## 模块

| 模块 | 概念 | 职责 |
| --- | --- | --- |
| `plans.py` | 测试方案 | 平台无关配置校验、用例展开与选择（`cases` / `selected_cases`）、不可变制品检查及计划冻结 |
| `scenarios.py` | 测试方案 | 场景注册表：每种场景的计划规则、执行前约束、节点级判定、两两对比和边界轴／方向 |
| `environments.py`、`tke.py`、provider adapter | 环境构建 | 规格校验、环境发现、采集器配置、资源构建；把实现面折算为使用面（含 `usage` 块） |
| `suite.py`、`boundaries.py` | 执行计划 | 按套件配置绑定冻结方案与已检视环境、一次性就绪校验并封存、阶段编排、统一边界选点 |
| **`ladder.py`（通用能力抽回）** | 执行编排／结果分析 | 逐档复核策略、单档冻结绑定与证据身份校验、有效容量边界、双臂容量增益上下限；只接受参数和平台校验回调，不依赖案例 |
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

| 字段 | 结构 | 通用语义 |
| --- | --- | --- |
| `virtual_resources` | 资源键数组 | 标记运行期变化的虚拟资源键，在物理容量漂移检测中排除；不替代物理容量测量 |
| `feature_keys` | 节点组字段名数组 | 标识配置差异，用于配对控制；具体字段由适配器使用面发布 |
| `pod_feature_checks` | 特性到检查规则的映射 | 声明 Pod 注解及认可值，测量前后核对实际值与节点期望 |
| `effect_factors` | 特性到归因规则的映射 | 声明前置条件、通用指标和作用范围；没有规则不生成单因素效果 |
| `policy_block_markers` | 调度消息标记数组 | 区分负载保护与物理容量不足，标记内容由适配器提供 |

平台专属字段、资源键与规则的具体取值见[平台环境 demo](demos/tke-environment.md#适配器使用面示例)。通用执行器不解释这些名字；特性开关和节点策略不能反向成为工作负载或套件模板的依赖。

环境描述必须携带完整 `usage` 块。当前执行和分析不按平台默认值回填缺项；旧批缺少该块时明确拒绝，并使用对应批次的封存源码独立复算，不补写或覆盖历史环境。

对照级别保存在 verdict 的 `comparison_level`：

- `descriptive`：仅描述同测量档、同负载下的观测差异；硬件、软件或网络证据不同／缺失时不能称同规格，JSON 中列出缺口原因。
- `same_specification`：进一步要求观测 CPU 型号、逻辑 CPU 数、架构、OS 可见内存（使用冻结容差）、OS、内核、容器运行时和 kubelet 一致，并在环境或各节点组显式声明同一类 `network_path`（组内声明优先）；名称相同不代表测过实际路径，逻辑 CPU 和可见内存也不证明物理宿主机相同。旧证据缺少字段会自动降级。
- `single_factor`（`feature_effect`）：再要求同一集群和平台、运行 Pod 程序身份相同、同用例同轮次且 QPS 可比、双方适配器声明同一归因规则，节点组特性只有目标字段不同。输出只代表这对受控试验在指定指标上的差异，不外推为硬件或整体业务收益。

密度结果按完整用例参数和冻结测量档分别汇总。所有轮次编号必须恰好为 1 至预期轮数且逐轮通过；重复、缺档、越界或测量档不符时不发布已验证密度，报告保留证据缺口。

## 通用密度阶梯与案例绑定

**密度是框架能力。** 场景和预算判定由 scenarios.Density 提供；单次部署、发压、采集和释放仍由 execution.run 提供。逐档复核与容量上下限由 [compute_bench/ladder.py](../compute_bench/ladder.py) 提供，不另写一套发压或采集引擎。

### 抽回框架的位置

下表标明从案例密度模块抽回的通用职责。框架源码用 FRAMEWORK LIFT 标记；案例用 FRAMEWORK DELEGATION 标记调用点、CASE ONLY 标记保留职责。

| 原案例职责 | 框架公开函数 | 案例保留内容 |
| --- | --- | --- |
| step_name／run_spec 的通用部分 | step_name、single_step_spec | 场景、profile、环境与输出引用 |
| measured 的输入／试验／Pod校验与边界分类 | assess_step、classify_outcome | 实验节点与平台证据校验 |
| reviewed 的结果包、UID和outcome绑定 | check_review_identity | 组件、CPU／内存系数及平台清理复核 |
| progression 的连续性、缺档、首个有效边界停止 | progression | 冻结阶梯与review回调 |
| next_item 的双臂顺序推进 | next_step | 哪些臂、实验前置门禁 |
| capacity_result 的可比性、最高档、触顶与增益计算 | capacity_result | baseline／candidate选择与报告显示标签 |
| run_step 的冻结绑定和单次执行 | execute_step（内部调用execution.run） | 平台绑定校验回调；执行批准由操作者提供 |

### 两种执行策略

| 策略 | 入口 | 放行和停止方式 |
| --- | --- | --- |
| 完整探索后选择正式复测点 | suite阶段编排＋boundaries.select | 先形成冻结探索档位覆盖，再按strict／lenient规则选复测点 |
| 逐档复核，首个有效边界停止 | ladder.progression／next_step | 每档结果和review齐全后再推进；完整调度或业务／预算失败关闭该臂；不要求把边界之后的档位跑完 |

两种策略不互相替代。掉单、缺证、保护中止、采集缺口、未清理或缺review不得转成容量边界；未测档不插值。双方都有有效边界才给精确已测档位增益；只观察到一侧边界时给对应上下限；双方都触顶不宣称真实容量差异。

**接口边界：** 冻结计划、阶梯、臂标识、profile与预算由调用方传入；框架不出现机型、节点IP、批次或业务语言。平台校验回调负责实现面证据，不负责阶梯算法。capacity_result只分析已有结果；execute_step才调用执行器，调用前仍须获得本次测试批准。

通用回归见 [tests/test_ladder.py](../tests/test_ladder.py)，只使用合成配置，不导入cases。案例回归只检验参数绑定、平台前置门禁和委托接线。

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

采样记录真实时间、节点 boot ID、Pod UID 及原始计数。内存分项不混算；节点整机物理内存已包含系统组件与平台运行开销。时间加权内存均值、P95 和采样峰值分别保留；CPU 标注实际差分窗口。缺样、计数器重置、身份变化和缺失 OOM 指标均不能被替换成零。

每个副本独立验收 QPS、P99、错误及余量。节点预算按每节点验证。结果分为 passed、failed、inconclusive；能力边界只来自实际测试步骤。smoke 与正式、长稳资格分开展示。

每次 run 的 frozen、trials、execution 和 manifest 均进入证据包，判定与报告写到包外。verify 只读核对全部文件，不创建新哈希基准；报告使用同一判定实现。

## 软件验证和现场验证

`make check` 验证配置边界、真实 Java/Go/自定义 HTTP、命令驱动、cgroup v1/v2、请求错误和丢弃、指标缺失、计数器重置、资源声明变化、封存复算等行为。模拟 Kubernetes 与节点数据仅用于软件验证。

Terraform validate 检查渲染配置与 Provider 模式；实际资源创建、组件生效及正式三轮和长稳另按所选环境执行。软件测试和离线 IaC 校验不能签发云上性能结论。