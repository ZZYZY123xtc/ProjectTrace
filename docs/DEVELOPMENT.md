# 开发与使用说明

返回[项目介绍](../README.md)。本文保留配置、实现边界、诊断与回归细节；所有命令均从仓库根目录执行。

修复前建议先读[本次开发复盘与后续约定](LESSONS_LEARNED.md)：包括问题根因的证据边界、排查顺序、专业成果最低要求和回归入口。

基于官方 OpenAI Swarm 的本地科研项目调查助手。Python 提供只读文件工具，模型阅读必要资料、调用工具并综合证据。

支持文件清单与计数、文本分段读取、代码用途调查、历史运行证据检查、数据来源和下游影响分析。调查报告保存在工具自己的 output 目录。

仅有四个实际岗位，Manager 是唯一入口和最终答复者。

| 岗位 | 负责什么 | 读取边界 |
|---|---|---|
| Manager | 按问题派单、汇总成果与缺口 | 文件元数据和各岗已交付成果，不直接读源码或日志 |
| Code | 静态用途、输入输出、调用关系和版本差异 | R、Python、Shell、配置及代码历史，不判定执行成功 |
| Run | 命令、状态、错误、产物及历史版本核验 | 项目内运行记录，不解释科研方法或判断报告采用结果 |
| Trace | 报告来源、变更影响与待复核位置 | 报告及已交付流程、台账，不重新扫源码或日志 |

简单计数可能只用 Manager；失败问题可走 Manager → Run → Manager；溯源问题可走 Manager → Code → Manager → Run → Manager → Trace → Manager。这些是验收场景，不是按问句写死的生产路由。

调查只围绕原问题所必需的证据，可选补查留为未核验项，不要求所有岗位参与。
每次专业派单默认先使用最多 4 次调查决策；这只是成果整理的触发线，不会直接截断交回。
也可随时交付，或在连续两轮没有新增结构化发现时提前整理。整理请求只暴露交付函数，
不再允许搜索，并可一并提交 findings；该请求计入总预算且不重试。
若剩余预算只够 Manager 汇总，则直接通过官方 Swarm 交回已有成果及缺口。
总预算至少 4 次时，为 Manager 预留最后一次汇总决策；
收尾请求不提供工具，后端也禁止继续调用工具或派单。预算限制不保证一次模型请求不会超时。
无最终模型答复时，报告优先展示已交付岗位结论和结构化运行事实；原始操作记录仍保存在报告中。
这些约束不会自动证明材料充分，限额触发的部分调查仍明确标注未完成。

工具执行后持续保存静态输入输出候选、Slurm 与普通运行台账、报告引用候选；
专业岗可用 `record_findings` 随时保存带来源的分析，也可在交付时一起提交。
Code 的发现类型是 static_candidate，Run 是 execution_record，Trace 是 reference_candidate，
未知项用 unknown；模型分析保留 origin=model，不会因 JSON 正确或引用合法而自动标成事实已核实。
正文分析必须有本岗的行级来源，只有文件清单时必须明确缺证。当前交付还保留本次派单问题、
结构化发现、原始工具结果及 partial/submitted 状态；Manager 接收成果摘要，不重读其他岗位源码日志。
上下文优先保留模型分析与必要工具事实；整理时按完整调用批次裁剪历史并提示省略，完整记录留在本机。

### 整脚本扫描、阅读进度与交回状态

整份脚本的用途、输入输出和流程由 Code 优先调用 `inspect_script`：工具在本地读取完整脚本
（沿用最大 1 MiB 的静态分析限制），只返回结构、声明输出、行号、覆盖范围和来源，不默认发送全文。
R 支持 `write.csv`、`write.table`、`save(file=...)`、`saveRDS`、`ggsave`、`png`、`pdf` 等常见写出；
动态目标保留 expression 并标为未解析。声明输出都是静态候选，不能据此声称文件已经生成。

