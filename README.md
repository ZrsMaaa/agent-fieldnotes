# Agent 实测手记

我们用公开数据跑开源软件，记录 Agent 在哪一步答对、哪一步答错，以及改动之后还能不能复现。关注金融、信息搜寻、文档解析、多 Agent 协作和模型优化。这个仓库也是账号的文章索引。

## 先跑一个项目 · ClaimCheck 财报引用复核器

**数字和出处都对，答案仍可能答非所问。** ClaimCheck 把用户问的期间、Agent 声称的期间和被引用单元格的列标题一起核对。苹果的例子里，程序能指出“第四季度金额回答了全年问题”，并返回原表的列标题。安装、集成和后续更新请看独立项目。这里保留最初的实现与数据，以便复跑已发布的结果。[ClaimCheck 独立仓库](https://github.com/ZrsMaaa/claimcheck) · [设计取舍与三家公司的实验](experiments/006-claim-check/)

在仓库根目录，用 Python 3.11+ 即可离线复跑三个发行人的案例。

```shell
python experiments/006-claim-check/replay.py
```

## 第三期 · 按当年能看到的财报回答，为什么还会错？

微软 2017 年报为同一财年披露了两个收入数。89,950 百万美元在利润表，96,571 百万美元在新收入准则的附注里，后者到下一年才进入主表的比较列。我们用 IBM、苹果、微软的原件分别检验资料截止日、完整期间和单元格出处，还在 edgartools 6.6.0 上复现了同一期末两条记录换序会怎样影响答案。两组实验都能离线逐题查看证据。[研究、原件与复跑入口](experiments/007-asof-financial-facts/)

## 第一期 · 找对了财报，怎么还会报错营收？

苹果 2024 财年的总净销售额是多少？同一页、同一行上有两个很像答案的数：94,930 和 391,035，单位都是百万美元。前者是第四季度，后者才是全年。把季度数当年度数的程序，仍然可以给出一个看起来完全正确的 PDF 链接。[苹果原表，第 1 页](https://www.apple.com/newsroom/pdfs/fy2024-q4/FY24_Q4_Consolidated_Financial_Statements.pdf#page=1)

| 实测 | 跑出了什么 |
| --- | --- |
| [01 · 两个 PDF 解析器读同一行](experiments/001-financial-tables/) | PyMuPDF 和 pdfplumber 都读到了四个数字。取第一个数字会报成季度值，结合期间与年份才能选对列。 |
| [02 · 取数员和复核员如何交接](experiments/002-review-agent/) | 用 AG2 运行两个具名 Agent。注入错年答案后，复核员退回，取数员修正，四条消息结束。另有八个用例检查只比数字的评分器会漏掉什么。 |
| [03 · 压小检索索引，哪些问题还会错](experiments/003-index-storage/) | 将 TF-IDF 稀疏索引的权重从 float32 存成 uint8，三个数组合计从 2,632 降到 1,690 字节。两种表示各命中 9/11 道手写题，都把“bottom line after taxes”匹配到了所得税费用。 |
| [04 · 跨三份公告核对来源](experiments/004-source-check/) | 从苹果三个已知公告页找到附件，用相邻年度的比较列核对两个财年。FY2024 净销售额为 391,035 百万美元，较上一年增长 2.02%。 |
| [05 · 换成微软年报再跑一次](experiments/005-second-issuer/) | 微软这张表连续三列都是财年。按苹果的列位置找 FY2024，会把微软 FY2022 的收入取出来。 |

这批实验用的是公开报表和本地软件。AG2 交接使用可复现的规则，未调用付费模型。索引实验只测稀疏矩阵的存储和首条检索结果。每篇都提供依赖版本、运行命令和输出，原始报告由脚本从发行人获取。

第二期在这些实验上实现了 ClaimCheck，并引入亚马逊公告作独立对照。金融问答和数值推理已有 FinQA 等公开基准；这个项目关注一个更窄的接口，即一个具体单元格能否支持答案，以及答案是否响应了原问题。[亚马逊原表与快照](experiments/006-claim-check/new-issuer/) · [FinQA](https://github.com/czyssrs/FinQA)

## 开发工具 · 对照 README 和实际发布包

体验 KB Arena 时，按源码文档运行命令，才发现 PyPI 0.11.0 还没有对应模块。我们用这个案例和 PyPA build 的正常案例验证了一个小工具：输入 Markdown 和 wheel，它能指出命令的行号，以及发布包里对应的入口文件。项目中保留了两个固定版本的下载地址和文件摘要。[readme-wheel-check 独立仓库](https://github.com/ZrsMaaa/readme-wheel-check) · [原始文档修正 PR](https://github.com/xmpuspus/kb-arena/pull/98)
