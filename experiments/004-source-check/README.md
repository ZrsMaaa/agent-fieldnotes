# 第 004 次实测：让财务答案经得起相邻报告核对

苹果 2024 财年净销售额是多少？业绩公告附表的同一行出现四个数字。94,930 和 391,035 都来自当期，但前者覆盖三个月，后者覆盖十二个月。单靠命中公司、指标和年份，仍会答错。[FY2024 原始 PDF 第 1 页](https://www.apple.com/newsroom/pdfs/fy2024-q4/FY24_Q4_Consolidated_Financial_Statements.pdf#page=1)

| 报告期 | 截止日 | 全年净销售额，百万美元 | 交叉核对 |
| --- | --- | ---: | --- |
| FY2024 | 2024-09-28 | 391,035 | 与 FY2025 报表中的上年比较列一致 |
| FY2023 | 2023-09-30 | 383,285 | 与 FY2023 报表中的本年列一致 |

根据上述两个金额计算，同比增长 2.02%。数据出自同一发行人的三份未经审计的季度业绩公告，表名为 *Condensed Consolidated Statements of Operations*。其中 FY2025 报告仅用于事后交叉核验。若问题限定在 FY2024 结果公布当天，FY2025 文件当时尚未发布。[FY2023 原表](https://www.apple.com/newsroom/pdfs/fy2023-q4/FY23_Q4_Consolidated_Financial_Statements.pdf#page=1) · [FY2025 原表](https://www.apple.com/newsroom/pdfs/fy2025-q4/FY25_Q4_Consolidated_Financial_Statements.pdf#page=1)

## 复跑

在本实验目录中运行。初次在线运行通过 Requests 读取三个已知的苹果新闻稿，Beautiful Soup 在每个页面发现实际 PDF 下载地址，pypdf 从第 1 页抽取表头和完整的净销售额行。脚本检查单位、四列日期、两组期间以及相邻报告的同一期间和金额，再生成 [result.json](result.json)。

```shell
python -m pip install -r requirements.txt
python apple_sales.py
python apple_sales.py --offline
```

默认缓存位于本目录的 `.cache/`，约 14 MiB。首次下载后，离线命令只读取本地文件。已有缓存会被复用，改用新的缓存目录可重新抓取来源；例如 `python apple_sales.py --cache-dir another-cache --output another-result.json`。预期两次都输出 `[391035, 383285], change 2.02%`。每个证据条目保留原始公告 URL、PDF URL、PDF 的 SHA-256、页码、列序和单位。

## 适用范围

这次从三个已知的发行人公告入口查附件，检查只适配这三份版式相同的报表。pypdf 对其中两份 PDF 的行名抽取为 `Total  net  sal es`；脚本容忍该处空格差异，再检查目标行后面紧邻的 `Cost of sales`。pypdf 也会对部分文件提示无效的对象偏移，所用表格仍可核验。本次请求 SEC 的 submissions 和 companyconcept 接口时得到 HTTP 403，数字核验全部基于苹果原始附件。[发行人公告](https://www.apple.com/newsroom/2024/10/apple-reports-fourth-quarter-results/)
