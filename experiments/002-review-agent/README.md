# 财报答对了数字，复核员还该查什么？

这个实验现在也支持异步交接。取数员提交新版本后，复核员对旧稿的批准还能生效吗？新实现提供可恢复的本地审核记录、并发测试及真实模型回放。[当前迭代与一分钟复跑](reliable-handoff.md)

苹果 FY2024 的净销售额是 391,035 百万美元，也可以写成 391.035 十亿美元。如果答案照抄这串数字，却引用净利润那一行，数字比对仍会通过。本例用两种离线实验观察这种差别。运行环境是 Python 3.13.1 与 AG2 1.4.1。

## 复跑

在独立 Python 环境中，进入本目录执行以下命令。安装完成后，两个脚本都能离线运行，不需要模型密钥。

```console
python -m pip install -r requirements.txt
python replay.py
python handoff.py
```

## 实验一：同一批答案，两种判定

`replay.py` 使用 AG2 的 `TestConfig` 给一个 Agent 逐题注入已写好的 JSON 答案，再由 `eval.run_agent` 调用两个自定义评分函数。一个只比数值，另一个还检查财年、单位换算和约定的文件、表名、行名。

| 测试答复 | 只比数值 | 加入财年、单位和来源 |
| --- | --- | --- |
| 正确的 FY2024 或 FY2023 收入 | 接受 | 接受 |
| 用 FY2023 的真实收入回答 FY2024 的问题 | 拒绝 | 拒绝 |
| 数值符合 FY2024，却标成 FY2023 | 接受 | 拒绝 |
| 数值为 391035，单位却写十亿美元 | 接受 | 拒绝 |
| 缺来源，或指向同份报表的净利润行 | 接受 | 拒绝 |
| 正确换算成 391.035 十亿美元 | 拒绝 | 接受 |

数值规则在八例中有三例与预设判定相符，完整规则八例相符。八例是手工选定的边界，不能用于估计真实使用的准确率。来源检查只匹配本例预先核实的一组标识；它没有在运行时打开引用、判断句子是否有依据，也不接受其他等效披露。[逐题结果](results.json)

## 实验二：把错列退回给取数员

`handoff.py` 创建两个具名 AG2 Agent，由脚本通过各自的 `ask` 入口传递结构化消息。取数员收到两年的表格快照，复核员根据一份单独存放的参考值检查请求年度、金额和来源，判定通过或退回。二者的行为均由本地 Python 规则实现，无在线模型推理。

在正常对照中，取数员交出 FY2024 的数据，复核员一次通过，共两条消息。注入“第一次读相邻列”的故障后，取数员先交出了 FY2023 的 383,285 百万美元。复核员指出年度和金额不符，取数员按目标年度重选，第二次通过，共四条消息。最多允许两次提交，只有收到退回决定才会启动修订。这证明结构化退回和终止路径能运行；自然语言理解、未知错误发现和自主纠错能力仍需另外评估。[消息记录](handoff.json)

## Can the reviewer resume after approval in the OpenAI Agents SDK?

The reader looks up Apple's FY2024 net sales and hands the draft to a reviewer. Publication pauses for approval. In the JSON cases, the first Python process saves the checkpoint and exits normally. A fresh process reopens SQLite, rebuilds the agents, and attempts to restore the checkpoint. On approval, the publication tool checks the pending ticket and verifies the claim against local evidence before writing it to SQLite. The SDK uses local `ScriptedModel` responses. After installation, the replay runs offline without an API key or model charges.

Run these commands from this directory in a separate Python environment.

```console
python -m pip install -r requirements-openai-agents.txt
python sdk_handoff_replay.py
python sdk_handoff_replay.py --json
```

| Case | Tool history policy | `read_report` items in reviewer requests, before / after approval | Final state |
| --- | --- | --- | --- |
| `filtered-json` | Read and hand off in one turn, remove tools at handoff | 0 / no second request | Restore raises `UserError`. Draft awaits review. |
| `filtered-memory` | Same handoff filter, resume in memory | 0 / 0 | Published |
| `unfiltered-json` | Read and hand off in one turn, retain history | 2 / 2 | Published |
| `split-turn-json` | Read first, hand off on the next turn, remove tools at handoff | 0 / 0 | Published |
| `request-only-json` | Read and hand off in one turn, filter the reviewer's model requests | 0 / 0 | Published |

Two visible items are one tool call and its result. Every case executes the read once. Each successful case executes publication once. For `request-only-json`, `--json` shows the Apple cell (`net-sales-3`, USD 391,035 million) recovered from the checkpoint under `checkpoint_read_output`. The reviewer never receives that call or result in its model requests. Sensitive data in the saved checkpoint still needs separate handling. The same-turn restore failure is documented for `openai-agents==0.27.0`. [Upstream issue #6408](https://github.com/openai/openai-agents-python/issues/6408) · [Upstream handoff guidance](https://github.com/openai/openai-agents-python/blob/2a7678af466b8e67f84b108fa6637e4423795a97/docs/handoffs.md#L154-L160)

## 对照事实

在 Apple 2024 Form 10-K 的 Consolidated Statements of Operations 表中，Total net sales 为 FY2024 的 391,035、FY2023 的 383,285，表头单位为百万美元。SEC Company Facts 中用相同申报编号 `0000320193-24-000123` 查 `RevenueFromContractWithCustomerExcludingAssessedTax` 的年度记录，也可核对原始美元值及期末日（2024-09-28 和 2023-09-30）。[Apple 10-K](https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl-20240928.htm) · [SEC Company Facts](https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json) · [AG2 发布包](https://pypi.org/project/ag2/1.4.1/)
