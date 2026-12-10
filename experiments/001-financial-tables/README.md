# 苹果 2024 财年的营收，为什么会读成 949.30 亿美元？

打开苹果 2024 财年第四季度财务报表第一页，找到 `Total net sales (1)`。左边第一个数是 94,930。单位是百万美元，行名和单位都读对了，但拿它回答全年营收，会少算将近四分之三。[苹果报表，第 1 页](https://www.apple.com/newsroom/pdfs/fy2024-q4/FY24_Q4_Consolidated_Financial_Statements.pdf#page=1)

| | 截至 2024-09-28 的三个月 | 截至 2023-09-30 的三个月 | 截至 2024-09-28 的十二个月 | 截至 2023-09-30 的十二个月 |
| --- | ---: | ---: | ---: | ---: |
| 总净销售额，百万美元 | 94,930 | 89,498 | **391,035** | **383,285** |

我们用 PyMuPDF 按阅读顺序抽取文字，用 pdfplumber 的默认设置抽取同一页。两个工具都保留了这四个数以及上面的期间和日期。作为对照，程序先取这一行的第一个数字，得到季度值；再把两层表头和年份一起读入，得到全年值。这个错误来自取列规则。本实验没有让语言模型回答问题。[脚本](compare.py) · [每个解析器的原始行和读数](results.json)

两种抽取结果还有一个细微差别。第一处 Services 行的全年数，PyMuPDF 输出 `96,169`，pdfplumber 输出 `96 ,169`。在这页上直接按空格切列，会多出一个字段。这个例子值得在导入金额时做回归检查，结论范围限于这份文件与记录的版本。[PyMuPDF](https://github.com/pymupdf/PyMuPDF) · [pdfplumber](https://github.com/jsvine/pdfplumber)

## 复跑

在本目录的 Python 3.13 虚拟环境中执行。首次运行从苹果下载原文并校验 SHA-256，已有相同文件时可离线重跑。

```shell
python -m pip install -r requirements.txt
python fetch.py
python compare.py
```

脚本会写入 `results.json`。用其他文档或版本时要重新核对表头。这是针对一份财报的可复现实验。[下载与校验](fetch.py)