Manager 的 Code 派单可指定 `read_mode=whole` 或 `fragment`；明确只问某几行时使用后者，
不强制整文件解析。`read_file` 的行数上限只控制展示，不能作为分析范围上限。
整文件任务默认 `resume=true`，请求 `start=1` 时会从当前内容版本的首个未读位置继续；
有意重看某段可指定 `resume=false`。同一次调查内补查保留已读区间、下一行、EOF 和扫描结果。
版本用本地 SHA-256 字节摘要隔离，文件改变后清空旧阅读进度并使旧成果失效；旧引用携带版本，不能冒充当前版本证据。
计算摘要会本地顺序读取文件字节（大文件有额外 I/O），但片段任务不因此进行整文件语法分析或发送全文。

新增已读范围计入进展，单纯增加清单和重复搜索不算。4 次调查决策仍是整理触发线，总预算和
Manager 最后一次汇总机会不变。未到文件末尾时，交回必须明确部分范围，界面显示“已交回（部分成果）”，
不会把交接完成等同于分析完成。即使模型交付失败，报告仍展示工具提取的输出表、行号及覆盖说明。
轨迹中的前置拒绝会显示脱敏后的具体原因；真实历史记录不足时，不推断它当时必然因哪一项校验失败。

专项回归（155 行脚本、晚出现的写出、续读、变更、片段与拒绝后恢复）：

    .\.venv\Scripts\python.exe -B -m unittest discover -s tests -p test_script_reading.py -v

### 可选的本机 R 语法解析

`inspect_script` 自动查找 PATH 中的 `Rscript`。也可在启动 ProjectTrace 的同一个
PowerShell 窗口指定现有安装位置（示例路径请换成实际位置）：

    $env:PROJECTTRACE_RSCRIPT = 'C:\Program Files\R\R-4.5.2\bin\Rscript.exe'
    .\.venv\Scripts\python.exe -B ui.py --port 8767 --allow-model

这个设置只从进程环境读取，不从项目目录读取；无需改测试目录、安装 Python 依赖或手动运行 R。
网页提问和四岗位交接保持原用法。程序不安装 R、不修改 PATH。

本机 R 只运行工具自带的 `r_parse.R`：使用 `--vanilla --default-packages=NULL`，
目标文本通过 stdin 传入，`parse()` 和 `utils::getParseData/getParseText` 提取调用、
目标参数表达式与行号；不 `source()`、不 `eval()`，不执行目标代码或加载科研包。
返回 `backend=r/python` 和 `backend_note`，完整工具记录可检查实际后端。
没有 R 时继续使用原 Python 扫描；显式配置无效、语法错误、进程失败或超过 10 秒时
也回退，并将覆盖状态标为未完整核验，不隐藏失败原因或输出 R 原始错误正文。

两种后端都沿用 1 MiB 输入限制，输出仍是静态候选。R 后端优先确定字符串字面量；
变量、拼接和函数计算保留表达式，`ggsave(path=...)` 的目录也纳入目标表达式。
出现 `setwd()` 时保守放弃路径定位；控制流和函数体中的写出标为是否执行未核验。
官方语法解析不会证明文件实际生成、运行成功或历史采用了哪个版本。

专项测试不需要模型或科研资料；无 R 时只有真实 R 集成项明确跳过，协议和回退仍测试：

    .\.venv\Scripts\python.exe -B -m unittest discover -s tests -p test_r_backend.py -v

