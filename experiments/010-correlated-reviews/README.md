# 两位复核员都给了通过，为什么还是批错了稿？

苹果 FY2024 全年净销售额为 391,035 百万美元，第四季度为 94,930 百万美元。两者出自财报同一行。第一版草稿把季度金额写成了全年，第二版改用了全年金额。两份草稿的金额都与各自引用的单元格一致，只有第二版引用的期间能回答原问题。[苹果财报第 1 页](https://www.apple.com/newsroom/pdfs/fy2024-q4/FY24_Q4_Consolidated_Financial_Statements.pdf#page=1) · [原表单元格](../006-claim-check/apple.json) · [全年问题](../006-claim-check/annual-question.json)

实验用两类规则复核模拟两位复核员。金额复核检查单位换算后的数字和出处。期间复核检查引用单元格的期间、财年、发行人和指标。每条回复都携带原任务 ID 和草稿版本。下面的交付顺序只改变回复到达的先后。

| 到达顺序 | 回复 |
| --- | --- |
| 1 | 第一版金额通过 |
| 2 | 第二版期间通过 |
| 3 | 第二版金额通过 |
| 4 | 第一版期间退回 |

在同一缓冲区调用 `ctx.collect_events(ev, [AmountReview, PeriodReview])`，第一、二条就能凑成一次批准。如果把结果记到金额回复对应的草稿，第一版会获准发布，第二版反而被退回。将 `(task_id, revision)` 编码为 `buffer_id` 后，只有同一草稿的两条复核都已到达才会产生决定。输出保留每条决定所用的两份回复的任务 ID 和版本，方便逐条核对。[工作流与复跑入口](review_join.py)

## 四条回复的全部顺序

在公开发布的 `llama-index-workflows==2.26.1` 上运行。每行各枚举 24 种顺序。恢复组在第二条处理后将 `Context` 写成 JSON，取消原运行，创建新的工作流并投递剩余两条。

| 分组 | 恢复点 | 两版决定均正确 | 少一份决定 | 两份齐全但混用了版本 |
| --- | --- | ---: | ---: | ---: |
| 共享缓冲区 | 连续运行 | 8 | 8 | 8 |
| 共享缓冲区 | 第二条后恢复 | 8 | 8 | 8 |
| 每个任务与版本独立 | 连续运行 | 24 | 0 | 0 |
| 每个任务与版本独立 | 第二条后恢复 | 24 | 0 | 0 |

少一份的顺序暴露了 2.26.1 对同类多余事件的处理。再用上游 PR 的提交 `efa251d` 运行同一矩阵，共享缓冲区在连续和恢复两组中都收齐了 24 次，每组仍有 12 次混用版本。按任务和版本分组，两组各 24 次都配对正确。每次实验使用一个收集工作线程，每个角色对每版各回复一次。[上游丢事件修复](https://github.com/run-llama/llama-agents/pull/961) · [对照所用提交](https://github.com/run-llama/llama-agents/commit/efa251d0ed602e58e22a3332bf718c8cd004fd50)

## 同一条回复送了两遍

对引用季度金额的第一版，金额复核通过，期间复核退回。把这两条回复原样再发一次，原工作流可以对同一稿退回两次。如果重送的期间回复改为通过，同一稿甚至能同时出现在“退回”和“发布”两条决定里。

给工作流传入 `receipt_db` 后，收集步骤将每种不同的 `(task_id, revision, role, passed)` 写入 SQLite。如果另一个进程占用写锁，SQLite 最多等待 30 秒获取锁，超时会向提交方报告数据库被锁定。每次查询返回库中每份草稿的当前状态。

| 已收到的意见 | 草稿状态 |
| --- | --- |
| 同一角色既通过又退回，另一角色可以尚未回复 | `conflict` |
| 只有一个角色回复，且意见一致 | `pending` |
| 两位都通过 | `publish` |
| 两位都已回复、各自意见一致，至少一位退回 | `revise` |

相同回复重送会命中已有记录。两种相反意见都会保留，无论哪条先到。如果两位原先都通过，查询可以先返回 `publish`，随后因新到的矛盾意见变为 `conflict`。此处的 `publish` 只表示当时的复核状态。实验没有向外部系统发布财报。

以下对照使用 `llama-index-workflows==2.26.1`，两组都按任务与版本归组。四次投递包含两条相同的金额回复，以及两条相同或相反的期间回复。每种不同顺序分别连续运行一次，再在第 0、1、2、3、4 条回复后各恢复一次。[矩阵脚本](receipt_trials.py)

| 期间回复 | 顺序 × 运行方式 | 原工作流作出两次决定 | 原工作流曾给出“发布” | SQLite 中的最终状态 |
| --- | ---: | ---: | ---: | --- |
| 两次都退回 | 6 × 6 | 24/36 | 0/36 | 36/36 为 `revise` |
| 一次退回，一次通过 | 12 × 6 | 48/72 | 60/72 | 72/72 为 `conflict` |

在上游提交 `efa251d` 上复跑，原工作流在矛盾组的 72 种组合中每次都给出了“退回”和“发布”两条决定。保存回执后，两组最终状态与表中相同。[上游对照提交](https://github.com/run-llama/llama-agents/commit/efa251d0ed602e58e22a3332bf718c8cd004fd50)

另一个用例让子进程先写工作流快照，再提交金额回复，确认写入后立即退出。新进程从旧快照恢复，只补发期间回复，仍能读到完整的退回决定。并发用例让两个进程共用同一数据库，同时核对冲突草稿、另一版通过的草稿，以及还缺一条回复的独立任务。[进程恢复与并发测试](test_receipt_recovery.py)

## 离线复跑

使用 Python 3.13，在本目录执行。首次安装需要网络。财报样例随仓库提供，复跑无需 API 密钥。

```shell
python -m pip install -r requirements.txt
python review_join.py
python review_join.py --matrix
python receipt_trials.py
python -m unittest discover -v
```

第一条回放打印两版草稿的具体审批记录。`--matrix` 给出四组配对计数。`receipt_trials.py` 会核对每种重投顺序下的回执与最终状态，遇到偏差时报出顺序和恢复点。[配对测试](test_review_join.py)

要在独立进程中查看一次迟到的改票，请在本目录选一个新的数据库文件名，依次运行以下命令。前四次提交依次返回 `pending`、`revise`、`revise` 和 `conflict`。最后一条命令重新打开数据库，期间复核一栏保留 `[false, true]`。[命令行入口](receipt_cli.py)

```shell
python receipt_cli.py submit reviews.sqlite apple-annual-sales 1 amount pass
python receipt_cli.py submit reviews.sqlite apple-annual-sales 1 period fail
python receipt_cli.py submit reviews.sqlite apple-annual-sales 1 period fail
python receipt_cli.py submit reviews.sqlite apple-annual-sales 1 period pass
python receipt_cli.py status reviews.sqlite
```
