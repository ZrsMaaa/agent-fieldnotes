# 查完再交接：复核员能读到取数员的工具结果吗？

Reader 在同一条模型消息里请求查询苹果 FY2024 净销售额，并将对话交给 Reviewer。查询返回收入、单位、表格行列和来源页。我们在 Reviewer 的模型入口记录实际收到的消息，并在工具内独立计数。两个角色使用离线脚本模型，LangChain Agent、Swarm 图、工具分发和检查点都由真实框架运行。[苹果财报数据](../006-claim-check/apple.json) · [上游问题与复现](https://github.com/langchain-ai/langgraph-swarm-py/issues/94#issuecomment-7613998442)

| 同一条模型消息，两种路由方式 | 查询执行次数 | Reviewer 收到的工具结果 ID | Reviewer 能读到的证据 |
| --- | ---: | --- | --- |
| Swarm 0.1.0 自带交接工具 | 1 | `handoff` | 查询结果缺失 |
| 等这批工具完成再交接 | 1 | `sales-lookup`、`handoff` | `net-sales-3`，391,035 百万美元，FY2024，原表第 1 页 |

## 复跑

在本目录的 Python 3.13 虚拟环境中运行。安装依赖后，两条验证命令均可离线执行，无需模型密钥。

```shell
python -m pip install -r requirements.txt
python replay.py
python -m unittest -v
```

`replay.py` 输出原版和实验版的两份记录。退出码 0 表示两组模型输入及查询次数都符合表中记录。测试还检查交接工具排在查询前面、多个普通工具、同一目标被请求两次、不同目标被同时请求，以及下一轮对话与双向交接。

## 接入已有 Swarm

这个适配器适用于用 `langchain.agents.create_agent` 构建的成员。给每个能发起交接的成员指定工具名和可到达的 Agent，然后在编译前为该成员添加路由。下面的 `reader_model`、`reviewer_model` 和 `lookup_sales` 由调用方提供。[完整示例](replay.py)

```python
from langchain.agents import create_agent
from langgraph_swarm import create_swarm
from batched_handoff import BatchHandoff

handoff = BatchHandoff("Reader", {"request_review": "Reviewer"})
reader = create_agent(reader_model, name="Reader", tools=[lookup_sales], middleware=[handoff])
reviewer = create_agent(reviewer_model, name="Reviewer")
builder = create_swarm([reader, reviewer], default_active_agent="Reader")
handoff.add_routes(builder)
app = builder.compile()
```

交接工具在子图内写入接班人和自己的回执。同一批工具返回后，发送方退出，父图将完整消息交给接班人。普通查询的消息内容和调用 ID 由原工具生成。一个批次只允许一次交接；模型发出两个交接请求时，即使目的地相同，适配器也会在分发任何工具前抛出 `AmbiguousHandoff`。这是本实验选择的语义，上游讨论仍在进行中。

## 暂停与恢复

- **查询自己等待批准。** 测试先关闭 SQLite，再重新连接数据库并构建新图。按原中断 ID 批准后，查询只读一次，Reviewer 收到与原调用 ID 匹配的实际结果。数据库在同一个 Python 进程内重新打开。
- **查询已经执行，另一个工具才暂停。** 三工具测试使用内存检查点，在同一实例上恢复。查询函数以同一个调用 ID 进入两次，Reviewer 最终收到一份查询结果、原始工具工件和审批结果。会写账或发送通知的工具需要在实际执行写入的一端处理重复请求。[恢复用例](test_batched_handoff.py)
