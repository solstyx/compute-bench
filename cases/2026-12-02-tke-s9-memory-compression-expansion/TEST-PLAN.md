# S9 压缩净收益与节点放大承载能力验收（热 20%／冷 80%）

## 目标与执行范围

在相同负载、运行栈和SLO下，对比CXM原生节点关闭与开启内存压缩后的实际内存净占用。Java、Go分别判定，Pod与节点收益分别列示。Pod净收益30%为待实测目标，不保证必达。

第二项目标是在压缩均开启时，对比单节点 CPU／内存均为 1× 和均为 2× 的实际业务承载能力。每 Pod 保持 200 QPS，分别报告 Java、Go 在相同物理余量和业务 SLO 下的最高通过档、首个失败档、成功 QPS 和可证实的增量。

本次包括官方组件恢复、本地回归、六次功能探针、下表前四项等负载测试和后四组密度阶梯。全部串行，每个选中档位只运行一轮。计划确认后按顺序放行；旧批次保留，任何重跑或扩档另行确认。

| 顺序 | 语言 | 对照组 | 压缩 | CPU／内存放大 | 专用节点 |
| --- | --- | --- | --- | --- | --- |
| 1 | Java | native-plain · CXM无压缩基线 | 关闭 | 1×／1× | 10.218.0.127 |
| 2 | Java | compressed · CXM压缩实验组 | 开启 | 1×／1× | 10.218.0.107 |
| 3 | Go | native-plain · CXM无压缩基线 | 关闭 | 1×／1× | 10.218.0.139 |
| 4 | Go | compressed · CXM压缩实验组 | 开启 | 1×／1× | 10.218.0.56 |
| 5 | Java | compressed · 单节点密度 | 开启 | 1×／1× | 10.218.0.107 |
| 6 | Java | amplified · 单节点密度 | 开启 | 2×／2× | 10.218.0.138 |
| 7 | Go | compressed · 单节点密度 | 开启 | 1×／1× | 10.218.0.56 |
| 8 | Go | amplified · 单节点密度 | 开启 | 2×／2× | 10.218.0.14 |

## 环境与组件

