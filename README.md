# ProjectTrace

接手一个科研项目，面对一堆脚本、日志和结果表，怎么知道哪些步骤真的跑过，报告里的数字又是从哪来的？

ProjectTrace 是一个本地科研项目调查助手。你用中文提问，它只读检查项目文件，把结论、证据和仍不能确认的部分写进报告，保存在工具自身的 `output/`。不执行科研脚本，不自动重跑任务。

## 试一个问题

> 任务 73101 为什么失败？它留下的文件能证明运行成功吗？

在仓库的[合成样例](examples/slurm)里，答案是**不能**：

- [任务记录](examples/slurm/00-log/sacct.psv)显示 `FAILED`，退出码为 `1:0`。
- [错误日志](examples/slurm/00-log/73101.err)显示 `KeyError: 'score'`；[输入表](examples/slurm/01_data/missing_score.csv)确实缺少 `score` 列。
- [筛选脚本](examples/slurm/00_scripts/01_filter.py)先写表头，再读取分数。因此即使任务失败，[残留结果](examples/slurm/02_results/run_73101/selected.csv)仍然存在，但只有表头。

还可以问：周报里的 8 个样本来自哪次运行？当时用的脚本和现在一样吗？文件存在不等于运行成功；缺少记录时，也不能仅凭文件名或时间戳确定最终版本。

## 快速开始

安装 Python 3.11 和 Git，下载仓库后，在项目根目录打开 Windows PowerShell。已有 `.venv` 时跳过创建：

```powershell
if (!(Test-Path -LiteralPath '.\.venv\Scripts\python.exe')) { py -3.11 -m venv .venv }
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (!(Test-Path -LiteralPath '.env')) { Copy-Item .env.example .env }
notepad .env
```

在 `.env` 中填写 `OPENAI_BASE_URL`、`OPENAI_MODEL`、`OPENAI_API_KEY`，使用兼容 OpenAI 接口的服务。保存后启动，目录可以进入网页后再选：

```powershell
.\.venv\Scripts\python.exe -B ui.py --port 8767 --allow-model
```

打开[本地工作台](http://127.0.0.1:8767)，在“更换项目目录”填写合成样例的完整路径；可运行 `(Resolve-Path .\examples\slurm).Path` 获取。选择目录本身不调用模型，确认资料可发送后，再复制上面的问题提问。

**使用边界：** 提问会向模型服务发送问题、必要的相对路径和脱敏片段，可能产生费用；脱敏不能保证移除全部敏感信息。先用合成样例，不要提交 `.env`。引用和结构校验不等于结论必然正确；调查可能因缺证、预算或接口异常未完成。

## 开发与测试

项目用官方 OpenAI Swarm 按需协调 Manager、Code、Run、Trace，分别负责汇总、代码、运行证据和来源追溯。本地回归无需 API 密钥，不调用真实模型：

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
```

完整配置、支持范围、实现及测试细节见[开发与使用说明](docs/DEVELOPMENT.md)；更多问题见[样例说明](examples/README.md)，开发约定见 [AGENTS.md](AGENTS.md)。自动回归通过不代表真实模型和浏览器已经验收。
