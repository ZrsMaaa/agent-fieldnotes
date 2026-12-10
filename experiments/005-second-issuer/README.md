# 第 005 次实测：同一条收入提取规则换家公司还能用吗？

从微软 2024 年年报网页版找到 *Income Statements* 节后，用每列的年度表头匹配 *Total revenue*。三个数值列依次对应 2024、2023、2022 财年，年度均截至 6 月 30 日。结果分别是 **245,122、211,915、198,270 百万美元**。[微软原表](https://www.microsoft.com/investor/reports/ar24/index.html#income-statements)

苹果第四季度附件同一行的头两列是季度，后两列是全年。为测试这个位置规则，脚本在微软的数值列上实际执行 `values[2:4]`。它只返回 `[198270]`，取到 2022 年，漏掉问题中的 2024 年和 2023 年。微软这行有六个 HTML 单元格，其中一个行名、两个空白排版单元格、三个数值。核验时先对齐表头和数据格，再按期间取数。[苹果实验](../004-source-check/README.md) · [微软实验输出](result.json)

## 复跑

在本目录使用 Python 3.10 或更高版本运行。默认从微软在线下载 HTML，原件不写入仓库。已有该页面的原始 HTML 时，可用 `python check.py --html path/to/microsoft-ar24.html` 离线运行。

```shell
python -m pip install -r requirements.txt
python check.py
```

这项对照验证了两个发行人的两张具体报表。脚本固定了微软年报、利润表、总收入行和单位，尚未覆盖任意公司、币种、重述或其他指标。
