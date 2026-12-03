# 在现有集群补齐普通 S9 基线

该目录只管理普通基线池，不管理现有集群、两个 CXM 池、Addon、网络、安全组或密钥。仅用于旧原生基线已退役、无法使用历史状态迁移的现有实验环境。客户从零部署仍使用上一层完整 IaC。

1. 从实时云 API 核验集群及其两组 CXM、节点标签、网络、安全组、密钥和资源归属。确认旧 plain 池及其专用策略已退役，且不存在同名普通池。
2. 将本配置和固定 Provider 锁文件复制到新的私有批次；用实时查询值生成 `private.tfvars.json`。不要复制历史 state 或 plan。
3. `terraform init -input=false -lockfile=readonly`，再生成保存计划。复核只包含 `tencentcloud_kubernetes_node_pool.plain` 的一次 create，数量 4、机型 S9.2XLARGE16、无公网、不自动伸缩。审核通过后应用同一个计划。
4. 回读 pool、CVM 和 Kubernetes Node，确认 4 台 Ready、实际 OS/机型/cgroup、普通节点身份、Node UID 和制品及采集链路。压测前仍需三组正式门禁。

此工作区的 state 是普通池的唯一管理状态，须私有保存。不得用上一层完整配置直接在同一现网执行空 state 的 apply；若之后统一 state，必须先在备份后迁移/导入资源归属并复核零资源替换计划，避免重复创建。
