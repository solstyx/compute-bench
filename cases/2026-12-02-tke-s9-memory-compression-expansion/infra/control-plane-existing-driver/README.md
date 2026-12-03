# cgroup v1 新控制面准备

只管理新集群和专用内网CLB，不创建节点或访问端点，也不删除旧节点、发压机、网络、QoSAgent或调度器。使用独立新state；空控制面不能作为OS/cgroup或压缩功能通过。

工作节点就绪后再开启内网访问；完整案例中的endpoint显式depends_on普通及两个CXM节点池。输入来自已批准VPC/子网、版本和OS key，Service CIDR与现有网络/集群不重叠。

后续补建节点必须沿用本新集群的state lineage，将完整案例配置和同一参数冻结到同一工作区，核对已有集群/CLB为no-op再新增节点、组件及端点。不能从另一个空state对同名/同一集群apply；不能混用历史1.36 state。kubeconfig仅在端点就绪后私有保存。

旧三池退役需具体清单确认；新测/重测仍必须先提交本次计划并确认。
