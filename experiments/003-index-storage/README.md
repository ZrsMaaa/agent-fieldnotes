# 索引缩小 35.8% 后，还能找到同一条财报证据吗？

在 Apple 2024 财年第四季度财务报表第一页上，两个索引都找对了 11 道手写问题中的 9 道，逐题排名第一的证据完全相同。我们只评估“找到正确的行”。同一行中包含季度与财年的四列数据，选对列是另一项任务。[逐题结果](results.json) · [Apple 原始 PDF](https://www.apple.com/newsroom/pdfs/fy2024-q4/FY24_Q4_Consolidated_Financial_Statements.pdf)

| 同一份数据 | float32 | uint8 |
| --- | ---: | ---: |
| 非零权重数组 | 1,256 字节 | 314 字节 |
| 权重、列下标、行指针合计 | 2,632 字节 | 1,690 字节 |
| 找对证据行 | 9/11 | 9/11 |

两种索引遇到了相同的困难。“Bottom line after taxes” 想找净利润，却命中了所得税费用。“Top line for the entire company” 想找总营收，两个索引都没有匹配词。这两个失败案例可以用来设计同义词检索的后续实验。

## 方法

脚本从 PDF 提取 29 条不重复的报表行，在这些行上拟合 scikit-learn 的 TF-IDF。11 道问题只在查询时使用。权重原为 0 到 1 的 float32 值，乘以 255 后四舍五入并存为 uint8。评分时还原为 float32，以相同的查询计算内积并比对第一条命中。脚本也会记录两个版本的最大得分差。[实验代码](compare.py) · [TfidfVectorizer 文档](https://scikit-learn.org/stable/modules/generated/sklearn.feature_extraction.text.TfidfVectorizer.html)

35.8% 是稀疏矩阵三个数组的字节降幅。词表、IDF、Python 对象和评分时的浮点数组均未计入。实验没有测量响应时间、峰值内存或大模型权重。单份报表的 11 道诊断题不足以估计其他财报的准确率。

## 复跑

已用 Python 3.13.1 验证。激活 Python 虚拟环境，从本目录执行以下命令。下载脚本从 Apple 获取 PDF，实验会再次核对 SHA-256；本仓库只附结果。

```shell
python -m pip install -r requirements.txt
cd ../001-financial-tables
python fetch.py
cd ../003-index-storage
python compare.py --pdf ../001-financial-tables/statement.pdf --output reproduced.json
```

打开 `reproduced.json`，核对 `csr_arrays_bytes`、`fp32_correct`、`u8_correct` 和 `top1_changes`。移除 `--output reproduced.json` 可直接在终端查看。
