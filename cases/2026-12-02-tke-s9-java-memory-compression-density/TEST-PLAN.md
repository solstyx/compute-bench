# TKE S9 Java 内存压缩与密度验收

## 目标与范围

使用固定 Java 缓存负载和镜像，测量开启内存压缩的净节省，并比较开启压缩时 CPU 和内存可调度系数为 1× 与 2× 的单节点承载量。

| 执行范围 | 起点与门禁 | 本批测试项 |
| --- | --- | --- |
| 余下测试（默认density-only） | 显式传入私有压缩参考，复核其有效性及当前条件，再完成三节点准入 | 1×与2×密度阶梯，最多20档；不重复符合本次准入条件的参考压缩对照 |
| 同批完整测试（full） | 新批独立执行关闭／开启对照，净节省≥30%后进入密度 | 2项压缩＋最多20档密度；不借用历史结果 |

full仅表示在既有环境、固定制品上完成本批压缩对照及密度阶梯，不负责创建集群、节点、发压机或重新构建镜像。环境建设与制品制作不属于本入口的测试范围。

density-only 使用经本次复核批准的压缩参考。报告分别列出参考批次的压缩数据和当前批次的密度数据。

密度执行与容量判定复用[框架ladder模块](../../compute_bench/ladder.py)，本案例仅提供Java参数、平台证据和压缩前置门禁；[抽回位置对照](../../docs/architecture.md#抽回框架的位置)。

唯一入口：[case.py](case.py)。唯一业务与阶梯配置：[plans/java.json](plans/java.json)。只允许已确认范围内每个选中档位运行一轮，不自动重跑、扩档或调整配置。

## 固定workload

| 参数 | 配置 |
| --- | --- |
| 语言／数据模式 | Java／cache-records，256字节结构化缓存记录，含按种子生成的记录标识 |
| 数据／种子 | 每Pod完整写入1 GiB／DATA_SEED=1 |
| 热区／冷区 | 10%／90%，HOT_PERCENT=10 |
| 业务访问 | 每请求热页16页；预热及计量coldRate=0，显式冷页访问增量必须为0 |
| 计算量 | WORK_ITERATIONS=2048 |
| JVM | -Xms128m -Xmx1536m -XX:+UseG1GC |
| requests／limits | CPU250m、2Gi／CPU1、2Gi |
| 发压 | 每Pod 200目标QPS，每目标并发4，超时5秒，有界队列不变 |
| 压缩对照（仅full） | 每组4Pod，800目标QPS |
| 单节点密度 | 4至13Pod逐个增加，800～2600目标QPS；两臂均开启压缩等级1 |
| 时间窗口 | 冷却360秒，准备超时600秒，持续目标QPS预热2400秒，计量180秒 |
| 采样 | 5秒周期，最大有效缺口15秒 |
| 发压末尾保护 | arrival_guard_seconds=0.1；保持总请求数和完整窗口分母，真实掉单仍失败 |

固定镜像：retain-bench.local/java@sha256:86f4227b616087f087e92c2a46bce12f973178f9920d66ca01e5cf29d8ef1ab2。

实际Java源码原字节保存在[workload/ComputeWorkload.java](workload/ComputeWorkload.java)，制品指纹见[workload-lock.json](workload-lock.json)；压缩参考配置由操作者通过--compression-reference显式传入，只封存到私有批次。镜像引用是既有环境的运行时身份，不是公开下载地址；准备时从经校验OCI归档导入并核对digest。重新构建的不同镜像不能冒充同一固定制品，须重新冻结并完整验收。

冷热比例是业务参数，不直接等于可卸载物理冷页。全量重读只在独立功能探针执行，业务预热与计量阶段禁止主动重读。

## 环境与组件

复用广州六区现有TKE、16台S9.2XLARGE16和1台S9.4XLARGE64独立发压机，不新增、删除或缩容云节点，未使用节点保持原状。

| 用途 | 压缩 | CPU／内存系数 | 专用节点 |
| --- | --- | --- | --- |
| 关闭组（仅full计量，两种范围均核验功能） | 关闭 | 1×／1× | 10.218.0.127 |
| 开启组及1×密度 | 开启 | 1×／1× | 10.218.0.107 |
| 2×密度 | 开启 | 2×／2× | 10.218.0.138 |

- Kubernetes1.34.1、TencentOS Server3.1 TK4、cgroup v1／cgroupfs、CXM原生节点。启动前核实硬件、内核、运行时、MemTotal、UID、背景负载和网络路径。
- 计划物理MemTotal为15,849,620 KiB；两臂共同的节点不可用内存峰值预算为14,607,009,792字节，即物理MemTotal的90%。2×臂仍使用同一物理分母。
- 环境要求、测试节点与组件覆盖以[environment-contract.json](environment-contract.json)为唯一门禁来源；[release.json](release.json)只记录官方基线。本次选用名单撤销修复版qos-agent，实际amd64 manifest为sha256:029472c950e1c632bd2f24c807c5ef7d1e9811bb22246ca897f289fadcaf36c0。UMRD v1.8.7、crane-agent v1.7.5匹配官方摘要。结果标注custom-repair-not-official，不将修复版写成官方发行物。
- 准备时冻结12个受管Pod原UID、节点、容器、Ready和重启计数，保存DaemonSet模板及更新策略。先在10.218.0.107核验，随后逐个切换qos-agent容器。只允许经确认的12个既有受管Pod；UMRD、crane-agent、QoS策略和调度器配置不变。影响超范围或600秒内未收敛即停止留证。
- 两条密度臂核对default-scheduler与Crane extender健康、配置及实际调度事件，记录CPU／内存实测系数1／1和2／2、原始Allocatable、其他Pod requests、调度水位线和背景物理占用。虚拟调度资源不等于物理容量。
- 收尾按原UID恢复官方镜像，核验12/12 Ready。禁止手工改写UMRD名单或绕过功能门禁。

## 执行步骤

1. **准备与确认。** 导出本次三节点环境与12个受管Pod实际影响清单，固定Java制品和执行范围。prepare离线封存业务计划、环境契约、官方基线、参考证据配置及执行源码；执行前按[仓库测试审批规则](../../AGENTS.md#测试必须先确认)确认本次计划。
2. **本地回归。** 在隔离源码副本验证通用发压末尾保护和框架通用单档选择、越档拒绝、容量上下限与本案例Java绑定、源码漂移及平台门禁委托。制品准备仅构建本案例固定的Java源码。首次失败停止，重跑另行确认。

~~~sh
python3 -B -m unittest tests.test_ladder tests.test_extension_points tests.test_suite tests.test_scoring tests.test_resource_failures
PYTHONPATH="$PWD:$case_dir" python3 -B -m unittest discover -s "$case_dir" -p 'test_*.py'
~~~

3. **功能准入。** 按确认范围切换修复版，在三台目标节点串行运行独立单Pod探针。分配1 GiB并冻结初始CRC，关闭组未登记且实际压缩量为零，开启组登记且实际压缩字节大于零；单探针最多等600秒。首次主动触冷及一次全量重读须HTTP200、ok=true、字节数正确、CRC一致、原UID／容器／重启数不变。按UID删除后最多等90秒核实Pod、cgroup及两份UMRD名单条目消失、其他条目保持。缺证或撤销失败停止。
4. **压缩准入。** density-only核对显式传入的私有参考归档、冻结配置、两项review及原始平台证据；Java镜像、业务参数、预热／计量时长、组件、集群及关闭／开启节点UID一致。参考与当前业务、计量条件须一致；若arrival_guard_seconds不同，私有参考配置必须声明arrival_guard_change的from／to并由本次批准，其他参数不得变化；旧结果不替代本次修复验证。full顺序执行关闭、开启各4Pod，完成正式计量及清理，再算同批净节省率；低于30%照实报告，不进密度。
5. **Java 1×密度。** 4至13Pod逐档重建、冷却、预热和计量。上一档业务、平台、清理均放行才进下一档。首个有完整证据的调度资源不足或计量期业务SLO／物理预算越线，封存为容量边界并结束该臂。
6. **Java 2×密度。** 1×边界或13档通过且已清理复核后，以同workload执行2×臂。共同通过的相同副本数档位须可比，实际成功QPS差异≤2%。发压掉单档不作为容量边界。
7. **收尾和交付。** 按UID清理临时namespace、Pod和配置，保存双名单撤销及节点恢复证据；恢复官方组件并核验原身份与Ready。完整回传新批绑定、摘要、原始样本、平台／调度／清理证据、结果包和报告，核对归档及逐文件校验。临时私有COS对象确认回传后按本批前缀清理。两臂边界完整或说明触顶下限后交付Java完整报告。

预热不合格、掉单、采集缺口、OOM／驱逐／重启、保护中止、错节点、身份／策略漂移及清理残留均为不完整或安全中止，不算容量边界。中止仍须清理并出具阶段报告；重跑或实质调整重新确认。

## 执行入口与证据

从仓库根目录运行Python3.10+，设置PYTHONPATH="$PWD:$case_dir"。源码、私有环境及全部历史批次只保留在当前案例。prepare只生成输入，不访问集群、不批准或启动测试；先校验本案例.environment/ownership.json，以案例根目录解析权威文件，冻结全部已有.tf／.tf.json、provider锁文件、变量及连接资料的指纹、state lineage／serial和完整受管资源身份。IaC文件新增、删除及内容变化均拒绝续用该批绑定；缺失的历史provider锁不以当前文件补写。缺索引、缺文件、空state或身份不匹配直接拒绝。

case.py environment只读显示唯一环境管理入口，既有主state与发压机state分别留在其权威工作目录，不复制为第二套有效state。主变量文件中的冻结SSH公钥绝对路径不改写；后续经批准的Terraform操作使用environment输出的variable_overrides.ssh_public_key_path覆盖为本案例实际路径，并显式使用输出的state和variables。禁止对本案例调用通用provision创建空workspace；本入口不运行Terraform，不自动init、plan、apply或destroy。

run-one的CLI与Python入口都重新校验完整批次准入、所选Java项、冻结环境指纹和准入集群UID，临时设置权威CB_KUBECONFIG，结束后恢复原进程环境。若外部CB_KUBECONFIG指向其他文件，直接拒绝；环境快照的connection_ref和context也须匹配冻结绑定。实际环境和组件准入仍须本批原始证据，管理索引中的历史状态不能代替实时复核。

参考记录的attempt_ref相对当前案例目录解析，只允许本案例.artifacts/attempts中的其他批次。历史原件和归档内路径不改写；封存源码归档确定原案例名，复算在一次性独立副本中保留原布局，无永久旧目录和链接到原件的可写视图。private_reference是操作者显式提供的私有JSON路径，不是仓库默认文件；density-only缺少或结构不完整的参考输入时拒绝准备，full不允许带该输入。参考须包含合法批次名、批内相对路径、三个SHA-256摘要、复算函数名与结果路径。历史复算临时副本由父进程回收，正常结束、错误及子进程超时都不留下有效副本；历史封存脚本所需Python版本按其实际要求选用。

~~~sh
# 只读查看权威环境入口；不访问云端、不创建资源
python3 -B "$case_dir/case.py" environment
# 余下测试：只准备20个Java密度档
python3 -B "$case_dir/case.py" prepare "$attempt" --scope density-only --compression-reference "$private_reference"
# 同批完整测试：显式选full，不得对已有批次切换范围
python3 -B "$case_dir/case.py" prepare "$attempt" --scope full
# 以下仅在确认及准入完成后执行
python3 -B "$case_dir/case.py" next "$attempt"
python3 -B "$case_dir/case.py" run-one "$attempt" "$step"
# 复核平台、调度及清理原始证据并写入review后执行
python3 -B "$case_dir/case.py" verify-item "$attempt" "$step"
python3 -B "$case_dir/case.py" compare "$attempt"
~~~

两个prepare示例是互斥选择，不得顺序对同一批次执行。full的有效压缩对照低于30%时，compare仍输出实测压缩结果，将密度标为未启动，不给容量结论；不得将不达标结果当成密度准入。一个run spec只绑定一个场景、一个节点及一个副本数，stop_on_incomplete=true。每次只启动next返回的一项。

- selection.json固定plan_id=s9-java、execution_scope和inputs_sha256；frozen/case-inputs.json保存业务模板、环境契约、官方基线、业务制品锁、参考证据配置、environment_binding及执行源码摘要。environment_binding只含权威文件相对路径／摘要、连接引用和资源身份，不含state全文、凭据或密钥内容。执行源码、业务配置和Java源文件归档为artifacts/source.tar.gz；私有参考配置仅在本批冻结输入中保存。
- 后续next、run-one、verify-item和compare只消费本批冻结输入。执行代码摘要漂移或缺少冻结输入时明确拒绝；旧批只能用各自封存源码复算，不能补用当前模板或适配器默认值。
- admission.json使用[仓库证据记录要求](../../AGENTS.md#证据记录与复核)，并含本案例的plan_id、execution_scope、inputs_sha256、addon_version、support_level、cluster_uid、三个node_uids、images.java和三个组件实际manifest。
- contract_evidence引用本批环境契约复核原件；该原件的nodes按三个测试节点名映射到各自原始记录。每个记录包含原始Kubernetes Node对象node、受管组件Pod原件component_pod，以及cgroup_version、cgroup_driver、native_mode、runtime_compression。门禁从组件Pod原件核对节点绑定、UID、Ready和三个容器的实际imageID，不只相信admission内填写的摘要。门禁核对节点UID、kubelet版本、OS、内核、cgroup和压缩能力，再按冻结环境契约核对实际组件摘要；不接受只有passed而没有原件的声明。
- 官方组件的Pod状态若记录镜像索引摘要，component_runtime须同时保留节点上的索引与平台manifest原字节，以及对应CRI容器和镜像检查的身份字段。门禁按冻结发行基线核对两个摘要、linux/amd64平台选择及正在运行的原容器。修复版qos-agent仍须直接报告本次固定的manifest摘要。
- 两个密度环境分别绑定java-compressed、java-amplified；density_environment_sha256按这两个键记录环境内容摘要。环境快照必须携带完整usage规则，执行与离线判定不从当前适配器补缺字段。
- density-only另含compression_reference：本批参考复核记录，以及attempt_ref、bundle_root_ref和archive_sha256。摘要必须匹配准备时显式传入并冻结的私有参考配置；该配置包含schema_version=1、attempt、archive_sha256、bundle_root_ref、replay_script／replay_script_sha256、source_archive／source_archive_sha256、replay_function、result_path，以及发生发压保护变化时的arrival_guard_change。门禁使用锁定的历史复算脚本与源码归档独立复算原批次。当前规则不直接重算旧结果包。
- 单档review按仓库要求绑定原始证据和结果包；本案例另记录outcome及observed_ratios.cpu／memory。平台、调度和原UID清理均核对后才允许进下一档。

归档、保密、资源归属和审批要求只在[仓库规范](../../AGENTS.md)维护；本计划只定义上述Java实验绑定和门禁。

## 验收与报告

- 每Pod成功QPS≥190、P99≤100ms、错误率≤0.1%、掉单为零；Pod和节点内存余量≥10%，无OOM、驱逐、重启或必要证据缺口。
- 预热与计量分别保存发压原件，核对请求守恒及逐Pod访问计数，显式触冷请求和冷页访问增量为0。全量重读仅探针执行。
- 压缩主指标为四个独立Pod cgroup内存P95之和，净节省=(关闭−开启)／关闭。另列节点不可用内存及物理占用的字节差、比例和分母；ZRAM原始量或压缩率不替代净节省，不重复扣减分配。
- 密度逐档报告 Pod 数、吞吐、最差 Pod P99、节点不可用内存峰值与物理预算、失败原因。两臂均有已复核的容量边界时，按最高通过 Pod 数计算增益 `(N₂ₓ − N₁ₓ) / N₁ₓ`。已确认 1× 边界且 2× 只得到通过档时，按 2× 的最高通过档报告增益下限。多承载至少 1 个达标 Pod 即证实增益。13 Pod 档通过时只报告至少 13 Pod。
- 最终报告区分已批准的参考证据与本批Java密度、固定workload及完整证据。长期生产容量、最少集群节点数及客户从零独立执行不在已验证结论内。

## 预热与计量

2400秒预热持续发送目标QPS，让JVM运行态及冷页识别／压缩过程进入可测状态，不是无负载等待，预热样本保留。本计划采用固定时间条件，不宣称已验证最短预热时长或每档完全收敛。随后180秒才用于正式计量，不挑选最有利窗口。

360秒冷却位于前档清理后的准备阶段，降低前档残留干扰，与预热用途不同。缩短预热、改成稳定性触发或沿用前档Pod会改变本计划冻结条件，须独立验证，不在本轮悄悄改变。

固定窗口上限：余下20档16小时20分钟；同批完整22项17小时58分钟，另计组件、探针、部署、复核和回传。各臂出现完整证据的容量边界即停止升档，不必跑满上限。

## 交付摘要

以下专项验收结果截至 2026 年 12 月 5 日（北京时间），每 Pod 的目标负载为 200 QPS。

- **压缩节省 31.19%，达到 30% 门槛。** 独立压缩对照批次 `20261204T112744-s9-java30-r7` 中，四个 Pod 的 cgroup 内存 P95 之和从 4.67 GiB 降至 3.21 GiB。开关两组均约 800 成功 QPS，最差 Pod P99 约 42 ms。该批仅作为密度批次的压缩准入参考，发压末尾保护为 0，后续密度批采用 100 ms。
- **压缩开启时，单节点达标容量从 6 Pod 提升至至少 10 Pod，增益至少 66.7%。** 密度批次 `20261204T192302-s9-java-density-r2` 中，1× 的 7 Pod 档触达可调度内存边界，2× 的 10 Pod 档通过并达到 2,000 成功 QPS。2× 的 11 Pod 档预热掉单，未进入正式计量，12 和 13 Pod 未执行。2× 的容量上限待测。
- **本次结果用于专项验收。** 每档正式计量为一轮 3 分钟，未出 Worker 选型总分或排名。完整评估报告可在密度批次的 `reports/REPORT.html` 查看，压缩参考的原始批准、归档和复算版本由同批 `references/r7-reviewed.json` 锁定。
