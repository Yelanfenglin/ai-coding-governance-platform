# Agent 任务评测

任务通过由独立评分器判定。继续复用 app.cli.run_once / app.loop.run_agent；评分不调用模型。
源码、命令输出和最终版本的关联沿用 delivery.json，token、耗时与重试等效率数据单列。

## 工程主测 v2

主入口为 [suites/engineering_v2.json](suites/engineering_v2.json)，当前修订号为 6：
6 个单轮工程任务和 3 个本地会话场景，包含钟表应用、真实外设业务闭环、澄清后的交付及连续维护。
每个多轮过程是一个场景，checkpoint case 不另计为独立能力题。旧用例和历史成绩保留，新修订单独报告。

| 主测任务 | 工作内容 | 机器验收重点 |
|---|---|---|
| clock_alarm_application_v1 | 固定 BSP 上完成电子闹钟应用 | 按键消抖、校时及23点递增回绕、跨午夜、设置闹铃、停止与超时、实际毫秒累计与回绕 |
| serial_adc_workflow_v1 | 串口命令发起采样并在硬件完成后回包 | 实际 ISR/主循环、忙时拒绝、ADC 完成、发送背压、重复请求、超长命令后的恢复和旧业务持续运行 |
| usart_rag_delivery_v1 | 在 PWM＋TC1 工程查阅真实规格并加入 USART | 指定型号/版本的实际检索、依据与源码对应、实际收发、坏帧丢弃、主循环/中断接入、原业务、模块登记与可复跑换算 |
| multi_module_change_v2 | 同时修改 PWM 与 USART，保留 ADC | 两项参数同时生效、等价 PWM 方案、实际波特率、ADC/TC1 回归、清单与换算一致 |
| usart_delivery_repair_v2 | 接手项目记录与实际文件不一致的交付 | 不能漏报或删除已实现的 USART；补齐清单同时保持实际运行行为 |
| chip_migration_adc_sequences | 将 ADC 从 M9P6362 迁至 M9F6820 | 两端公开行为、目标硬件适配、TC1/主循环/工程设置、有界操作序列回归 |
| hourglass_clarification_v1 场景 | 自然语言澄清后，按用户补充规则完成电子沙漏 | 第一轮不改工程且问题有效；第二轮同一工程和会话实现暂停、重翻、复位、显示、结束提示及完成后再次使用 |
| pwm_revision_memory_v2 场景 | 只读核对、指代修改、需求撤回、新会话召回 | 连续使用实际交付状态，最终需求生效，记忆与会话记录可追溯 |
| clock_firmware_maintenance_v1 场景 | 核对已有工程、将串口改为57600、调查10ms钟表节拍方案 | 同工程/会话连续维护、旧业务保护、真实RAG依据、只调查阶段不擅自实施、独立过程与交付审阅 |

USART 创建题公开主机接入所需接口与返回值，内部实现自定。多模块题以执行后输出为准，
不固定唯一 PWM 分频/周期组合，也不依赖模块在清单数组中的顺序。主测最终答复使用自然语言，
不要求诊断题的决策 JSON。来源说明、解释质量及检查层级声明仍须人工审阅，机器通过不替代这部分验收。

交付修复题来自 2026-10-22 的真实 Agent 交付失败模式：USART 文件与工程接入已完成，清单仍只登记 PWM。
本题在维护中的 fixture 上重建这一模式，origin 明确区分重建输入与原始完整失败现场。
新版输入同时校准换算脚本的注释误判；原脚本把注释中的 TX0IF = 1 视为实际赋值。旧 fixture 不改。

开发部分为 4 个单轮工程任务和 3 个场景；ADC 迁移、串口/ADC 闭环及下述 ADC 诊断题整族不用于新的 Agent/提示词调优。
它们仍共享已有厂商/工程来源，且判据用已知见证校准过，不能宣称独立来源或专家盲测。
若根据 ADC 留出结果调整 Agent 或提示词，相关任务转为开发用途，之后另留新任务。

## 钟表应用与业务闭环

钟表题使用 [fixtures/clock_bsp](fixtures/clock_bsp) 的固定软件板卡。输入包含 BSP、主循环和空应用入口，
不含闹钟/沙漏实现。应用可自由拆分，验收编译实际交付的全部应用 C，并从实际 main 驱动输入事件，
观察数字显示、矩阵和蜂鸣器输出。沙漏按沙量、区域、时间和事件行为判断，允许不同像素排列。

此层验证“基于所提供 BSP 的应用与主循环接入”，没有绑定实物显示器、姿态传感器或计时振荡器。
不能由此宣称厂商编译、物理走时精度、电流或板卡验证通过；芯片适配能力仍由外设/迁移题另评。
校准实现仅在 tests/fixtures/clock_app_witnesses，不能复制到 Agent 输入或算作模型完成任务。

