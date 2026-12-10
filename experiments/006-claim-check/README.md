# ClaimCheck · 把财报答案核对到单元格

本文保留实验时的代码和样本。要在自己的项目中使用 CLI 或 Python API，请查看独立维护的 [ClaimCheck](https://github.com/ZrsMaaa/claimcheck)。

问题问的是苹果全年营收，Agent 却交回第四季度营收。它准确抄下了金额，还附了正确的行和列。仅比对答案和引用，这个答复会通过。把用户要求的期间作为独立输入再核对一次，程序才会报告 `target.period`。

## 一分钟复跑

克隆仓库后在仓库根目录运行。Python 3.11 或更高版本即可，以下命令都可离线执行。

```shell
python experiments/006-claim-check/replay.py
python -m unittest discover -s tests -v
```

第一条命令通过真实命令行入口回放亚马逊的模型答复，以及苹果、微软、亚马逊的人工对照。要单独复现开头的例子，运行：

```shell
python -m claimcheck --evidence experiments/006-claim-check/apple.json --claim experiments/006-claim-check/quarter-answer.json --target experiments/006-claim-check/annual-question.json
```

输出中会看到 `contradicted`、`["target.period"]` 和原始列标题 `Three Months Ended September 28, 2024`。退出码 1 表示找到了矛盾。移除 `--target` 再运行，同一个答复的退出码变为 0，因为这次只要求证据能否支持该季度数。将输入答案换为 `correct-year.json`，全年目标和证据均能通过。[季度答复](quarter-answer.json) · [全年问题](annual-question.json) · [正确答复](correct-year.json)

## 接入自己的 Agent

三个输入由不同环节提供。调用方给出问题要求的公司、指标、财年和期间；Agent 提交主张、金额、单位及单元格引用；检索或解析程序提供独立的证据快照。同一答案生成器若还可以自行填写问题目标和证据，比较就失去了独立性。

```python
from claimcheck import verify

result = verify(evidence, claim, target)  # 三个输入均为已解析的 JSON 对象
```

工具用文档 URL 与单元格 ID 定位证据，逐项对照公司、指标、财年、期间以及换算后的金额。金额采用十进制字符串输入，用精确算术比较 `USD`、`USD million` 与 `USD billion`。来源和 ID 精确匹配。行名与列名会随结果返回，便于人工回查。[实现](../../claimcheck/) · [接口测试](../../tests/test_claimcheck.py)

| CLI 结果 | 含义 |
| --- | --- |
| `verified` · 0 | 在提供的快照中找到引用，各字段一致。如提供目标，答案也符合目标。 |
| `contradicted` · 1 | 已找到证据，但一个或多个字段冲突。`mismatches` 给出字段名。 |
| `insufficient_evidence` · 2 | 答复未引用来源，或提供的 URL、单元格 ID 无法在该快照定位。 |
| `invalid_input` · 3 | 输入不符合接口，例如重复 ID、金额格式错误或未知单位。Python API 在此情况下抛出 `ValueError`。 |

## 换一份报表，再让模型作答

前五篇实验使用苹果和微软。开发这次检查器时，另一路独立从亚马逊官方公告提取了四个净销售额单元格。亚马逊把上年排在本年前面。快照保留原表的期间、行列位置和来源摘要。[亚马逊原表及构建步骤](new-issuer/) · [苹果快照](apple.json) · [微软快照](microsoft.json)

一个单独启动的 Codex 模型在一次运行中看到这四格的可引用片段，按顺序回答以下问题。输入给出了列标题、单元格 ID、输出格式和“没有证据可以拒答”的规则；未给参考答案。回放保存的输出无需再调用模型。[模型输入片段](new-issuer/excerpt.txt) · [模型输出](model-answers.json)

| 提问 | 原始答复 | 检查结果 |
| --- | --- | --- |
| Amazon 2024 全年总净销售额，十亿美元 | 637.959，引用 `ops-r8-c14` | 字段与目标均相符 |
| Amazon 2023 第四季度总净销售额，百万美元 | 169,961，引用 `ops-r8-c2` | 字段与目标均相符 |
| Amazon 2024 全年运营费用 | 模型主动拒答 | 提供的片段只有净销售额，未出现运营费用行 |

这次模型阅读没有观察到自然错答。为检查故障路径，我们另外构造了“拿季度格证明全年”“金额正确但捏造引用 ID”和“引用正确但答非所问”三个错例，并用微软年报的首列全年数做正对照。回放会分别列出模型观察与人工对照。以上材料不足以估算真实金融问答的拦错率或误拒率。[回放脚本](replay.py)

## 能证明到哪一步

检查器证明的是结构化主张与**给定证据快照**是否一致。文档真伪、自然语言问题的结构化、PDF 或 HTML 解析的正确性，需要分别验证。解析器若把季度整列误标为全年，下游数值核对也可能放行。这里保留了从原文生成快照的路径，读者可以独立对照。[苹果解析实验](../001-financial-tables/) · [微软解析实验](../005-second-issuer/) · [转换脚本](build_examples.py)