官方解析数据说明：[getParseData/getParseText](https://stat.ethz.ch/R-manual/R-devel/library/utils/html/getParseData.html)。

Manager 可用 `plan_checks` 一次登记原问题的完整清单，每项只填写 question、kind、target，
不能提交状态、答案或证据，也不能通过删掉未完成问题提前结束。Python 根据 Run 实际执行的
`inspect_job` 结果，匹配任务号、后端事实类型及其全部来源后更新状态；目录清单、其他任务的
证据或单纯有效的证据编号都不算核验完成。当前自动核验仅支持任务状态、运行直接报错和
失败任务的残留产物不能证明成功。上游根因、历史最终采用和报告溯源等用 `other` 保持未核验，
不承诺程序能校验任意自然语言结论；拆题是否完整、类型是否适合原问题仍需检查。

静态代码用途、输入输出和流程可登记 `kind=static_analysis`，`target` 填项目相对代码文件。
只有当前文件版本完整覆盖、Code 正式提交无缺口成果，并包含对应文件的模型分析与版本匹配的行级来源，
才记为“已分析”；单独扫描、文件清单、工具候选、部分交回或旧版本来源均不满足。
这表示分析流程已交付，不代表自然语言结论经过独立核实，更不代表实际执行成功。
混合问题中运行、版本采用等问题仍须独立核验，不因静态分析完成而变成成功。
纯静态清单完成后，页面显示“静态代码分析已完成；实际运行与文件生成情况未核验”。

自动交回在交付记录中标记 `automatic`。相同任务的正式补查，或已分析清单明确覆盖旧交回文件时，
可将旧的自动交回记录标为 `resolved`，解除它产生的活动缺口和预算未完成标记；旧记录和轨迹不删除。
未覆盖的文件、其他岗位及独立缺口继续保留。缺少自动核验器的 `other` 项明确说明能力边界，
不能仅据此宣称回答无效，也不会自动核实。

交付限制保持不变：摘要最多 2000 字符，引用和缺口各最多 40 项，每项最多 1000 字符；
拒绝提示指出具体字段、类型、项位置或实际长度，不回显正文。详细分析通过 findings 分项交付。
专项回归：

    .\.venv\Scripts\python.exe -B -m unittest discover -s tests -p test_completion_status.py -v

清单全部核实时提前进入无工具的最终回答，不必耗尽 20 次决策。若仍在专业岗，程序通过
官方 Swarm 交回已有成果，不为形式上的交接再请求模型。最后汇总请求禁用响应格式重试；
超时、空响应或返回工具调用时直接用本地清单及已核验结果交付，明确最终汇总失败和剩余缺口。
预算提醒同时包含总数、已用数、剩余数及当前阶段；完整清单保存在本地与下载报告中。

## 安装和运行

环境为 Windows PowerShell、Python 3.11，开发使用 Python 3.11.9。安装官方 Swarm 时需要 Git，依赖固定在 requirements.txt 中。

    # 首次安装；已有 .venv 时跳过创建，不重建工作环境。
    if (!(Test-Path -LiteralPath '.\.venv\Scripts\python.exe')) { py -3.11 -m venv .venv }
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt

以下命令均从 ProjectTrace 根目录执行。先用仓库内的纯合成项目，不需要访问任何真实科研目录。

也可以不在启动命令中指定项目，打开网页后再输入目录：

    .\.venv\Scripts\python.exe -B ui.py --port 8767 --allow-model

省略目录时不会默认扫描当前目录；页面先显示目录输入入口，选择成功前禁止调查和读取详情。
`--allow-model` 只允许后续显式确认的提问联网，启动和选择目录都不会调用模型。

    $py = '.\.venv\Scripts\python.exe'
    $Project = (Resolve-Path -LiteralPath '.\examples\non_slurm').Path
    & $py -B ui.py "$Project" --port 8767

打开 http://127.0.0.1:8767 。默认不联网，未启用模型时页面显示启动提示，不返回离线演示结果。指定目录在启动时绑定，每次提问都是独立调查。

页面顶部的“更换项目目录”可粘贴本机文件夹完整路径并切换，不必重启服务。
这是本机路径输入入口，不是浏览器上传文件；切换仅检查目录，不扫描内容、不调用模型。
调查或可选详情读取期间不能切换。切换成功会清空当前页面的旧结果，已保存报告保留。
新页面请求携带项目版本，旧标签页须刷新后重新确认；每次模型发送仍需确认当前项目可共享。
自动测试继续使用合成样例和临时目录，切换实际调查目录不需要改测试代码。

## 模型配置

交接后的接口请求可在不联网、不读取密钥的情况下检查：

    .\.venv\Scripts\python.exe -B -m unittest discover -s tests -p test_request_structure.py -v

测试通过真实 SDK 将请求序列化到内存假接口，检查四岗工具定义、消息配对，以及
Manager → Run → Manager 的实际工具执行和交接；输出合成请求的字节数，不打印正文或请求头。
接口适配补齐旧版 Swarm 数组参数的字符串元素类型。测试通过不代表真实服务兼容或稳定，
也不能据此认定线上读取超时的根因。
模型只接收本岗的完整工具调用配对，跨岗通过任务单与成果摘要传递；完整历史保留在本机，
不会把其他岗位调用改写成空参数后发送给模型。

推荐使用本目录的 .env 配置文件。首次配置时复制示例，已有 .env 时直接编辑，避免覆盖。

    if (!(Test-Path .env)) { Copy-Item .env.example .env }
    notepad .env

示例文件只含占位符，在你自己的 .env 中填写三个字段。不要把 .env 放入样例或提交到 Git。OPENAI 前缀表示兼容接口协议，可用于 OpenAI 及其他提供兼容接口的服务。

    OPENAI_BASE_URL=服务提供的API根地址
    OPENAI_MODEL=服务提供的模型ID
    OPENAI_API_KEY=自己的密钥

保存后启动，之后重新打开 PowerShell 也无需再次输入密钥。

    & $py -B ui.py "$Project" --port 8767 --allow-model

刷新页面后直接提问；每次发送前会提示确认项目可共享。也可显式选择命令行模型模式并确认发送。

    & $py -B main.py "$Project" --mode model --confirm-send --ask "请调查项目的科研逻辑和实际运行证据"

模型模式发送问题、必要的项目相对路径和脱敏文本片段，可能产生服务费用；不额外调用模型做连接演示或探测。基础脱敏不能保证移除所有科研敏感内容。
程序始终读取 ProjectTrace 工具目录的 .env，不读取被调查科研项目中的 .env；不执行文件中的表达式或变量插值。下次调查会重新读取该文件；每次调查绑定当时选择的目录，调查期间不能切换，空闲时可在网页更换。

## 代码结构和阅读顺序

| 文件 | 作用 |
|---|---|
| ui.py、web/ | 本地工作台与页面交互 |
| main.py | 命令行调查入口 |
| agents.py | Manager、Code、Run、Trace 及工具、结构化交接函数 |
| agent_loop.py | 调用官方 Swarm，处理预算、工具结果和停止 |
| agent_state.py | 共享调查状态、问题清单及引用提示 |
| deliveries.py | 持续成果、来源校验与专业岗交付 |
| reading.py | Code 的文件版本、已读区间、续读位置和本地扫描覆盖 |
| tools.py | 工具注册、参数检查、证据编号与调用记录 |
| project_files.py | 通用目录、文件搜索、文本搜索及分页阅读 |
| model.py、model_messages.py | 模型连接、响应处理、消息脱敏和用量统计 |
| settings.py | 从工具目录 .env 或环境变量读取模型配置 |
| report.py | 回答、证据兜底和 Markdown 报告 |
| events.py | 每次调查独立的事件序列和断连异常 |
| offline.py | 旧测试的消息构造兼容入口，生产入口不导入 |
| tool_actions.py | 将已有专业分析函数接入工具层 |
| scanner.py、versions.py | 文件属性扫描、哈希和历史清单比较 |
| memory.py、schema.sql | SQLite 项目快照 |
| scripts.py | R 常见文件调用、Python 与简单 Shell 静态结构分析 |
| job_logs.py、jobs.py | Slurm 任务和非 Slurm 历史、终端记录及日志核验 |
| lineage.py、impact.py | 数据关系和下游影响分析 |

先读 agents.py，理解 Agent.functions 中普通工具与交接函数。交接函数返回 Result(agent=...)，由官方 Swarm 切换角色；专业岗位通过 transfer_to_manager 交付成果。
再读 tools.py、project_files.py，最后读 agent_loop.py 和 model.py，理解模型如何根据工具观察继续调查。
官方实现安装在 .venv/Lib/site-packages/swarm，核心文件为 types.py、core.py、util.py。

## 当前边界

- Manager 是唯一入口及最终答复者，按需派给 Code（静态代码）、Run（执行审计）、Trace（结果溯源）；默认最多 20 次决策、8 次交接、1 次补查。
- 文件名搜索最多检查 5000 个目录项，默认跳过环境和依赖。目录、搜索结果可分页，未完成扫描会标注范围。
- 文本每次最多读取 80 行，每行保留最多 400 字符；通过 next_start 继续阅读。支持 UTF-8、GB18030、带 BOM 的 UTF-16。
- 内容搜索最多检查 200 份文本，每份前 1 Mi 字符。专业静态解析另有文件大小限制。
- Run 可用 inspect_job 核验原有 Slurm 格式，也可用 inspect_runs(path=".") 审计普通项目；没有 sacct.psv 或运行日志时仍可调查静态代码。
- Slurm 专业入口目前要求 00-log/sacct.psv 和对应 out/err，命令映射只支持单条 python 脚本 输入 输出。Rscript、source、bash 等普通运行记录使用 inspect_runs；不声称支持任意集群日志格式。
- report.py 优先保留非空回答并校验引用；只有没有回答时才用观察兜底，仅清单时明确无法确认执行顺序。
- 暂未实现连续会话、任意科研格式的完整解析和 Benchmark 对照实验。

## 本地自动测试

    .\.venv\Scripts\python.exe -B -m unittest discover -s tests -v

测试使用临时合成项目、注入的假决策源和真实官方 Swarm 循环，无需 Key、不调用模型。四岗位的工具暴露和后端路径/类型权限同时受限；成果保存在每次调查的 task、code、runs、trace、evidence、gaps 中。Trace 仅根据已交付台账、静态依赖和报告引用建图，缺证时交回 Manager。

## R 与普通项目支持范围

- Code 的 inspect_script 支持 R 的 source、read.csv/read.table/read.delim/readRDS、write.csv/write.table/saveRDS、ggsave，记录路径、行号、读写或调用关系。只识别字面量及简单字符串常量，不执行脚本；这不是完整 R 语法解析。动态表达式、setwd、条件、循环或函数体保留缺口；相对路径默认仅按项目根解释。
- Run 的 inspect_runs 可指定项目内目录或运行记录文件。接受 .Rhistory、.log/.out/.err/.stdout/.stderr、stdout/stderr，以及 terminal/console/history/session 等前缀的 .txt；logs、log、history、00-log 内的普通运行文本也可读取。每次最多检查 5000 个目录项、200 份文本，每份最大 1 MiB、最多 200 次调用。仅在项目内读取，不扫描用户主目录。
- 支持简单 Rscript、source(...)、python/python3、bash/sh 调用；不展开 shell 变量或复合命令。只有调用、END、现有产物、行数或空 err 均不能证明成功。明确的 EXIT_CODE=0（也接受 ExitCode、exit code、returncode 等常见标签）且没有已知矛盾才能标为确认成功；零码与错误同时出现则标为证据冲突。孤立错误没有对应命令时无法确认具体脚本状态。
- 日志可记录 CWD=. 或项目内相对目录、START=、END=、INPUT=、OUTPUT=，以及 sha256sum 格式的历史摘要。缺少工作目录时路径只是候选，不对猜测的当前源码做版本核验；缺少历史摘要时不能证明当前文件与历史运行一致。同名 stdout/stderr 只有一个调用时才合并，多次调用的错误归属不猜测。日志通常不完整，“确认成功”仅指记录支持进程成功，不代表科研结论成立。
- 报告分别展示代码设计上的部分依赖与有记录支持的实际执行情况，不按文件名或时间强排。影响分析的 outputs/reports 是已核实的历史关系，candidates 是待核验路径影响，unknown 是未知项；不自动重跑。

R 与普通项目回归位于 tests/test_stage_two.py，使用同一条 unittest discover 命令；测试均使用临时合成数据。

## 实时调查与故障诊断

- 首页按“提问 → 实时调查 → 最终回答”组织，取消离线模式和固定演示流程。仅参与调查的岗位会显示活动，未派出的岗位保留“未参与”。进度来自真实决策、工具调用和 Swarm 交接，不使用动画或事后回放生成。
- POST /ask/stream 使用 UTF-8 NDJSON，一行一个事件并立即 flush，不设置完整响应的 Content-Length。事件包含独立序号、角色、动作、工具、状态、实际交接目标、耗时和证据编号；不包含原始工具参数、源码、日志全文或模型内部推理。这是调查事件流，不是模型回答的逐字流。
- Host、Origin、请求大小和路径边界检查继续生效。未启用模型、配置缺失或问题无效时，开流前返回 JSON 错误；开流后用唯一 error 事件终止，不再发送第二组 HTTP 响应头。新页面请求须带 confirmed=true；旧 /ask 保留显式 mode=model 的客户端兼容入口，旧 offline 模式会明确拒绝。
- 点击停止或关闭页面后，服务端停止后续工具和模型请求，并保存已有观察。同步 SDK 中已经发出的请求可能要等当前返回或超时后才能释放；不会再重试或启动下一轮。模型和事件出口按调查创建，不使用共享队列。
- 回答置于进度区下方，证据、轨迹和报告下载可展开。浏览器只收到回答、来源索引和精简轨迹；完整上下文及原始观察只保存在本地 output。并发报告使用独立文件名，不覆盖历史报告。Slurm 详情按需展开，解析失败或没有任务不会阻塞提问。

实时调查回归位于 tests/test_stage_three.py，使用临时合成项目、注入假决策和真实回环 HTTP 请求，完全不调用真实模型。可选的 Node 18+ 用于前端流读取器和素材检查；未安装时 Python 回归会跳过对应 Node 测试项，其他测试照常运行。单独运行前端测试：

    node --test tests/test_stream.cjs

手动验证时，以 --allow-model 启动后确认可发送资料再提问，观察事件先于最终回答到达；调查中点击停止，检查步骤仍保留。开发回归不代表已验证真实模型连接或浏览器表现。

如果 /ask/stream 返回 HTTP 200 后显示中断，200 只说明流已开启。页面会区分模型鉴权、连接、超时、请求格式等错误；下载 JSON 的 failure 字段和本地报告 usage.diagnostics 保留错误类型、HTTP 状态及白名单诊断代码，不保留密钥、完整请求或网关原始报错。favicon.ico 的 404 不影响调查。旧报告缺少错误类型时无法事后还原，需要重启工作台后再复现一次。

超时会进一步区分 connect、read、write、pool；异常链不能确定阶段时明确记录 unknown。TCP 端口可达不等于模型服务已经处理请求，read 超时也不能单独证明模型正在推理。CFFF 指定域名继续直连，不使用环境变量代理。

连接、写入和连接池等待上限各为 10 秒，读取等待默认 45 秒。启动时可显式调整读取等待，不用编辑 .env 或系统代理：

    & $py -B ui.py "$Project" --port 8767 --allow-model --model-read-timeout 120

CLI 同样支持 --model-read-timeout，允许 1 到 300 秒的整数。该值是 HTTP 读取等待上限，不是整个调查的总时限；延长它不会提升服务的响应速度。网络超时不自动重试，客户端断开后不再发起下一次请求。首次模型请求事件会显示实际读取等待上限，失败时 failure.timeout_phase 与 failure.timeouts 会记录阶段和配置，便于定位。

## 合成样例与演示问题

examples 下的两个项目均为从零编写的虚构材料；日志是构造的调查证据，不代表脚本曾在本机执行。无需运行样例脚本，也不要求安装 R。不要以整个仓库或 examples 作为调查目录，否则会把测试说明和预期答案混入证据。

| 调查目录 | 材料与刻意保留的缺口 |
|---|---|
| examples/non_slurm | 两个 R 脚本、一个 Python 脚本和一个 Shell 入口；终端只核实了准备步骤，.Rhistory 只记了一次调用，另外保留动态 source 路径 |
| examples/slurm | 4 条任务记录；失败留下表头，历史脚本阈值不同，同名结果及两次写入的共享路径，两个报告引用 |

可以直接复制以下问题。右侧是人工验收应检查的事实，不要求模型使用固定措辞或始终调用所有岗位。

| 问题 | 选择的项目与预期观察 |
|---|---|
| 这个项目的代码设计上按什么顺序运行？实际执行顺序能确认到哪一步？ | non_slurm：静态依赖为准备 → 筛选 → 汇总，pipeline.sh 包含这些调用；只有准备步骤有明确零退出码及版本摘要。.Rhistory 中的汇总调用未证实成功，筛选结果文件存在也不能证明执行过，不能跨日志按文件名或修改时间强排 |
| 任务 73101 为什么失败？它留下的文件能否证明运行成功？ | slurm：输入缺少 score 列，00-log/73101.err 第 4 行是 KeyError: 'score'，调度为 FAILED、退出码 1:0，输出只有表头。文件存在或摘要一致不能把失败改判为成功 |
| 周报里的 8 个样本来自哪个任务和脚本版本？如果改动该脚本，要优先复核哪些结果和报告位置？ | slurm：03_report/weekly.md 第 3 行明确引用 run_73104 的 selected.csv；73104 的历史脚本摘要对应 versions/02_filter_v1.py，阈值 4、保留 8 行，当前 02_filter.py 阈值为 6，已经不同。先复核该产物及周报第 3 行；shared/selected.csv 被 73102、73103 两次写入，其关联报告 ambiguous.md 第 3 行仍是候选，不自动重跑 |

选择无 Slurm 样例并启动：

    $py = '.\.venv\Scripts\python.exe'
    $Project = (Resolve-Path -LiteralPath '.\examples\non_slurm').Path
    & $py -B ui.py "$Project" --port 8767 --allow-model

切换到 Slurm 样例可在网页填写其完整路径；也可先停止工作台，再指定目录启动：

    $Project = (Resolve-Path -LiteralPath '.\examples\slurm').Path
    & $py -B ui.py "$Project" --port 8767 --allow-model

真实提问需要有效的模型配置、显式联网及页面发送确认，可能产生费用，并会向远程服务发送必要的项目片段。基础脱敏不是彻底移除敏感信息的保证。下面的自动回归不读取真实项目，不需要 Key，不调用模型。

### 无 Key 回归

    & .\.venv\Scripts\python.exe -B -m unittest discover -s tests -v

样例回归位于 tests/test_stage_four.py。测试先复制合成项目到临时目录，再用真实工具和官方 Swarm 核验计数、失败、报告引用、版本变化、权限拒绝和并发 HTTP 事件；只有测试里使用假决策，生产入口没有样例问题、路径或任务号的固定回答。

Node 可选检查可单独运行：

    node --test tests/test_stream.cjs tests/test_examples.cjs tests/test_git_command.cjs tests/test_project_ui.cjs

Git 检查会先查找可执行文件，再尝试 Windows 的 Program Files 中常见 Git 安装位置，不修改 PATH。若都找不到，素材与摘要检查仍运行，只有两项 Git 检查明确标为 SKIP；Python 包装项也会显示 skipped，表示发布检查尚未验证，不是全部验收通过。请在能直接调用 Git 的终端补跑上述 Node 命令。权限被拒绝、Git 返回错误或检查断言失败仍会报错，不会被当作缺少 Git 跳过。

examples/manifest.json 在调查目录之外登记文件摘要与历史字节来源；.gitattributes 固定 examples 的 LF。修改样例时须同时核实日志、CSV、历史版本和摘要，不能通过重跑样例脚本或随意重算摘要来掩盖不一致。

### 本地发布前核对

以下均为只读检查，不执行 Git 提交、推送或清理：

    git status --short
    git diff --check
    git ls-files -- .env .venv output '*.pem' '*.key'
    git check-attr text eol -- examples/slurm/00-log/73104.out

敏感路径的 ls-files 检查应无输出；样例日志的 eol 应为 lf。素材检查还会验证所有样例没有被忽略，候选文件路径不含 .env、虚拟环境、本地输出或私有项目目录；它不读取 .env，也不代替对既有文件内容的人工秘密审阅。人工浏览器体验与真实服务连接需要另行验收，单元测试通过不代表实网测试通过。
