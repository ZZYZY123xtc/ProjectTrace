# ProjectTrace

基于官方 OpenAI Swarm 的本地科研项目调查助手。Python 提供只读文件工具，模型阅读必要资料、调用工具并综合证据。

支持文件清单与计数、文本分段读取、代码用途调查、历史运行证据检查、数据来源和下游影响分析。调查报告保存在工具自己的 output 目录。

## 安装和运行

环境为 Windows PowerShell、Python 3.11，开发使用 Python 3.11.9。安装官方 Swarm 时需要 Git，依赖固定在 requirements.txt 中。

    python -m venv .venv
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt

从本目录启动工作台，项目路径可以替换成自己的目录。

    $py = '.\.venv\Scripts\python.exe'
    $Project = 'D:\你的科研项目'
    & $py -B ui.py "$Project" --port 8767

打开 http://127.0.0.1:8767 。离线模式仅用于目录浏览，不进行模型分析。指定目录在启动时绑定，每次提问都是独立调查。

## 模型配置

推荐使用本目录的 .env 配置文件。首次配置时复制示例，已有 .env 时直接编辑，避免覆盖。

    if (!(Test-Path .env)) { Copy-Item .env.example .env }
    notepad .env

填写三个字段。OPENAI 前缀表示兼容接口协议，可用于OpenAI 及其他提供兼容接口的服务。

    OPENAI_BASE_URL=服务提供的API根地址
    OPENAI_MODEL=服务提供的模型ID
    OPENAI_API_KEY=自己的密钥

保存后启动，之后重新打开 PowerShell 也无需再次输入密钥。

    & $py -B ui.py "$Project" --port 8767 --allow-model

刷新页面并选择“联网模型”。也可直接运行命令行。

    & $py -B main.py "$Project" --mode model --ask "请调查项目的科研逻辑和实际运行证据"

模型模式会先检查工具调用兼容性，然后发送问题、必要的项目相对路径和脱敏文本片段，可能产生服务费用。基础脱敏不能保证移除所有科研敏感内容。
程序始终读取 ProjectTrace 工具目录的 .env，不读取被调查科研项目中的 .env；不执行文件中的表达式或变量插值。重启工作台可加载修改后的配置。

## 代码结构和阅读顺序

| 文件 | 作用 |
|---|---|
| ui.py、web/ | 本地工作台与页面交互 |
| main.py | 命令行调查入口 |
| agents.py | Explorer、Analyst、Reviewer 及工具、交接函数 |
| agent_loop.py | 调用官方 Swarm，处理预算、工具结果和停止 |
| agent_state.py | 共享调查状态及引用提示 |
| tools.py | 工具注册、参数检查、证据编号与调用记录 |
| project_files.py | 通用目录、文件搜索、文本搜索及分页阅读 |
| model.py、model_messages.py | 模型连接、响应处理、消息脱敏和用量统计 |
| settings.py | 从工具目录 .env 或环境变量读取模型配置 |
| report.py | 回答、证据兜底和 Markdown 报告 |
| offline.py | 不联网的目录浏览基线 |
| tool_actions.py | 将已有专业分析函数接入工具层 |
| scanner.py、versions.py | 文件属性扫描、哈希和历史清单比较 |
| memory.py、schema.sql | SQLite 项目快照 |
| scripts.py | Python 与简单 Shell 静态结构分析 |
| job_logs.py、jobs.py | 特定格式的 Slurm 任务及日志核验 |
| lineage.py、impact.py | 数据关系和下游影响分析 |

先读 agents.py，理解 Agent.functions 中普通工具与交接函数。交接函数直接返回目标 Agent，由官方 Swarm 切换角色。
再读 tools.py、project_files.py，最后读 agent_loop.py 和 model.py，理解模型如何根据工具观察继续调查。
官方实现安装在 .venv/Lib/site-packages/swarm，核心文件为 types.py、core.py、util.py。

## 当前边界

- 单个 Agent 可以直接回答，复杂调查按需交接；默认最多 20 次决策、4 次交接、1 次退回复核。
- 文件名搜索最多检查 5000 个目录项，默认跳过环境和依赖。目录、搜索结果可分页，未完成扫描会标注范围。
- 文本每次最多读取 80 行，每行保留最多 400 字符；通过 next_start 继续阅读。支持 UTF-8、GB18030、带 BOM 的 UTF-16。
- 内容搜索最多检查 200 份文本，每份前 1 Mi 字符。专业静态解析另有文件大小限制。
- 查询目录稍微有些固定，主要适配slurm提交后的过程文件，此处需修改
- 当前 report.py 仍有已知问题：当调查只做了文件搜索或目录浏览时，会优先输出文件统计，可能覆盖用户关于用途或执行顺序的回答。本次整理保留了该行为，尚未修复。
- 暂未实现连续会话、任意科研格式的完整解析和 Benchmark 对照实验。
