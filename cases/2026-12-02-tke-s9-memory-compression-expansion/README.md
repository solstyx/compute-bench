# S9 内存压缩测试案例

[查看测试计划与验收标准](./TEST-PLAN.md)

在热数据占 20%、冷数据占 80% 的相同负载下，分别验证 Java 和 Go 的内存压缩净收益。另在压缩开启时，对比 CPU 和内存均为 1× 与均为 2× 的单节点承载能力，从 4 个 Pod 起，每档增加 1 个，最多 13 个。

| 用途 | 仓库文件 |
| --- | --- |
| 等负载压缩对照 | [Java 负载配置](./plans/java.json) · [Go 负载配置](./plans/go.json) · [压缩对照执行与复核脚本](./qualification.py) |
| 单节点容量对照 | [密度阶梯配置](./plans/density.json) · [逐档执行与容量重算脚本](./density.py) |
| 环境与组件 | [节点组定义](./environment.json) · [运行环境要求](./environment-contract.json) · [官方组件版本与镜像摘要](./release.json) |
| 基础设施配置 | [Terraform 主配置](./infra/main.tf.json) · [变量定义](./infra/variables.tf) · [变量填写样例](./infra/private.tfvars.example.json) |

复用现有 16 台 S9 被测节点和 1 台独立发压机。执行前按测试计划冻结业务镜像和实际影响范围，经确认并通过准入检查后再运行。

**仅限本地：** `.environment/ownership.json` 是操作者的私有环境索引，不随仓库分发。实际 Terraform state、私有变量、密钥和连接信息也不入库。接管现有环境须使用原有 state，不要从空 state 重建。
