# 同一个取数工具，两个财年的并行委派

一个父 Agent 在同一批请求里调用两次 `lookup`，分别查询苹果 FY2024 和 FY2023 的全年净销售额。两次调用共用工具名，各有独立的调用 ID。父 Agent 需要能把每份回答里的金额和来源单元格对应回原请求。[苹果财报原表，第 1 页](https://www.apple.com/newsroom/pdfs/fy2024-q4/FY24_Q4_Consolidated_Financial_Statements.pdf#page=1) · [离线输入](../006-claim-check/apple.json)

| 父调用 ID | 财年 | 来源单元格 | 金额，百万美元 |
| --- | --- | --- | ---: |
| `lookup-2024` | FY2024 | `net-sales-3` | 391,035 |
| `lookup-2023` | FY2023 | `net-sales-4` | 383,285 |

smolagents 社区在 #1781 讨论了并行委派共用运行状态的问题。Zoe14 在讨论中提出每次调用新建子 Agent。本例把这个办法封装成可注册的工具，并核对父 Agent 实际收到的数据。[原讨论与 Zoe14 的建议](https://github.com/huggingface/smolagents/issues/1781#issuecomment-3352517035)

在 1.26.0 的本地对照中，每种方式各运行 20 批。复跑程序用事件控制重叠顺序，并检查父 Agent 的工具结果和下一轮模型输入。

| 调用方式 | FY2024 收到的单元格 | FY2023 收到的单元格 |
| --- | --- | --- |
| 串行共享一个子 Agent | `net-sales-3` | `net-sales-4` |
| 并行共享一个子 Agent | `net-sales-4`，错误 | `net-sales-4` |
| 并行为每次委派使用独立子 Agent | `net-sales-3` | `net-sales-4` |
| 并行时由工厂为每次委派新建子 Agent | `net-sales-3` | `net-sales-4` |

## 接入父 Agent

`IsolatedDelegate` 是一个普通的 smolagents 工具。把它放进父 Agent 的 `tools` 列表。每次委派时，工具调用工厂，然后把任务和可选的 `additional_args` 传给新子 Agent。

```python
from smolagents import ToolCallingAgent
from isolated_delegate import IsolatedDelegate


def make_reader():
    return ToolCallingAgent(
        name="reader",
        description="Read a financial report.",
        tools=[make_lookup_tool()],
        model=make_reader_model(),
    )


reader = IsolatedDelegate("reader", "Read a financial report.", make_reader)
manager = ToolCallingAgent(tools=[reader], model=manager_model)
```

这里的 `make_lookup_tool`、`make_reader_model` 和 `manager_model` 由应用提供。工厂每次须返回新的子 Agent。这样每次调用都有自己的运行记忆和任务参数。如果工厂复用带可变状态的工具或模型客户端，这些对象仍由应用管理。需要跨轮延续同一子 Agent 对话的任务，应单独管理它的生命周期。[适配器代码](isolated_delegate.py)

## 离线复跑

使用 Python 3.13，在本目录执行以下命令。首次安装依赖需要网络。实验使用脚本模型和本地财报快照，运行时无需模型密钥。

```shell
python -m pip install -r requirements.txt
python -m unittest discover -v
python replay.py --repeat 5
```

单元测试检查一轮传入的 `source_cell` 是否会留在下一轮。重放程序比较串行共享、并行共享、并行独立和并行工厂四种情况。每个调用的工具结果及父模型下一步收到的报告都必须与对应财年一致。共享 Agent 的并行对照预期重现错配，以便检测当前行为是否变化。复跑次数用于检查这条路由在指定环境中的行为，无法据此估计其他应用的出错频率。[可运行示例](replay.py)

## 候选修复能否保留子 Agent 的完成回调

应用可以通过 `FinalAnswerStep` 回调记录每项取数任务的最终答案。要验收一个候选版本，运行以下命令。第一条验证每次新建子 Agent 的方式。第二条检查两次并行委派共用同一个子 Agent 的结果，在 1.26.0 上预期退出码为 1。

```shell
python audit.py --mode parallel_factory
python audit.py --mode parallel_shared
```

省略 `--mode` 可运行全部五组对照。[验收脚本](audit.py) 在 JSON 中分别报告两项检查，任一项失败时以 1 退出。

- `receipts_match_requests` 按调用 ID 核对父模型下一轮读到的报告（`parent_model_input`）、工具流回执（`parent_receipts`）和财报来源。三处的完整单元格必须一致。
- `callbacks_match_receipts` 要求每个请求恰好收到一次完成回调，且 `step.output` 中的单元格与该请求的流式回执一致。回调从当时的 `agent.task` 读取财年，本例中每个财年对应唯一的父调用 ID。即使某个请求的回执和回调都缺失，这项检查也会失败。

如果某条记录缺少调用 ID、同一 ID 重复出现，或 ID 与单元格的数量不符，对应的映射显示为 `null`。如果只有父模型读到的两个 ID 对调，第一项检查失败，第二项仍可通过。一次回调未能提供唯一可解析的单元格时，`worker_final_answers` 中该次记录为 `null`，父端回执仍可核对。

| smolagents 版本 | 同一子 Agent 并行取数 | 两个不同子 Agent 同批取数 |
| --- | --- | --- |
| 发布版 1.26.0、上游主线 `cc46784`、候选补丁的父提交 `d977b06` | 两份报告都返回 FY2023，两次回调也都记录在 FY2023 任务下 | 报告正确，两个任务各收到一次回调 |
| wingding12 的候选补丁 `bdb6fa6` | 两份报告各自返回正确财年，收到 0 次回调 | 报告正确，收到 0 次回调 |

上述四个源码或发布版本各跑了五种模式，每种模式按指定时序复跑 20 批，读数均一致。候选补丁上，父 Agent 单独委派一次时收到 1 次回调。同一步发出两个委派，即使限制为一个执行线程，仍收到 0 次。使用每次新建子 Agent 的工具时，两个任务各收到 1 次。该补丁为同批委派复制子 Agent 时新建了回调注册表，其中只注册了监控回调。[上游主线](https://github.com/huggingface/smolagents/tree/cc4678498680a31d22755137c40b4d62e78c2ff1) · [候选补丁与父提交的差异](https://github.com/huggingface/smolagents/compare/d977b068ff0f71a6ac1fcc6cd1a22b3480e160cd...bdb6fa6fe9a95768c183bef2f7ce625f08b61a0b) · [上游 PR #1957](https://github.com/huggingface/smolagents/pull/1957)

### 复验历史提交

父提交 `d977b06` 和候选补丁 `bdb6fa6` 都显示为 `1.25.0.dev0`。两者的 `pyproject.toml` 都要求 `huggingface-hub>=0.31.2,<1.0.0`。只设置 `PYTHONPATH` 会沿用当前环境的依赖，发布版环境中的 Hub 2.7.0 超出了这个范围。

为待测提交单独创建并激活 Python 3.13 虚拟环境。清除先前指向其他源码的 `PYTHONPATH`。在本实验目录运行以下命令，将 `/path/to/smolagents` 换成已检出目标提交的仓库根目录。这里直接安装该提交及其声明的依赖，跳过固定发布版的 `requirements.txt`。

```shell
git -C "/path/to/smolagents" rev-parse HEAD
python -m pip install -e "/path/to/smolagents" "huggingface-hub==0.36.2"
python -m pip check
python -c "import smolagents, huggingface_hub; print(smolagents.__file__, huggingface_hub.__version__)"
python audit.py
```

核对提交号、源码加载路径和 Hub 版本。使用 Hub 0.36.2 复跑时，两个提交的五种模式各跑了 20 批，结果与上表一致。两次完整审计均预期以 1 退出，具体失败项见 JSON。
