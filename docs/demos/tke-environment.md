# TKE 环境构建 demo

## 演示范围

本 demo 展示内置 TKE 适配器如何把平台资源、策略和节点能力折算成通用环境使用面。配置来源为 [tke.json](../../config/environments/tke.json)，实现为 [tke.py](../../compute_bench/tke.py)。示例不是某次实验的执行计划，也不代表任何节点收益已经验收。

示例参数描述当前仓库模板与实现，不是产品能力承诺。地域可选版本、资源形态、组件支持与访问权限须在实际环境准备时核实。具体实验以[案例目录](../../cases/README.md)内的环境契约与确认后的计划为准，通用方案不依赖本 demo。

## 节点组示例

模板通过五组配置演示平台字段；组名为配置标识，中文说明统一使用“标准节点”与“原生节点”。

| 模板组 id | 节点实现 | 内存压缩 | 内存 / CPU 比例 |
| --- | --- | --- | --- |
| `ordinary` | 标准节点，`kind=ordinary` | 关闭 | 1 / 1 |
| `native-plain` | 原生节点，`kind=native` | 关闭 | 1 / 1 |
| `native-compressed` | 原生节点 | 开启 | 1 / 1 |
| `native-amplified` | 原生节点 | 关闭 | 2 / 1 |
| `native-both` | 原生节点 | 开启 | 2 / 1 |

这些值仅用于演示字段组合。模板每组 `count=1`，并不满足任意套件的节点槽位和承载阶梯要求；使用前须按本次实验配置分组与数量。模板 CPU 比例为 1 也不是密度实验的推荐值，不能从声明比例直接推导实际密度收益。

## 构建与资源归属

`terraform_config` 生成 Terraform JSON，`env render / plan / apply / destroy` 管理独立工作区。每个环境使用独立 `--workspace`；Terraform state、所有权记录和 kubeconfig 留在私有工作区，不进入版本库或冻结业务计划。kubeconfig 权限为 0600，云凭证由操作者注入。

```bash
compute-bench env render --spec config/environments/tke.json --workspace .local/tke-demo
compute-bench env plan --spec config/environments/tke.json --workspace .local/tke-demo
compute-bench env apply --spec config/environments/tke.json --workspace .local/tke-demo
export CB_KUBECONFIG="$PWD/.local/tke-demo/kubeconfig"
compute-bench env configure --spec config/environments/tke.json --out .local/tke-demo/environment.json
```

以上是命令示例，含创建云资源和写入平台策略的动作；不是执行授权。实际执行前必须明确影响范围、资源归属和已取得的确认。`render` 仅生成配置，`plan / apply` 才访问云 API。已有集群保持 `source=existing`，通过 attach / inspect 接入，不从空 state 重建或接管既有资源。

本模板新建环境指定 `network_type=VPC-CNI`、`cluster_version=1.36.2`，原生节点采用 `native_machine_type=Native` 并映射到节点池 `native.machine_type`。这些是项目示例值，不证明目标地域目前可选；版本不可选时应停止确认，不自动降级或升级既有集群。

VPC-CNI 配置 `service_cidr`，`eni_subnet_ids` 默认取节点子网，不传 GR 模式的 `cluster_cidr`。显式使用 GR 时设置 `network_type=GR` 与 `pod_cidr`。网络、访问规则及资源快照由实际案例独立管理。

生成的资源名称包含 `retain`；超长名称采用稳定摘要缩短。默认按 IP 命名的集群不设置 `host_name_pattern`。原生机器就绪后仍需查询实际展示名并按实验要求设置、回读；主机名、标签或删除保护不能代替资源名称检查。实际云资源身份和命名验收保存在案例批次，不由通用执行器接管。

## 策略配置与检视

资源构建、组件准备和策略下发与测试执行分离。混合环境的 `env configure` 仅为原生节点组生成 NodeQOS、PodQOS、ClusterNodeResourcePolicy；写入前核对所选节点实际类型，并拒绝覆盖不属于本环境的重叠策略。标准节点组不要求运行原生 QoSAgent。

已有环境需预先具备所需 CRD、QoSAgent 和调度组件。`inspect` 回读组件、策略、节点实际类型、压缩状态、节点放大注解及原始 Capacity / Allocatable，准备阶段必须检查实际值与声明一致。测试执行器不切换这些策略。

## 适配器使用面示例

以下专属取值由 `TKEEnvironment.USAGE` 发布；框架只消费[使用面契约](../architecture.md#使用面契约usage-块)，不在执行逻辑中硬编码平台规则。

| 使用面字段 | TKE 示例取值与含义 |
| --- | --- |
| `virtual_resources` | `gocrane.io/cpu`、`gocrane.io/memory`：运行期变化的虚拟资源键，在物理容量漂移检查中排除 |
| `feature_keys` | `kind`、`instance_type`、`compression`、`memory_ratio`、`cpu_ratio`：配对控制字段 |
| `pod_feature_checks` | `compression` 对应 `gocrane.io/memory-compression`；认可 `enable / enabled / true`，核对实际 Pod 注解与节点期望 |
| `effect_factors` | `compression` 要求 `kind=native` 且内存和 CPU 比例均为 1，指标为 `pod_memory_p95` |
| `policy_block_markers` | `Exceed overload threshold`：标记负载保护，不等同物理资源耗尽 |

上述单因素规则只支持满足控制条件的“关闭 / 开启”配对。标准节点与原生节点的差异，或多个策略同时变化的差异，仅作组合观测；不全部归因于内存压缩。节点放大的价值需通过实测 Pod 密度、固定业务节点数与 SLO 验证，不把虚拟容量当物理节省。

## 收尾边界

环境销毁是独立的显式操作，仅管理所属工作区。接入的既有集群不由 `env destroy` 销毁；试验清理只操作本轮受控对象，不删除节点、采集器、系统组件或云资源。

负载、阶段、冻结与判定见[参考测试方案](../test-plan.md)；真正的专项分组、资源需求与验收标准写在案例中，而不是由本 demo 替实际测试作决定。
