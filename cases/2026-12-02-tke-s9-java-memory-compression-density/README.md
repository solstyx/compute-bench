# TKE S9 Java 内存压缩与密度验收案例

**仅测Java。** 固定使用选定的Java workload：每Pod 1 GiB cache-records，热10%／冷90%，coldRate=0，每Pod 200 QPS，预热40分钟、计量3分钟。

当前默认推进余下Java 1×／2×单节点密度，4至13Pod逐档增加。density-only须显式传入经本次复核批准的私有压缩参考，不重复对应压缩对照；同批完整测试显式选full，重新做关闭／开启对照后再进入密度。full不包含环境建设或制品重建。

| 用途 | 唯一入口 |
| --- | --- |
| 计划、门禁、恢复和报告 | [TEST-PLAN.md](TEST-PLAN.md) |
| 输入准备、单档执行、复核和配对 | [case.py](case.py) |
| 业务参数、采样与单节点阶梯 | [plans/java.json](plans/java.json) |
| 实际源码与构建 | [ComputeWorkload.java](workload/ComputeWorkload.java) · [Dockerfile](workload/Dockerfile) |
| Java制品指纹 | [workload-lock.json](workload-lock.json) |
| 压缩前置参考 | prepare时显式传入私有配置；只封存到本批，不作为仓库文件 |
| 既有环境与组件要求 | [environment.json](environment.json) · [environment-contract.json](environment-contract.json) |
| 权威环境管理与连接 | [case_environment.py](case_environment.py)；case.py environment只读解析本案例.environment/ownership.json |
| 官方发行基线 | [release.json](release.json) |
| IaC | [infra/main.tf.json](infra/main.tf.json) · [变量](infra/variables.tf) |

复用16台S9和1台发压机，业务只用三台Java专用节点。沿用已验证的名单撤销修复版qos-agent，不标成纯官方发行版；结束恢复官方组件。

Java源码及固定制品摘要是本案例测试输入，不代表已完成正式验收。Dockerfile提供构建方式，但重建不保证产出相同digest；续测使用经校验OCI归档中的原镜像。探索阶段记录只保留在私有批次中，不纳入仓库或充当正式验收结论。

源码、权威环境和全部历史资料统一在本案例。环境索引.environment/ownership.json的相对路径以本案例根目录为基准；case.py environment只读列出既有state、变量、kubeconfig及SSH密钥入口，不运行Terraform。prepare封存环境文件指纹、资源身份和源码；run-one校验后自动绑定权威kubeconfig，缺项、身份漂移或错误连接变量直接拒绝，不初始化空state。

私有参考的attempt_ref只允许指向本案例.artifacts/attempts中的其他批次。历史原件保持原字节，复算从封存源码归档识别原案例名，在一次性独立副本中兼容旧布局，不依赖第二个永久案例。旧批缺少新版输入结构时只用自己的封存版本，不补用当前配置。

审批、证据记录、归档与资源保护要求见[仓库规范](../../AGENTS.md)。

## 密度能力归属与抽回位置

密度引擎是[框架能力](../../compute_bench/ladder.py)，不是本案例专属。通用迁移对照见[架构标注](../../docs/architecture.md#抽回框架的位置)。

- 框架：单档绑定与通用证据校验、连续阶梯推进、有效边界停止、双臂顺序和容量增益上下限。
- 本案例：[density.py](density.py)只选择Java／1×／2×、固定阶梯和预算，校验S9/CXM平台证据并接入压缩前置门禁；不包含通用容量算法。
- 源码标注：框架的FRAMEWORK LIFT是抽回位置；案例的FRAMEWORK DELEGATION是委托点；CASE ONLY是实验保留职责。