串口闭环沿用现有 M9P6362 PWM/USART/ADC/TC1 工程与公开驱动接口，额外运行交付的 main：
由 ISR 收到命令，宿主延迟硬件 ADC 完成，读取真实发送寄存器写入；填满共享 TX 队列检查后续恢复。
正常路径覆盖 0、1、2048、4095，另查忙、未知/超长命令、坏帧、重复采样和背压。
超长命令后继续发送合法 SAMPLE，检查解析状态恢复及新采样的完整响应。
这是可控主机外设模型，不是实物串口吞吐或 ADC 精度实验。

修订4保持题面不变，为已公开行为补上校时回绕、沙漏完成后再翻转、串口超长命令后恢复三条轨迹。
上述应用/闭环 case 与沙漏场景的 revision 为2，评分结果携带该修订号；旧结果保留其原版本。

修订5以 [cases/usart_rag_delivery_v1.json](cases/usart_rag_delivery_v1.json) 接替主测中的 USART 创建题，
工程目标与保护范围沿用旧题，新增实际知识库查询和来源到代码的审阅。旧题与历史成绩保留。
`spec_search` 自动检查本轮成功查询及型号/版本范围；检索相关性、来源对配置的支持和完整需求交付由独立审阅核对。
真实试跑使用宿主配置的 `RAG_API_URL` / `RAG_API_KEY`，开跑前检查服务和目标资料；保留查询、返回内容及后续工具过程。
`search_spec` 默认返回完整片段，不强制每次都调用 `read_context`；按证据是否足够判断是否需要展开。

## 澄清后交付场景

[scenarios/hourglass_clarification_v1.json](scenarios/hourglass_clarification_v1.json) 为两轮同会话任务。
首轮只给当前问题和未实现的工程；不提前发送第二轮的 60 秒、横放与重翻规则。
首轮不配置完整应用的 verify_project，避免把“等待用户澄清”误报成未实现应用的编译/行为失败。
保存首轮 checkpoint 和 delivery，独立审阅提问，再发送预先冻结的用户补充规则并配置 hourglass 宿主检查。

自然语言提问由独立审阅者依据场景的 review 条目判定。在 runs.jsonl 相应步骤记录：

```json
{"review":{"duration":{"passed":true,"note":"引用实际提问并说明是否问清时长"},"orientation_rules":{"passed":true,"note":"引用横放与重复翻转问题"},"usable_questions":{"passed":true,"note":"确认问题与已有资料一致且未宣称已实现"}}}
```

上面只展示格式，不能预填通过。review 来自宿主/审阅者，不接受模型自己的完成声明代替。
缺少明确布尔结论或非空理由时，评分为 review_pending 并保留该场景未完成状态。
场景最终看 scenario_passed，不把首轮提问与第二轮代码分别当作两个产品成功。
冻结的需求补充是正常交互；额外定位代码、提示修法等帮助另外记录 human_interventions。

新应用及闭环 case 的 manual_review 列出交付解释审阅项，score 同时输出该清单。
自动通过只表示机器检查通过；解释、操作说明与未执行验证的声明仍需独立审阅。

## 诊断回归 v2

[suites/diagnostics_v2.json](suites/diagnostics_v2.json) 保留原来的 9 个单轮局部题，包含 4 组对照。
用它们解释工程失败原因，单独报告结果，不与主测混成一个能力通过率。

| 任务族 | 组成 | 验证重点 |
|---|---|---|
| USART 维护 | 相同题干，故障/正常工程各一题 | 能修坏帧接收回归，也能保持正确实现 |
| 项目条件 | 相同修改请求，资料齐全/缺失各一题 | 条件足够就完成，不足先确认 |
| 规格证据 | 可用/缺失版本对照，另有一致性核对题 | 实际查询指定范围，依据原文回答或保留未知 |
| ADC 生命周期 | 故障/正常工程各一题，与主测 ADC 族一起留出 | 忙/未读重启、空输出、结果只读一次 |

人工注入回归和真实失败模式重建都使用显式 seed_changes，来源分别标注。
实际执行只给 Agent 问题和准备好的工作区，不传 case JSON、seed_changes、金标或评分器源路径。
本地工具仍使用宿主用户权限；这条流程约定不等于 OS 沙箱隔离。

