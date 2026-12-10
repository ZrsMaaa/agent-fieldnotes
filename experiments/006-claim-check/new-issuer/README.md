# 新发行人对照 · Amazon

Amazon 的第四季度业绩公告把上年放在本年前面。在未经审计的合并经营报表中，`Total net sales` 一行的四格依次为 2023 年第四季度、2024 年第四季度、2023 年全年、2024 年全年。年度净销售额从 574,785 增至 637,959 百万美元。本次只有一个指标，范围限于这份 HTML 的版式。[Amazon 发行人原表](https://ir.aboutamazon.com/news-release/news-release-details/2025/Amazon-com-Announces-Fourth-Quarter-Results/default.aspx) · [逐格快照](evidence.json)

构建脚本在 `Consolidated Statements of Operations` 中核对发行人和单位，将 `colspan` 展开，再对齐期间、年份和金额。四个单元格的 ID 由表内从零计数的行列位置构成。证据文件记录整页 HTML 和标准化单元格的 SHA-256。网站更新外围页面时，即使数值没有变，整页摘要也可能变化。[构建代码](build.py)

下表是按发行人原表独立写下的三个检查样例。问题均为“Amazon 2024 财年总净销售额是多少”，引文均指向上方发行人公告。

| 回答金额（百万美元） | 引用 ID | 预期结果 | 理由 |
| ---: | --- | --- | --- |
| 637,959 | `ops-r8-c14` | verified | 十二个月栏的年份和金额一致 |
| 187,792 | `ops-r8-c6` | contradicted | 该格只覆盖三个月，不能证明全年 |
| 637,959 | `unlisted-cell` | insufficient_evidence | 该 ID 无法定位，金额正确仍缺少引用证据 |

给模型的片段包含四个单元格、原列标题和来源，未附题目与期望判断。快照及片段均可直接离线使用。[模型输入](excerpt.txt)

## 从原表复跑

在本目录的 Python 3.11 或更新版本环境中运行。已有发行人页面的原始 HTML 时，可运行 `python build.py --html /path/to/release.html`。两种入口都更新本目录下的快照和片段。

```shell
python -m pip install -r requirements.txt
python build.py
```
