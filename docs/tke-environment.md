# TKE 环境构建

资源生成器为 `compute_bench/tke.py:terraform_config`，入口为 `compute-bench env render/plan/apply/destroy`。环境参数样例见 [tke.json](../config/environments/tke.json)。

每个环境使用独立 `--workspace`，渲染 main.tf.json，保存 Terraform state、所有权记录和权限为 0600 的 kubeconfig。资源构建支持普通及原生节点池，组件和节点策略配置与测试执行分离。

新建集群默认使用 `network_type=VPC-CNI`、`cluster_version=1.36.2`；原生节点默认采用资源托管模式（`native_machine_type=Native`，映射到节点池 `native.machine_type`）。VPC-CNI 必须配置 `service_cidr`，容器子网 `eni_subnet_ids` 默认使用节点子网，也可显式指定；不传 GR 模式的 `cluster_cidr`。显式使用 GR 时需设置 `network_type=GR` 和 `pod_cidr`。通用配置样例见 [tke.json](../config/environments/tke.json)。具体实验的独立网络、访问规则和资源快照放在 [案例目录](../cases/README.md)，不由通用渲染器自动接管。

`1.36.2` 是本项目指定的创建版本，目标地域实际可选性待创建前查询确认；不可选时停止并确认，不自动降级。上述默认值仅用于新建环境，不升级或重建现有集群，也不覆盖已有 Terraform state / 专用工作区配置。原生模式定义见[官方创建参数说明](https://cloud.tencent.com/document/product/457/78198#description)。

新建集群、节点池、引导 CVM 和普通节点 CVM 的资源名称均包含 `retain`；超长名称使用稳定摘要缩短，节点池名称不超过 25 字符。默认按 IP 命名的集群禁止设置 `host_name_pattern`，资源生成器不传该参数；hostname 也不等于云机器的 `DisplayName`。原生机器就绪后必须查询实际名称，用 TKE `ModifyClusterMachine.DisplayName` 配置包含 `retain` 的展示名，并回读确认；NativeCVM 还需核对对应 CVM 实例名称。标签和删除保护不能代替资源名称检查。

混合节点环境中，`env configure` 只为原生节点组生成 NodeQOS、PodQOS、ClusterNodeResourcePolicy，且在写入前核验所选节点的实际类型；普通组不要求运行原生 QoSAgent。实际节点放大注解与原始 allocatable 分别记录。使用已有 TKE 集群时保持 source=existing，并提前准备所需 QoSAgent、CRD 和原生调度器。