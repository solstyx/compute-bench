# 工作负载和压测接口

Java、Go 参考程序和用户工作负载使用同一执行器、资源采集和判定流程。应用不需要实现 Java 专用字段或任何固定路径。

## 参考程序

两套程序分别位于 `workload/java` 与 `workload/go`。提供构建文件和独立计划，共用确定性数据生成规则及 CRC32 校验；默认使用明确记录的 managed heap 数据区。zero 模式每页写入一个非零标记，确保页被真实写入并避免共享零页。

| 接口 | 行为 |
| --- | --- |
| `GET /health` | 程序就绪和版本 |
| `POST /cold/allocate` | 开始完整写入固定数据区，202 接受、409 已开始 |
| `GET /stats` | data_loaded、data_bytes、data_pattern、data_seed、data_crc32 和运行时信息 |
| `GET /work?coldRate=...` | 按比例访问保留数据区并执行计算，返回 ok、hash 和布尔值 touched_cold |

数据量、种子、模式、计算量由环境变量配置，并随计划冻结。Java 的 JVM 参数与 Go 的 GOGC、GOMEMLIMIT、GOMAXPROCS 同样固定。Java/Go 分别跨环境比较，跨语言对比反映实现与运行时的组合效果。

应用实际读取至少一个冷区页才返回 `true`。这是应用访问分类，不证明对应页面在内核中的状态。若将每请求冷区页数设为 0，逐响应标记始终为 false；旧版 /stats 的冷分支计数口径不变。通用 Java/Go 模板默认按 `/touched_cold` 分桶。已有 heap-1g 镜像和计划不修改；要对同一模型采集触冷延迟，需构建新版镜像、使用真实 digest，在计划副本的 HTTP driver 中启用分桶后重新冻结。

## 业务 key 查询

[go-key-lookup.json](../config/plans/go-key-lookup.json) 是独立的固定 QPS 示例，对应 `workload/key-lookup/`。服务启动时按种子生成内存商品目录；默认 65,536 条记录，1,024 个热点 key。约九成请求从热点集合选 key，每 20 个到达槽位有 1 个更新库存，其余只读。每次请求按 key 查找、反序列化记录并生成 JSON 响应；更新替换该记录，有独立的延迟桶。

| 接口 | 行为 |
| --- | --- |
| `GET /healthz`、`GET /dataset/status` | 就绪，以及数据集版本、记录数、热点数和种子 |
| `GET /api/items?key=sku-000000` | 查询指定真实 key；未知 key 返回 404 |
| `POST /api/step?seq=19` | 基于到达序号确定 key 与操作，返回 `item`、`updated`、`hot_key` |

同一目标、同一序号与种子选择相同 key 和操作；并发执行顺序和库存最终状态不靠序号推断。热身与正式窗口各从 0 开始，热身写入保留至正式窗口，所以跨组比较应冻结相同热身和并发配置。丢弃的槽位不会重编号。该负载覆盖单进程、内存目录的读多写少路径，不模拟外部数据库、RPC 或完整生产微服务；热点 key 也不等于内核热页。

## 自定义部署

`workload.deployment.kind` 支持：

- `image`：提供 image、port、command/args、env 和 resources，框架生成独立 Pod。
- `pod_template`：提供 template，或由 freeze 从 manifest 文件内嵌 Pod 模板；原有亲和性与允许节点集合取交集。
- `manifests`：提供 JSON 资源数组或 Kubernetes List，包含一个 Deployment/StatefulSet，以及 ConfigMap、Service、PVC、ServiceAccount 或 NetworkPolicy 等相关资源。
- `existing`：通过 namespace/selector 或 targets 只读接入已有工作负载，不执行副本扩容或资源删除。

受控部署按计划设置资源声明。所有运行镜像要求 immutable digest。跨架构时 image 可以是 amd64/arm64 到各平台 manifest digest 的映射，节点组按架构拆分；执行器选择冻结的对应制品并核对实际镜像。已有 Service 无法逐副本归属流量时，不能发布逐副本密度结论。

`readiness`、`prepare`、`verify` 各自声明 kind：none、http 或 command。HTTP 可配置 method、path、query、headers、body、expect、port、timeout_seconds、poll 和 interval_seconds。准备不需要额外动作时声明 none；密度计划必须提供数据验证。

HTTP expect 包含 status_codes 及可选 json_checks 数组，每个检查使用 JSON pointer 与 equals。全部断言成立才通过，HTTP 200 包装的业务错误同样失败。命令钩子使用 argv 和版本，支持 `{url}`、`{output_dir}`、`{namespace}`、`{context}` 占位符，继承环境连接的 KUBECONFIG，返回码与输出作为准备证据。调用 kubectl 时显式传入 `--context {context}`。

需要预先创建 Secret、配置等前置资源时，使用可选的 `workload.setup` 命令钩子，在独立命名空间创建后、工作负载部署前运行一次。它同样声明 argv 和 version，并使用 namespace/context 占位符；凭证由执行端注入，不写入冻结计划。已有工作负载为只读接入，不运行此钩子。