- 复用现有16台S9.2XLARGE16被测节点和1台S9.4XLARGE64独立发压机；本批仅在上述六个专用节点部署业务。
- Kubernetes 1.34.1、TencentOS Server 3.1 TK4、cgroup v1、cgroupfs、资源托管原生节点CXM。
- 原四台节点的 CPU 为Intel Xeon 6981E-C；内核为5.4.241-19-0025.17_plus，OS可见MemTotal为15849620 kB。新增两台放大节点取自现有环境快照。开测前对六台重新核对 CPU 型号／核数、内核、OS 可见 RAM、运行栈、网络路径和组件摘要，冻结节点 UID 与实际背景负载；配对条件不符即停止。
- 2026-12-03 对本集群只读查询，`DescribeAddon` 返回 QoSAgent 1.1.23，`DescribeAddonValues` 的默认值及配置值均为 offline-scheduling-agent v1.8.11、UMRD v1.8.7、crane-agent v1.7.5。已从腾讯镜像仓库匿名读取三组 manifest，逐字节核对索引、linux/amd64 子清单及配置块的 SHA-256。仓库、标签与两级摘要见 [release.json](release.json)。客户入口为 TKE 控制台目标集群的组件管理；开测前再次核对该集群的发行组合及运行时解析结果。[腾讯云组件使用说明](https://cloud.tencent.com/document/product/457/102456) · [Addon 默认值接口](https://cloud.tencent.com/document/api/457/94182)
- 仅准备阶段可通过现有 `qosagent` Addon 恢复上述三份发行物，并允许它的 `kube-system/qos-agent` DaemonSet 控制器自然替换受管 Pod。拟议上限为本案例 native-plain、compressed、amplified 三组各 4 台原生节点。案例快照的 DaemonSet 期望和就绪副本均为 12。业务和功能探针仍只使用表中的六台节点。
- 变更前从有集群访问权的发压机只读导出 Addon 当前值与默认值、DaemonSet UID、选择器、模板、更新策略、Pod owner UID 和实际节点 UID 清单；与上述三组节点逐一比对，记录当前可用数、每个容器实际镜像、预期差异、负责人和故障中止处置。把实际影响清单、恢复方式和业务镜像摘要附到本次执行确认。若选择器会覆盖清单外节点、涉及调度器或其他对象、需要修改 QoS 策略，先停止并重新划定范围。已经运行目标摘要时跳过滚动操作。
- 恢复过程中监视受管 Pod 的 Ready、重启数、DaemonSet generation 和不可用副本；影响超出冻结更新策略、出现未预期替换或 600 秒内未收敛，立即停止后续操作并留证。全部恢复后逐容器核对运行时解析出的 amd64 manifest 与发行清单，检查原有策略和名单。手工删除组件 Pod、滚动重启及故障后自行回切均不在此变更范围。已知名单撤销问题须经本次门禁实测。
- 关闭组NodeQOS／PodQOS显式关闭压缩，原生组件保持健康；开启组使用现有compressionLevel=1、Tiny及冻结回收参数。恢复核实后的官方发行组件后，不修改压缩算法、回收阈值、限速或名单；若实际发行组合与上述候选不同，先更新计划并重新确认。

## 固定业务参数

| 参数 | 配置 |
| --- | --- |
| 数据量 | 每Pod 1 GiB |
| 数据模式／种子 | records／1 |
| 热区／冷区 | 20%／80%，HOT_PERCENT=20 |
| 每请求热页访问 | 16页 |
| 每次触冷请求冷页访问 | 32页 |
| 触冷概率 | coldRate=0.01 |
| 计算量 | WORK_ITERATIONS=2048 |
| Pod数／目标负载 | 每 Pod 200 QPS。压缩对照固定 4 Pod，共 800 QPS；密度每档 4 至 13 Pod，共 800 至 2600 QPS |
| requests | CPU250m／memory2Gi |
| limits | CPU1／memory2Gi |
| Java运行时 | -Xms128m -Xmx1536m -XX:+UseG1GC |
| Go运行时 | GOGC=100、GOMEMLIMIT=1536MiB、GOMAXPROCS=1 |
| 发压并发／请求超时 | 每目标并发4，超时5秒；现有有界队列不变 |
| 冷却／准备超时 | 360秒／600秒 |
| 无负载收敛 | 0秒 |
| 持续目标QPS预热 | 1200秒 |
| 计量窗口／轮数 | 180秒／1轮 |
| 采样周期／最大缺口 | 5秒／15秒 |

冷热区是业务数据访问配置，不直接等同于实际工作集或可卸载物理冷页。仅资源声明或虚拟地址预留不计作可压缩物理内存。两组使用相同语言源码、镜像digest、数据内容、访问参数、资源限制、发压队列与采样实现。

## 执行步骤

1. 在变更或测试前完成上述只读核验。使用从本次 Java／Go 源码构建的 linux/amd64 业务镜像，记录构建输入、两个业务 digest、制品和校验和。两组使用同一语言的同一镜像。将实际影响范围、制品和测试步骤一并提交确认；以下步骤仅在批准后执行。
2. 为本次分配唯一的 `.artifacts/attempts/<attempt>/`，在本地和独立发压机分别准备同一份工作区，记录并比对框架、工作负载、案例入口和依赖的校验和。先完成本地回归，再恢复组件。回归命令为 `python3 -B -m unittest tests.test_configuration tests.test_suite tests.test_calibration tests.test_resource_failures tests.test_memory_budget tests.test_workload_calibration.WorkloadCalibrationTests.test_records_crc_and_real_http_access_counters`。另在同一隔离副本执行 `PYTHONPATH="$PWD" python3 -B -m unittest discover -s cases/2026-12-02-tke-s9-memory-compression-expansion -p test_density.py`，验证单档选择、越档拒绝和容量下限报告。本地回归可单独提交确认并提前执行。使用隔离的本地源码副本，执行 `bash scripts/build-workloads.sh` 后运行上述命令；最后一项向本机 Java 和 Go 工作负载发送回环请求。验收要求全部用例通过、进程退出并回收临时目录，日志和源码摘要保留到新批次。首次回归失败即停止；同一批次后续使用相同字节时沿用该次已批准的回归记录。
3. 在发压机为每种语言的 native-plain、compressed 和 amplified 各建一个独立探针 Pod（共六次串行），绑定专用节点、冻结镜像和策略标签。保存 Pod UID、节点、容器 ID、restartCount 和 `GET /stats` 的初始 CRC（须先 `POST /cold/allocate` 并等到 data_loaded=true、data_bytes=1073741824）。在同一 UID 的 Pod cgroup 上观察关闭组未登记、开启组已登记且实际压缩字节大于零，保留原始计数、时间和 cgroup 路径。单个探针最多等待 600 秒。随后向同一 Pod IP 执行一次 `curl --fail --max-time 120 -X POST "http://${POD_IP}:8080/cold/reread"`，保留响应。要求 HTTP 200、ok=true、bytes_read=1073741824，initial_crc32 和 reread_crc32 均等于之前的初始 CRC，重读前后的 UID、容器 ID、重启数相同。全量重读只在探针上进行。
4. 按创建时的 UID 删除探针，最多等 90 秒核实原 UID 的 Pod、cgroup 及其在 `/run/umrd/allowlist.cfg`、`/run/umrd/monitored_cgroups.list` 两份名单中的条目均消失。保存删除前后两份可读的完整名单，对照非本批条目；缺文件、缺权限、残留或其他条目异常均中止。六次探针与本地回归全部通过后封存准入记录。
5. 在发压机按表中前四项顺序调用 `qualification.py run-one`，每次只运行一个绑定。首个完整采样返回后开始记录业务计数和预热，原始发压结果写入 `warmup-requests.json`。逐 Pod 核对请求守恒、业务访问计数、错误预算、零掉单、成功 QPS ≥190，以及完整的 1200 秒采样窗口与最大缺口。达标才开始 180 秒计量。计量结束封包后入口立即调用与 `compute_bench verify` 相同的离线判定；失败、缺证或清理失败均停止。
6. 每项另存组件实际摘要、开关状态、原业务 UID 和两份名单撤销的原始证据，复核通过后在 `reviews/<item>.json` 登记，再执行 `verify-item`。下一项会重新核对前序放行记录和包摘要。Java 两项结束后即检查配对，Go 亦同；配对不可比时停止。收益低于 30% 仍是有效观测。
7. 两种语言的压缩净收益对照均放行后，执行下文四组密度阶梯并完成语言内配对。
8. 完成或中止后将整个新批次的证据回传至本案例，保留失败现场日志、已生成结果包及清理记录。核对制品和框架字节后，使用本地同版入口重算各已完成项和完整语言对。任何重跑、环境或制品变更须另行确认。

### 冻结与执行入口

从仓库根目录运行 Python 3.10+。下例中 `case_dir` 是本案例目录，`attempt` 是其中新建批次的绝对路径，`language` 为 java 或 go，`image` 为已记录的业务镜像完整 digest 引用。启动前在空批次创建 bound、frozen、environments、specs、reviews、reports 子目录。启用 shell noclobber 保存输出。

```sh
set -eu
set -C
export PYTHONPATH="$PWD"
jq --arg image "$image" '.workload.deployment |= (del(.image_binding) + {image: $image})' \
  "$case_dir/plans/$language.json" > "$attempt/bound/$language.json"
python3 -B -m compute_bench plan freeze --spec "$attempt/bound/$language.json" --out "$attempt/frozen/$language.json"
```

每项生成一个 `environments/<item>.json`，从本次检查结果保留该组、该节点及适用的诊断 Pod。对应 `specs/<item>.json` 采用 schema_version=1、plan_ref=`../frozen/<language>.json`、environment_refs=[`../environments/<item>.json`]、profile=qualification、stop_on_incomplete=true、output=`../bundles/<item>`。四个 item 依次为 java-native-plain、java-compressed、go-native-plain、go-compressed。

准入记录 `admission.json` 含 addon_version、cluster_uid、node_uids（节点名到 UID）、images（java／go 到带 digest 的引用）、component_digests（三容器名到实际 amd64 manifest digest）。记录的 status、evidence、sha256 分别为人工复核状态、**相对本批次的原始证据归档文件**和该文件的 SHA-256。只有发行恢复、六次探针及回归均已通过才填 passed。每项 `reviews/<item>.json` 同样引用该项原始证据及校验和，另填 bundle_sha256（包内 manifest.json 的文件摘要）、pod_uids（本项四个 UID）与 component_digests。平台原始证据由操作者逐项审核；入口检查归档摘要、身份与结果包的绑定。

```sh
python3 -B "$case_dir/qualification.py" run-one "$attempt" "$item"
# 核实本项平台与清理证据，生成该项 review 后执行
python3 -B "$case_dir/qualification.py" verify-item "$attempt" "$item" > "$attempt/reports/$item.json"
# 每种语言两项均放行后执行
python3 -B "$case_dir/qualification.py" compare "$attempt" "$language" > "$attempt/reports/$language-pair.json"
```

## 节点放大与承载能力

**环境准入。** 新增的两个 amplified 绑定优先复用已有策略。两臂的 Pod 使用同一调度路径和同一压缩级别。冻结实际生效的 NodeQOS、PodQOS、放大策略、调度器版本与健康状态，两列 CPU／内存系数须分别为 1／1 和 2／2。保存原始 Allocatable、非本批 Pod 的 requests、基线物理内存、调度水位线，以及实际 Pod 的调度器、Scheduled 事件与绑定节点。确认两臂背景负载、水位线及其他参数可比。节点注解、策略选中和控制器就绪须一起核实，最后用业务负载测量收益。腾讯云的放大系数作用于虚拟可调度量，节点展示的原始 Allocatable 可以保持相同。[腾讯云节点放大说明](https://cloud.tencent.com/document/product/457/79032)

**负载与预算。** 单节点从 4 Pod 开始，每次加 1，最多 13，每档串行、重新建 Pod、冷却 360 秒、预热 1200 秒、计量 180 秒。最大目标 2600 QPS，同时最多占用一台节点、运行 13 个业务 Pod。每个 Pod 均须满足 ≥190 成功 QPS、P99 ≤100 ms、错误率 ≤0.1%、零丢弃和 ≥10% 内存余量。两臂共同的节点不可用内存峰值预算为 14,607,009,792 字节，取计划 OS 可见物理内存 15,849,620 KiB 的 90%；放大组仍按同一物理分母判定。启动前核对六台实际 MemTotal；规格有变则重新定稿。全计划最多 4 个压缩项和 40 个密度档。如果全部执行并完成窗口，串行冷却、预热和计量合计 21 小时 16 分钟，另计准备、回传与人工复核。选择 13 作为本批上限，由实测决定能否达到。

**每档放行。** 一个结果包只绑定一个语言、一个组、一个专用节点和一个副本数。上一档通过且完成清理复核才能增加副本数。首个经原 Pod UID 和调度事件证实的资源不足，或完整计量仅出现业务 SLO／内存预算超限，封存为该组首个失败档。审查调度事件时须区分目标节点资源不足与其他节点的亲和性排除，同时核实排队 Pod 的 UID 和约束。复核清理通过后才可转下一组。过载保护、预热不合格、错节点、采集缺口、OOM／驱逐、重启、身份／策略漂移、发压掉单或清理残留，均中止本批并保留诊断证据。

**执行与重算。** 四组共用 `plans/density.json` 定义的阶梯。先冻结两份语言计划，再用下面的 prepare 在本批生成两份密度计划及 40 份单档 run spec。已有压缩组环境绑定可复用，再准备 `environments/java-amplified.json` 和 `environments/go-amplified.json`。在 admission.json 的 `density_environment_sha256` 中按 java-compressed、java-amplified、go-compressed、go-amplified 四个键记录各环境 JSON 的 `compute_bench.common.digest(load(path))`；node_uids 覆盖六个节点。放大测试不修改平台策略，不新增节点。以下命令从仓库根目录运行，沿用前文 PYTHONPATH。

```sh
python3 -B "$case_dir/density.py" prepare "$attempt"
python3 -B "$case_dir/density.py" next "$attempt"
# step 取 next 返回值，如 java-compressed-density-4；每次只启动一档
python3 -B "$case_dir/density.py" run-one "$attempt" "$step"
# 核实平台、名单、调度、节点恢复及清理证据，写入本档 review 后执行
python3 -B "$case_dir/density.py" verify-item "$attempt" "$step" > "$attempt/reports/$step.json"
# 同语言两臂均结束后，可在原地及回传后分别重算
python3 -B "$case_dir/density.py" compare "$attempt" "$language" > "$attempt/reports/$language-density.json"
```

每档 `reviews/<step>.json` 使用前述原始证据归档格式，将 pod_uids 设为本档全部原 UID（含 Pending），核对 outcome 为 passed、scheduling_limit 或 service_limit，增加 observed_ratios 对象记录 cpu 和 memory 的实测系数。review 的 passed 表示该档证据及清理经复核通过。失败档另核对特定原因和实际节点，在原 UID 全数消失、两份名单已撤销、节点恢复准入状态后签认。缺少该项记录即停止。

**容量判定。** Java 和 Go 分开计算。同语言两臂相同成功档的硬件、网络、运行栈、程序指纹须配对，实际成功 QPS 差异 ≤2%。逐档报告副本数、成功 QPS、最差 Pod P99 和首个失败原因。在两臂均有最高通过档和相邻失败档时，报告额外 Pod 数及增幅 `(N₂ₓ−N₁ₓ)/N₁ₓ`，多承载至少 1 个达标 Pod 即证实该语言有容量增益，零增益或负值照实保留。13 个全部通过的臂只报告“至少 13”；如 1× 已有边界、2× 触顶，则可给出增益下限。首档未通过或证据不足时保留观察范围。验收结论适用于本次单节点、该业务、该 SLO 与测量时长。

## 验收与收益口径

- 计量窗口成功QPS≥目标95%、P99≤100ms、错误率≤0.1%、dropped=0；节点和Pod内存余量均≥10%。
- 无OOM、重启、驱逐、组件漂移、身份变化或必要证据缺口。预热保存原发压返回值，验证1200秒窗口、目标QPS、请求守恒、错误与丢弃，并核对业务访问计数。
- 配对须为同一语言、同一冻结计划、镜像、运行栈、硬件及单轮配置。两组实际成功 QPS 的绝对差除以两组较大值须 ≤2%。分子分母和差异均随报告保留。
- 压缩净收益主指标为4个Pod各自cgroup内存P95之和，净收益=(关闭组−开启组)／关闭组；明确这不是总内存时序P95。Java、Go各自独立比较，不挑选语言或局部窗口。
- 节点不可用内存与物理占用指标分别给出字节差、比例和分母，不默认等于Pod收益。RSS、ZRAM实际分配、SwapCached及换入换出只用于解释，不以ZRAM raw-used替代净占用差，也不重复加减压缩分配。
- 只读观察器绑定本档全部原 Pod UID，从预热前开始采样；首样本握手耗时与采集开销单独保存。只采用原计量窗口内完整样本，缺值不补零，清理后样本不计收益。
- 等负载四项只给出内存收益；单节点容量由密度阶梯独立判定。最少节点数、生产长期容量和客户独立复现均未验证。

## 资源与证据管理

组件变更只限上文列明的准备阶段和冻结清单。探针及计量阶段只创建本批临时 namespace、业务工作负载及必要配置对象，按实际创建 UID 清理；平台组件、策略和名单全程只读。现有机器、节点、磁盘和其他批次资源不作变更。

环境管理路径索引为`.environment/ownership.json`；当前环境快照为`.environment/inspected-environment.json`。受保护的权威state、变量、密钥及连接在索引列出的原路径保留，不搬动、合并、改写或从空state重建。获确认后分配全新测试批次，配置、摘要、原始样本及报告只属于新批次，不导入此前输出。凭据、私钥、kubeconfig、Terraform state、二进制plan和实时身份快照不入Git。

## 执行状态

已核实官方 Addon 默认组合和三份仓库镜像的发布摘要。当前运行组件仍需从可达的管理路径核实，业务新镜像和实时影响清单须随确认单冻结。本次重测、组件恢复和功能门禁均待确认。
