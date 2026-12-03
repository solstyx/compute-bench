# Compute Bench

计算资源评测框架。将环境准备、平台无关测试计划和测试执行分开，在冻结的业务与 SLO 下比较不同节点类型、机型及资源配置的性能、资源效率和 Pod 密度。

支持 Java、Go 参考程序及用户自定义工作负载。Python 运行包只依赖标准库；通过 `kubectl` 接入 Kubernetes，通过独立 TKE 适配器构建环境。所有报告由已封存原始数据离线生成。

## 安装与本地验证

```bash
python3 -m pip install -e '.[dev]'
make check
make lint
```

运行框架需要 Python 3.10+。构建参考程序需要 JDK 8+ 和 Go 1.22+；构建镜像需要容器构建工具。集群操作需要 `kubectl`，新建 TKE 环境另外需要 Terraform 1.5+ 及相应云凭证。

`make check` 构建两种语言的程序、校验计划并运行离线及真实本地 HTTP 集成测试，不创建云资源。测试中的模拟节点指标仅用于软件验收，不作为机型收益实测。

## 三份独立配置

| 配置 | 内容 | 样例 |
| --- | --- | --- |
| 环境 | 已有集群或资源构建、节点集合、压缩/放大及指标源 | [existing.json](config/environments/existing.json)、[tke.json](config/environments/tke.json) |
| 计划 | 程序、数据、请求、QPS、采样和 SLO | [java.json](config/plans/java.json)、[go.json](config/plans/go.json)、[custom-http.json](config/plans/custom-http.json) |
| 执行 | 冻结计划、环境描述、运行档及输出位置 | [example.json](config/runs/example.json) |
| 套件 | 多计划、多阶段编排：节点分配、阶段门槛、边界选点、基线 | [heap-1g.json](config/suites/heap-1g.json) |

`java.json` / `go.json` / `custom-*.json` 是接入示例；`*-heap-1g.json` 定义可复用的 1 GiB 负载和验收模型。具体镜像在套件准备时绑定，并随计划冻结。

环境不携带业务 QPS，执行配置不能覆盖冻结计划的阈值。配置引用路径相对于各配置文件所在目录解析，命令 argv 使用运行机器上的已安装命令或绝对路径。

## 接入已有 Kubernetes

修改环境样例的节点 `selector`，或改用明确的 `nodes` 数组。连接文件由环境变量引用，不进入测试计划或证据包。context 未指定时，接入时从连接文件解析，并在描述中固定。

```bash
export CB_KUBECONFIG=/absolute/path/to/config
compute-bench env attach --spec config/environments/existing.json --out .local/environment.json
```

`attach` 和 `inspect` 只读。环境描述记录节点 UID、容量、架构、内核和实际配置，运行前再次检查集群与节点身份及配置漂移。

指标可以使用已有的 Prometheus 或兼容 JSON 数据源。也可以在环境配置中声明 `metrics_source.install=true`，提供带 digest 的 Python 基础镜像，然后独立安装只读节点采集器：

```bash
compute-bench env configure --spec config/environments/existing.json --out .local/environment.json
```

采集器只调度到选定节点，挂载只读 host proc/cgroup，默认监听节点内网 9990 端口。由集群网络策略或安全组限制访问范围。采样缺失保持证据不足，working set 不代替物理内存。

## 构建 TKE 环境（demo）

平台构建示例见 [TKE 环境构建 demo](docs/demos/tke-environment.md)；通用文档入口见[文档导航](docs/README.md)。

修改 TKE 样例中的地域、已有 VPC/子网、安全组、SSH key ID、Kubernetes/OS 版本和机型。云凭证通过 Terraform Provider 的环境变量读取。提供普通节点及原生节点的压缩开关、内存放大开关五种组合，可以删除不需要的组。

```bash
compute-bench env render --spec config/environments/tke.json --workspace .local/tke
compute-bench env plan --spec config/environments/tke.json --workspace .local/tke
compute-bench env apply --spec config/environments/tke.json --workspace .local/tke
export CB_KUBECONFIG="$PWD/.local/tke/kubeconfig"
compute-bench env configure --spec config/environments/tke.json --out .local/environment.json
```

`render` 仅生成 Terraform JSON；`plan/apply` 才访问云 API。构建包含未纳入被测节点组的 bootstrap 节点。压测应在能直连 Pod IP 和节点指标的独立机器或非被测节点上运行，记录真实网络路径。

压缩和放大策略仅选择本环境、本节点组，遇到既有重叠策略停止配置。构建与策略下发后应检查 `env inspect` 输出及实际生效状态；测试执行器不调整平台策略。CPU 放大默认 1 倍。

```bash
compute-bench env destroy --spec config/environments/tke.json --workspace .local/tke
```

销毁仅操作所属工作区；接入的既有集群不由本命令销毁。已有 Terraform state 不会被新模块自动接管或重建，原工作区继续独立管理，已有集群通过 attach 接入。

## 冻结计划与运行

先构建所需镜像，将真实 digest 填入计划。示例中的镜像标签是待替换值，冻结命令会拒绝可变标签。Java 与 Go 各用独立计划跨环境比较；运行时参数随计划冻结。