## 自定义 HTTP

完整示例见 [custom-http.json](../config/plans/custom-http.json)，对应程序位于 `workload/custom/app.py`。它使用 `/healthz`、`/dataset/status` 和 `POST /api/query`，不提供 `/stats`。

驱动配置包含 kind=http、concurrency、timeout_seconds、request 和 success。请求按定义发送，不自动追加 coldRate。动态鉴权头使用 `request.secret_headers: {header: ENVIRONMENT_VARIABLE}`；冻结配置保存引用，不保存凭证值。

可选 `driver.latency_split` 示例：`{"pointer":"/touched_cold","true_label":"cold","false_label":"non_cold"}`。成功响应按实际布尔值分组；字段缺失或非布尔值进入 `unclassified`，失败请求不进入成功分组。离线逐桶验证分组加总等于整体成功直方图；整体 QPS、错误预算和 P99 SLO 不变。报告给出各组样本数和 P50/P95/P99；零样本不产生分位数，少样本的 P99 只供参考，不设独立验收阈值。

可选 `request.sequence_query` 在请求查询串增加指定参数，值为每目标、每窗口从 0 开始的到达序号。它不依赖响应完成次序，且不会覆盖静态 query。旧配置不变。

系统 CPU、内存、OOM 由框架独立采集；应用指标可通过用户数据源适配器关联，不要求程序暴露系统指标。

## 命令驱动

`driver.kind=command` 提供 argv、version 和自定义 request 对象。argv 使用 `{input}` 和 `{output}` 文件占位符。可执行示例为 `python3 -m workload.custom.driver --input {input} --output {output}`，示例 request 为一个 HTTP 驱动定义；其他协议在适配器中调用对应工具。

输入 JSON 包含 schema_version=1、targets、settings、request。targets 含 id、url、pod_uid、node、namespace；settings 含 qps、scope、duration、warmup、start_at，同一试验的全部端点共享正式窗口。

输出 JSON 包含 schema_version=1、driver、request_sha256、window、target_qps、qps_scope、targets。window 为 start/end/duration_seconds（Unix 秒）；每个 target 包含原 id/url/pod_uid、counters、success_qps、latency_histogram 和 failed_histogram。

request_sha256 对内置 HTTP 驱动为整个 driver 定义的规范 JSON 摘要；对命令驱动为输入 request 对象的摘要，使用 `compute_bench.common.digest` 计算。执行和离线复核均核对该摘要与冻结计划一致。

counters 为非负整数，关系如下：

```text
scheduled = started + dropped
started = success + errors + after_window_success + after_window_errors
```

scheduled 为固定速率窗口应产生的请求数，不能因响应变慢而缩小。success/errors 是窗口内完成结果；收尾单列。直方图覆盖正式窗口内开始请求的全部最终结果。直方图键为 `ceil(log1p(latency_ms) * 1000)` 的整数字符串，值为计数，分别对应成功和失败请求；延迟包含调度等待。

success_qps 严格等于窗口内 success / duration_seconds。可附 latency_total_ms、latency_max_ms、timeline、client 和失败分类；框架核对窗口、身份、计数、直方图及目标流量。工具退出码为零不代表业务达标。

## 指标源

默认 node_agent 在选定节点读取 host proc/cgroup，返回 schema_version、time、boot_id、node 和以 Pod UID 索引的 pods。兼容 JSON 数据源可通过 metrics_source.url_template 替换 URL，支持 `{node}`、原始 `{internal_ip}` 和自动给 IPv6 加方括号的 `{internal_host}`；默认用 `{internal_host}`，框架追加 pod_uid 查询参数。安装内置采集器时默认保持 IPv4 监听；IPv6 节点可设置 `metrics_source.bind_address` 为 `::`。定制采集源可提供 `cpu_model`、`cpu_logical_count`、`memory_total_bytes` 作为同规格证据。

node 必需字段为 memory_total_bytes、physical_used_bytes、memory_available_bytes、cpu_seconds，boot_id 为稳定启动标识。每个 pod 必需 memory_bytes、memory_limit_bytes、cpu_seconds、oom_kills；RSS、working set、major_faults、swap 和平台专属诊断计数器按能力附加。CPU 单位为累计秒，内存为字节，time 为 Unix 秒。字段不可用用 null 表示。

已有 Prometheus 使用 kind=prometheus、url、freshness_query 和 queries.node/queries.pod 映射。每条查询返回唯一序列；模板变量使用 `<node>`、`<internal_ip>`、`<pod>`、`<namespace>`、`<pod_uid>`，避免与 PromQL 花括号混淆。freshness_query 返回实际抓取年龄秒，超过 max_age_seconds 拒绝采样。queries.node.boot_id 可映射节点启动时间。

缺失物理数据、窗口不完整或缺少 OOM 证据保持 inconclusive。调用者提供的应用统计不能替代系统证据。

命令 argv 按启动 compute-bench 的工作目录执行，使用已安装模块或绝对路径；配置引用字段（plan_ref、environment_refs、output、manifest）相对于各配置文件解析。
