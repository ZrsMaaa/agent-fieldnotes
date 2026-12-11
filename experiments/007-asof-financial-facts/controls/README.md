# 同一天结束的财报指标，金额可以相差一整个季度

苹果在 2024 年 5 月 2 日公布 FY2024 第二季度业绩。附表第一页有两个截至 3 月 30 日的总净销售额，一个覆盖三个月，另一个覆盖六个月。若只索引发行人、指标和期末日，两者都会命中同一个问题。[公告发布日期](https://www.apple.com/newsroom/2024/05/apple-reports-second-quarter-results/) · [收入行及双层表头](https://www.apple.com/newsroom/pdfs/fy2024-q2/FY24_Q2_Consolidated_Financial_Statements.pdf#page=1)

| 验收项 | 限定资料截止日（含当天） | 已核对的期间 | 净销售额，百万美元 |
| --- | --- | --- | ---: |
| FY2024 Q2，当时尚无本期公告 | 2024-05-01 | 2023-12-31 至 2024-03-30 | 在本组来源中没有匹配证据 |
| FY2024 Q2 | 2024-05-02 | 2023-12-31 至 2024-03-30 | 90,753 |
| FY2024 上半年 | 2024-05-02 | 2023-10-01 至 2024-03-30 | 210,328 |
| FY2024 Q1，独立公告 | 2024-02-01 | 2023-10-01 至 2023-12-30 | 119,575 |

用第一季度公告单独验算，119,575 加 90,753 恰好等于 210,328。第一季、第二季的起点分别取上一财年期末、第一季期末的下一天。苹果采用按周划分的财季，直接从期末倒推三个月可能落在错误的日期。[FY2023 期末](https://www.apple.com/newsroom/2023/11/apple-reports-fourth-quarter-results/) · [FY2024 Q1 公告及期末](https://www.apple.com/newsroom/2024/02/apple-reports-first-quarter-results/) · [Q1 收入行](https://www.apple.com/newsroom/pdfs/fy2024-q1/FY24_Q1_Consolidated_Financial_Statements.pdf#page=1)

本组数据使用发行人公告。统一字段 `filed` 存放该公告的公开日期，`accession` 存放本数据集的发行人公告标识。两者都没有借用随后提交给 SEC 的 10-Q 元数据。日期精度为天，无法用于区分报告发布当天的盘中与盘后。截止日前的空值只说明本组证据没有适用公告。[逐格记录](records.json) · [独立预期](labels.json)

## 复跑

运行环境为 Python 3.13。安装依赖后，在本目录运行以下命令。第一次从苹果下载三个公告网页和两个附件，第二次用同一份缓存离线复核。可将 `../apple-input-cache` 换成仓库以外的目录。

```shell
python -m pip install -r requirements.txt
python build.py --cache ../apple-input-cache
python build.py --cache ../apple-input-cache --offline
```

脚本核对公告日期、期末、期间表头、年份列和单位；重建三个取值，并验证第一季加第二季等于上半年。每份记录包含附件 SHA-256、页码和列位置。样例专用于这两份利润表。[构建脚本](build.py)