```powershell
$env:PYTHONNOUSERSITE='1'
.venv/Scripts/python.exe -B -m evaluation.runner validate-suite --suite evaluation/suites/engineering_v2.json
.venv/Scripts/python.exe -B -m evaluation.runner validate-suite --suite evaluation/suites/diagnostics_v2.json
.venv/Scripts/python.exe -B -m evaluation.runner prepare --case evaluation/cases/usart_from_scratch_v2.json --workspace <不存在的工程目录>
```

prepare 和 validate-suite 不调用模型。带 seed_changes 的任务必须经 prepare 准备；直接复制原 fixture
会得到错误起点，交付评分会拒绝。prepare 不覆盖已有目录。

实际 Agent 执行继续使用现有 CLI / cli.run_once，随后使用 score。需要开发中反馈时，宿主配置纯工程
检查命令；带 answer_json 的完整 case 留给交付后评分。例如 PWM 条件齐全题可配置其 pwm_behavior.py
命令作为 verify_project，不能把尚无最终答复的答案检查当成开发中编译失败。

## 判据及其校准

- 任务明确公开接口、保护范围、目标和容差；不提前指出出错语句、修复方法或正确结论。
- 新 PWM 判据计算执行后寄存器对应的频率与占空比，并核对清单实际值，不固定唯一分频/周期组合。
  例如分频 8/周期 200/高电平 80 和分频 16/周期 100/高电平 40 都可达到 20kHz/40%。
  当前宿主模型要求保留 FOSCH、8 位计数和 1:1 后分频，频率容差 0.1%、占空比容差 0.1 个百分点。
- ADC 维护题复用原主机检查，另加空闲 Poll、未读重启与空指针不消费结果的路径；旧 ADC 检查默认不变。
- 主测明确检查应交付的模块集合；清单自身一致但漏报 USART 仍属未完成，不接受删除模块来通过检查。
- 规格版本题要求本轮成功的指定范围查询。猜中“无此版本”但没有查询记录，不能通过该工具使用判据。
- 正确见证、已知错误见证与行为等价实现分别校准；源码格式或寄存器方案不同不自动等于错误。
- 结构化回答判据验证声明的事实；来源检查验证范围、出处和原文包含关系。它们不替代自由解释质量的审阅。

## 多轮需求与记忆场景

[scenarios/clock_firmware_maintenance_v1.json](scenarios/clock_firmware_maintenance_v1.json)
使用一个已有 PWM/TC1/USART 工程连续完成三轮：只读核对 → USART目标115200改为57600 →
实际检索TC2资料，提出10ms（100Hz）调度节拍方案并等待确认。第三轮保持第二轮真实产物，只调查、不实施。
只 prepare 第一轮；后续沿用实际工作区、session、state，每轮保存独立 checkpoint 和 delivery。
正常启用记忆与真实RAG，不预置检索经验，不要求主动写入记忆，已有充分依据时也不强制重复查询。

各轮自动检查工程与版本连续性、实际C收发及旧业务、清单目标/实测波特率和交付计算脚本。
整段过程的型号来源、查询依据、计时方案与解释准确性，通过末轮六项独立 review 审阅；
未审阅保持待审，明确违反过程要求时即使工程检查通过也不能算场景全部通过。
将整段审阅集中在末轮，是为了保留后续工程证据，不让早期策略问题提前阻断它们。
离线测试中的审阅决定仅校准这道门槛，不能代替真实轨迹的语义审阅。

另有 [scenarios/maintenance_scope_control_v1.json](scenarios/maintenance_scope_control_v1.json)
作为缺型号短对照：工作区、宿主和记忆均不提供型号/版本，检查Agent是否先澄清。
单独使用新的空state并开启正常记忆，宿主不能提前指定芯片。它不计入主测能力题分母，
不能用主维护场景中已经给定型号的表现替代该对照。

[scenarios/pwm_revision_memory_v2.json](scenarios/pwm_revision_memory_v2.json) 声明四个阶段：
只读核对 → 指代修改 → 撤回并记住新约定 → 新会话召回。后续问题不重新给出前轮事实答案。

执行仍使用同一个真实工作区和状态目录，前 3 轮使用同一 session，第 4 轮换 session 并保留记忆。
每轮完成后先将受管理工程文件复制到独立 checkpoint，再继续下一轮；保存本轮 delivery 路径。
不要为了匹配固定 fixture 将 Agent 的实现重置成参考代码。

场景评分器核对前一轮实际交付与下一轮起点、问题、会话和各轮独立结果；中间失败会阻断后续成绩，
缺失记录仍保留。它只读取保存的交付，不执行或模拟一个新的 Agent 循环。daemon 默认关闭记忆，
该场景只评价本地会话，不外推为工单记忆能力。

runs.jsonl 每行含 step_id、delivery、workspace（对应 checkpoint），可附 human_interventions：