```bash
docker build -t your-registry/compute-bench-java:build workload/java
docker build -t your-registry/compute-bench-go:build workload/go
# 可选：业务 key 查询负载
docker build -t your-registry/compute-bench-key-lookup:build workload/key-lookup
# 推送镜像并将计划 image 改为 registry/name@sha256:实际摘要
compute-bench plan validate --spec config/plans/java.json
compute-bench plan freeze --spec config/plans/java.json --out .local/java-frozen.json
compute-bench run --spec config/runs/example.json
compute-bench check runs/java-smoke
compute-bench verify runs/java-smoke --out reports/java-smoke/verdict.json
compute-bench report runs/java-smoke --out reports/java-smoke
```

输出目录禁止覆盖。每轮独立命名空间保存提交及实际对象、数据准备响应、请求直方图、资源时间序列、事件和清理结果；结束后封存 SHA256 清单。报告输出到包外。`run` 负责执行和封存，业务判定使用 `verify/report`：退出码 0 通过、1 实测失败、2 证据不足或输入无效。

[工作负载接口](docs/workload-interface.md)说明触冷／非触冷延迟、未分类样本和 [Go 业务 key 查询计划](config/plans/go-key-lookup.json)。启用分桶的报告另附延迟分组，整体 P99 的验收口径不变。

运行档由计划冻结：smoke 默认 60 秒一轮；formal 默认三轮 30 分钟；long 默认 8 小时。短时冒烟不发布正式承载能力。

## 通用套件与运行绑定

[1 GiB 测试计划](docs/test-plan.md)和[套件模板](config/suites/heap-1g.json)定义负载、阶段和判定，不绑定集群或镜像。准备时传入已检查的环境快照、每份计划的镜像 digest 和本次并发上限。参考[运行绑定样例](config/runs/suite-binding.example.json)编写本地 `run-binding.json`，并按新文件所在目录调整相对路径。[案例目录](cases/README.md)不是运行通用框架的前提。

```bash
python3 -m compute_bench suite validate --spec config/suites/heap-1g.json
python3 -m compute_bench suite prepare --spec config/suites/heap-1g.json --binding run-binding.json --out suite
python3 -m compute_bench suite run --workspace suite --stage smoke
```

`validate` 与 `prepare` 都离线；前者检查模板，后者冻结环境、镜像与并发。`run` 才执行试验；`select` 只用已有探索证据选档。工作区不覆盖，既有冻结批次不会自动切换。输入格式见[套件配置](docs/architecture.md#套件配置schema_version-2)。

## 测试与报告

- `fixed_qps`：固定副本及成功 QPS，比较 Pod/节点内存、CPU、延迟和阶段耗时；实际成功 QPS 超过容差时不生成等 QPS 比较。
- `density`：固定每 Pod 业务量、资源声明及单节点物理内存预算，逐档增加副本；报告最大已验证档位与实际等内存匹配，不将插值作为实测。
- `node_capacity`：固定业务副本数，测试不同允许承载节点数，分别记录允许节点和实际节点。

密度采用 `MemTotal - MemFree`，包含缓存、系统组件与压缩后端，同时记录 `MemAvailable`、RSS、working set 等分项。CPU 使用累计计数差分；P99 合并直方图计算，并单列最差 Pod。响应统计包含正式窗口内发起请求的收尾结果，成功 QPS 只计窗口内完成请求；未发出及排队丢弃的请求显式记录。

报告提供独立 HTML/SVG、判定 JSON 和 CSV。所有收益限定于对应计划、负载和 SLO。

## Worker 节点选型评分

评分先验证固定业务的 SLO 和证据资格，再比较承载能力（20%）、P99（15%）、内存（15%）、CPU（10%）、重复稳定性（10%）、长稳表现（10%）、单位业务成本（15%）和启动耗时（5%）。分项使用预先校准的固定锚点，总分使用加权几何平均；缺少正式试验、长稳或价格时不发布总分或排名。

```bash
python3 -m compute_bench score --spec config/scoring/my-workers.json --out reports/my-workers
```

先参照 [评分设计与使用方法](docs/worker-scoring.md) 准备单节点正式/长稳证据、实际成本及校准策略。[默认策略](config/scoring/worker-selection.json) 的锚点为示意值；[执行样例](config/scoring/example.json) 引用本地 Kind 冒烟数据，预期证据不足。评分生成 JSON、CSV 和独立 HTML，并提供帕累托关系及权重敏感性结果。

长稳和价格缺失时，报告仍发布通过正式准入的等负载内存节省、CPU/P99 代价和同预算已验证 Pod 密度差异，分别标注技术试验、长稳、价格及完整选型资格。总分和总排名为空；逐轮测量和失败阶梯保留在 HTML 与 `measurements.csv`，不通过修改权重制造优势。

新增场景类型、驱动、钩子、指标源或云平台适配器的方法见[架构 · 扩展点](docs/architecture.md#扩展点)。更多说明见[架构](docs/architecture.md)、[自定义工作负载接口](docs/workload-interface.md)和[历史软件验证记录](docs/validation.md)。历史代码和实验材料已迁出项目，日常构建、验证和新报告不依赖历史包。
