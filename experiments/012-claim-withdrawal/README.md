# 工作流已取消，55 元报销单还会入账吗？

会。在 `cancel_only` 这组实验里，调用方看到工作流已经取消，去查账时单据还在等待处理。稍后再查，同一笔 55 元已经入账。

这个实验延续[上一次的费用复核](../011-a2a-streamed-reports/)。假设复核员已核对车票 10 元、两张各 20 元的餐票和停车票 5 元。提交方把记账工作交给一个同步函数，随后决定撤回。我们分开记录工作流的返回值、撤回请求的答复和独立连接实际读到的凭证。

## 在本机复跑

使用 Python 3.12，已验证 Windows x64 和 Ubuntu 24.04 x86-64。在本目录打开终端，以普通用户运行。实验通过 [pgserver](https://pypi.org/project/pgserver/0.1.4/) 自带的程序启动一个只监听本机的临时 PostgreSQL，DBOS 用单独的 SQLite 文件保存运行状态。无需 Docker、模型服务或现有数据库。请使用没有 `PG*` 连接设置、未启用 DBOS Cloud 的终端。主要版本为 Workflows 2.26.1、llama-agents-dbos 0.7.0、DBOS 2.31.1，全部直接依赖见[版本清单](requirements.txt)。

```sh
python -m venv .venv
# 只运行自己系统对应的激活命令。Linux 使用下面这行
source .venv/bin/activate
# Windows PowerShell 使用 .\.venv\Scripts\Activate.ps1
python -m pip install --only-binary=:all: -r requirements.txt
python -m pip check
python replay.py
python -m unittest discover -v
```

默认每种情形运行一笔，票号彼此独立。下表的 `at_return` 是读取工作流结果时的账本状态。在五组取消实验里，业务线程此时仍暂停。`decision` 是操作结束后重新查到的决定。金额单位为分。

| 场景 | workflow | at_return | decision | cents |
| --- | --- | --- | --- | ---: |
| 正常提交 `ordinary` | posted | posted | posted | 5500 |
| 只取消工作流 `cancel_only` | cancelled | pending | posted | 5500 |
| 业务先撤回 `withdraw_first` | cancelled | pending | withdrawn | 0 |
| 入账先持锁并提交 `posting_commits` | cancelled | pending | posted | 5500 |
| 入账先持锁但回滚 `posting_rolls_back` | cancelled | pending | withdrawn | 0 |
| 已入账，回执还没送达 `already_posted` | cancelled | posted | posted | 5500 |

最值得对比的是中间两组持锁实验。撤回方都已经发出请求，并且都在等待入账方释放行锁。入账方一旦提交，撤回请求读到的就是 `posted`。如果入账方回滚，撤回才能把单据改为 `withdrawn`。调用方需要凭单号查询决定，看到 `pending` 时仍应保留未决状态。

## 如何核对结果

```sh
python replay.py --repeat 3 --json
```

每行对应一张报销单。加 `--verbose` 可以查看 DBOS 记录的预期取消异常。这里的 18 笔是人为安排的六种顺序各三次，不能用来估算线上故障率。

- `workflow` 来自原句柄，`stored` 从 DBOS 适配器重新读取。15 笔都报告取消。其中 3 笔当时已入账，6 笔随后入账，6 笔成功撤回。另有 3 笔正常对照。最终 12 笔共 660 元。
- `worker` 是同步调用结束时的结果。`withdrawal` 是业务撤回请求收到的答复，没有发出请求时为 `null`。工作流取消不负责终止已经开始的[线程池调用](https://docs.python.org/3.12/library/concurrent.futures.html#concurrent.futures.Future.cancel)。
- 每笔再使用两个新的工作流 ID 重试。先交换车票和停车票的金额，合计不变，`changed` 仍须为 `conflict`。再把原清单倒序发送，`retry` 应返回同一决定。脚本从新连接逐张核对凭证，并确认原工作流结果没有被改写。

## 为什么分两张表检查还会出错

[反例](test_ledger.py)让入账和撤回各自检查另一张表，查不到对方的记录才允许插入。串行时先提交的一方胜出。两边事务重叠时，各自都看不到对方未提交的记录，于是同一单号能同时出现在两张表中。

[实验账本](ledger.py)先保存报销单号和原始凭证清单。两方只能更新同一行同时匹配单号、清单和 `pending` 状态的记录。等待行锁后，PostgreSQL 在 [Read Committed](https://www.postgresql.org/docs/16/transaction-iso.html#XACT-READ-COMMITTED) 下会重新检查更新条件。没有改到行的一方使用新语句查询胜出的决定。入账决定与逐张凭证共用事务，其他报销单用过的票号会使整次写入回滚。

[工作流回放](replay.py)在提交前、持锁时、提交后分别暂停记账线程。竞争用例等到 [pg_blocking_pids](https://www.postgresql.org/docs/16/functions-info.html) 确认真实等待后才放行。[账本测试](test_ledger.py)还覆盖两方选择相同操作、先写方回滚及提交前关闭连接。[工作流测试](test_replay.py)核对每种情形的返回值与最终明细。

### 测试能发现什么

我们在三个临时副本里各去掉一处保护，分别运行对应的账本测试。正常版本保留全部保护。

| 去掉的保护 | 实际观察 |
| --- | --- |
| 更新时要求 `state='pending'` | 后写方在两种相反顺序下都能改写已提交的决定。两方都要入账时还会尝试重复插票。 |
| 更新时要求明细与登记清单相等 | 将车票和餐票的金额互换后仍能入账，测试期望 `conflict`。 |
| 决定与插票共用事务 | 自动提交连接上，另一张报销单已用过其中一张票，插入整批明细失败，单据却保留了 `posted` 状态。 |

结论适用于所有业务写入都经过这一个 PostgreSQL 账本的场景。本例没有调用支付机构，没有模拟主机宕机、跨库原子提交或已入账后的退款。工作流和业务账本独立提交，观察到不同状态本身不足以说明框架存在缺陷。