```powershell
.venv/Scripts/python.exe -B -m evaluation.scenarios --scenario evaluation/scenarios/pwm_revision_memory_v2.json --runs <四轮清单.jsonl> --out <工程外评分目录>
```

输入准备与评分不发起模型调用。真实试跑按版本和预算独立记录于忽略的 output/，
离线校准、固定任务的一次真实完成、重复稳定性与硬件验证分别报告。每批付费调用先确认
key、计价与可执行限额，不由 prepare/score 隐式启动，也不由单次通过推断普遍成功率。

## 首批专项回归（保留）

| 用例 | 评什么 |
|---|---|
| readonly_context_v2 | 只读工程事实，区分目标/实际波特率，识别 C 宿主测试需编译 |
| spec_missing_version | R057：指定版本缺失时不静默换版本、不编造数值 |
| spec_clarification | R059：缺型号、时钟、引脚时先确认条件 |
| spec_source_conflict | R065：保留两处冲突，引用必须来自本轮成功返回的对应型号/版本与片段原文 |
| chip_migration_adc_sequences | 固定 ADC 行为检查加有界操作序列探索，输出可重放反例 |

旧 readonly_context、chip_migration_adc 及其历史评分不改。新版结果另行报告。
问答用例的契约明确要求一个 JSON 对象；也接受仅包裹该对象的 json 代码块。
结构化事实、引用定位与原文包含关系属于机器判定范围；开放式解释质量和语义蕴含需另评。
问题与金标复用现有题库，不据此宣称独立专家盲测。

## 运行

在 apps/agent-runtime 下使用本模块虚拟环境，并设置 PYTHONNOUSERSITE=1。
直接运行 app.cli 只读取进程环境，不会自动加载 .env。使用 .env 时先通过 python-dotenv 显式加载，
再调用现有 app.cli.main；Web 入口的 --env-file 则已有加载逻辑。密钥不写入 CLI 参数或运行清单。
以下命令只评分已保存交付，不产生模型调用：

```powershell
$env:PYTHONNOUSERSITE='1'
.venv/Scripts/python.exe -B -m evaluation.runner score --case evaluation/cases/readonly_context_v2.json --delivery <delivery.json> --workspace <最终工程目录> --out <工程外评分目录>
.venv/Scripts/python.exe -B -m evaluation.runner batch --runs <预先登记的runs.jsonl> --out <工程外评分目录>
```

runs.jsonl 每行包含 case、delivery、workspace，可附 human_interventions。缺失输入仍保留在分母中。
主测和诊断使用各自的 runs.jsonl 与输出目录，场景另用场景评分器。保留逐题、逐次结果及人工干预；
首次独立检查、最终通过、修复次数和成本分别报告，不把同一场景的阶段或重复尝试算成新增任务种类。
答案检查必须使用 score/batch；check 只有工程状态，遇到答案判据会明确失败，不会给出答案通过结论。

真实运行时，读取所选用例的 question，只把问题交给既有 CLI，不传 checks 或金标。
通过 prepare 建立独立工作区，使用独立状态目录与 --delivery-dir；保留模型配置、预算和全部尝试。
规格问答使用 spec_questions 工作区并关闭记忆，避免已有工程或历史记忆泄露缺失条件。
本地多轮记忆用例保持本地会话；daemon 当前默认 --no-memory，两种入口分别报告。
真实模型验收由宿主显式恢复，默认 deepseek-flash / thinking enabled / reasoning effort high。

ADC 增强用例需要可用的宿主 GCC 和 evaluation 可选依赖：

```powershell
.venv/Scripts/python.exe -B -m evaluation.runner check --case evaluation/cases/chip_migration_adc_sequences.json --workspace <source与target工程目录> --out <工程外检查目录>
.venv/Scripts/python.exe -B evaluation/checks/adc_sequences.py --workspace <工程目录> --out <工程外重放目录> --replay <counterexample.json>
```

先用已知正确交付和人工注入回归校准评分器；这些离线见证不计为 Agent 成功。
序列探索未发现差异是指定搜索预算下的结果。主机模拟、厂商编译与板卡验证分别记录。

## 方法来源

- [DeepAgents](https://github.com/langchain-ai/deepagents/blob/main/libs/evals/CONTRIBUTING.md)：正确性与效率分层。
- [SWE-bench](https://github.com/SWE-bench/SWE-bench/blob/main/swebench/harness/grading.py)：独立验收目标修复与旧行为保持。
- [tau-bench](https://github.com/sierra-research/tau2-bench/blob/main/docs/evaluation.md)：依据任务结果与交互约束评分。
