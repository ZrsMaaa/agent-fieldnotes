# IBM · 同一财年在两份申报中的收入

两份 IBM 年报都刊有一张 *Consolidated Income Statement*，行名均为 *Total revenue*，单位为百万美元。期间、币种和指标名称都相同，但比较列的财务口径发生了变化。

| 财年 | 截至日 | 2020 年报所列 | 2021 年报所列 |
| --- | --- | ---: | ---: |
| FY2020 | 2020-12-31 | 73,620 | 55,179 |
| FY2019 | 2019-12-31 | 77,147 | 57,714 |

第一份 PDF 的第 69 页（印刷页 68）可看到原先的比较口径。第二份 PDF 的第 64 页（印刷页 62）给前期列加了星号，页脚写明 “Reclassified to reflect discontinued operations presentation.” 第二份报告第 70 页（印刷页 68）进一步说明，在 Kyndryl 分拆完成后，其历史业绩转入终止经营，并从持续经营业务中移除。这解释了为什么一条用错版本的引用能指向真实的公司、指标、期间和金额，仍然答错用户的时间条件。FY2019 与 FY2020 是同一笔分拆的两行观测。[2020 年报原表](https://www.ibm.com/investor/att/pdf/IBM_Annual_Report_2020.pdf#page=69) · [2021 年报原表](https://www.ibm.com/investor/att/pdf/IBM_Annual_Report_2021.pdf#page=64) · [Kyndryl 会计列报说明](https://www.ibm.com/investor/att/pdf/IBM_Annual_Report_2021.pdf#page=70)

## 可用日期

实验的检索范围是这两份 10-K，每份以申报日期为可用日，查询日按整个自然日计入。FY2020 的两格分别来自 2021-02-23 提交的 `0001558370-21-001489` 和 2022-02-22 提交的 `0001558370-22-001584`。这两个日期不代表其他 8-K、业绩公告或投资者材料首次公布该数据的时刻。需要回答“当时公众已经知道什么”时，还必须纳入那些材料；盘中回测还需要具体披露时间。[2020 年度申报索引](https://www.sec.gov/Archives/edgar/data/51143/000155837021001489/0001558370-21-001489-index.htm) · [2021 年度申报索引](https://www.sec.gov/Archives/edgar/data/51143/000155837022001584/0001558370-22-001584-index.htm)

金额和表头直接取自 IBM 发行人网站的 PDF。本次环境请求 SEC 数据接口得到 403，申报日和编号另用展示对应 SEC 原件链接的 Last10K 索引核对。快照把原件页、SEC 索引、实际核验元数据的镜像和原件 SHA-256 分成单独字段。PDF 以百万美元展示；快照转为整美元字符串，计算精度仍以原表披露的百万美元为限。`total_revenue` 是本实验的标准化行名。[申报日镜像 · 2020](https://last10k.com/sec-filings/ibm/0001558370-21-001489.htm) · [申报日镜像 · 2021](https://last10k.com/sec-filings/ibm/0001558370-22-001584.htm) · [六个证据单元格](facts.json)

## 复跑

日常实验可直接读取随附的 `facts.json`。若要从发行人原件重建，进入本目录运行：

```shell
python -m pip install -r requirements.txt
python rebuild.py
```

加上 `--cache-dir PATH` 可在指定目录保留这两份 PDF。缓存齐全后重复运行同一命令即可离线重建。脚本检查原始文件摘要、表名、单位、年份列、总收入行和 2021 报表的重列脚注。构建者预先核对并固定申报元数据；脚本仅自动提取和换算表格数值。上游替换原件时会先报摘要不符。[重建代码](rebuild.py)
