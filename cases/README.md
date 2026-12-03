# 测试案例

案例绑定一次具体实验；通用框架和通用测试方案不依赖案例目录。执行前按仓库规则提交本次测试计划，经明确确认后才可建环境或开始测试。

当前唯一案例：[TKE S9 原生节点内存压缩与节点放大对照](2026-12-02-tke-s9-memory-compression-expansion/README.md)（广州六区，普通参照/CXM无压缩/CXM压缩1×/CXM压缩2×四组各4台，共16台被测S9；目标TK4/cgroup v1，建设回执见执行记录；本轮不发压）。

## 案例目录约定

- `README.md` / `execution-notes.md`：验证目标、对照范围、验收口径、执行手册与批次状态。
- `environment.json` / `infra/`：节点组、选择器、完整 Terraform 源配置、变量样例及 provider 锁文件。
- `suite.json` / `binding.example.json` / `scripts/`：引用通用负载，显式绑定环境快照、不可变镜像及执行阶段。
- `.artifacts/attempts/<批次>/`：本机私有工作区，保存冻结输入、实用 IaC 和状态、镜像、前置核验、日志、原始证据和报告。远端结果回传至同处，不覆盖旧批次；`.artifacts/` 整体不入 Git。
