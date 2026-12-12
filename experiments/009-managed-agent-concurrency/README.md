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
