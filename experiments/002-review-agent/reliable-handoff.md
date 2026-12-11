# 多 Agent 协同：旧稿的批准能发布新稿吗？

取数员先交了一份正确的苹果全年营收，随后交了一份有真实出处的第四季度营收。用户问的是全年。复核员批准了第一稿，但回执在第二稿提交后才送到。如果协调器只记“这个任务通过了”，数据库里就会出现一个复核员从未批准过的季度答案。[苹果原表](https://www.apple.com/newsroom/pdfs/fy2024-q4/FY24_Q4_Consolidated_Financial_Statements.pdf#page=1)

## 一分钟复跑

在本目录执行以下命令。Python 3.11 或以上即可。第一条枚举送达顺序，第二条逐项重放保存的真实模型输入和答复，第三条启动独立进程验证并发与恢复。三者均可离线运行。

```shell
python schedule_replay.py
python model_handoff.py
python -m unittest discover -v
```

第一条输出 24 个情形。只按任务接收首条审核回执的对照策略在 6 个情形中错发，在另 6 个情形中漏发；新实现 24 个情形都留下了预期的答案。加 `--json` 可以查看每一步的送达顺序、采用的回执和被发布的原表单元格。[调度回放](schedule_replay.py)

## 版本归谁管

协调器保存调用方的原始目标。取数员提交候选时指定自己基于哪一版，SQLite 将新版本及候选一起提交。复核请求带有任务号、版本、目标、候选和内容摘要。回执到来时，协调器在同一事务里核对内容、检查是否仍为最新版、记录决定。只有当前待审版本可以转为已发布。重复批准同一版会得到 `duplicate`；对已被替换的未决版本作出决定会得到 `stale`。[持久化实现](review_store.py)

| 会发生什么 | 如何检验 |
| --- | --- |
| 两位取数员基于同一版提交不同候选 | 只有先提交的候选能取得这个版本。相同提交重试可取回原票。 |
| 两个进程同时送达同一批准 | 两个进程共享同一文件，分别得到 `published` 和 `duplicate`。 |
| 对旧稿的批准与新稿提交同时发生 | 旧稿先发布则新提交被拒；新稿先提交则旧批准过期。两种顺序及进程竞争均有测试。 |
| 草稿已经写入，发送复核前进程退出 | 子进程直接退出，新进程打开同一个数据库，调用 `pending_page()` 发现并重投待审票。 |
| 复核员已经退稿，通知取数员前进程退出 | 新的取数进程只收到数据库路径，找回原目标、季度稿和退回理由，用保存的模型记录重放修订并提交全年稿。 |

这里的“发布”是把审定稿写入同一个本地 SQLite 数据库。交接双方是受信任的应用组件，使用摘要核对任务与内容。电子邮件、交易、远程消息等外部副作用有各自的交付语义。[黑盒测试](test_review_store.py)

### 重启后发现待审草稿

知道某个任务号时，用 `pending(task_id)` 取它的最新待审票。只剩下数据库文件时，调用 `pending_page()` 按任务号读取一批，每页默认最多 100 张。每项任务只会返回当前未决定的最新版本，历史稿即使没有回执也会被跳过。

```python
def recover(store, send_for_review):
    cursor = None
    while page := store.pending_page(after=cursor, limit=100):
        for ticket in page:
            send_for_review(ticket)
        cursor = page[-1]["task_id"]
```

每页反映读取当时的已提交数据。扫描期间，若某个已越过的任务产生新版本，下轮从头扫描就能发现它。重启时同样从头开始。读取并不占用任务，两个派发进程可以拿到同一张票；重复投递的成本由调用方承担，`decide()` 会在事务中复核版本，同一批准只发布一次。

### 审核员退出后接手返工

过去，退稿决定写进了数据库，退回理由却只在审核员进程的内存里。审核员写完决定就退出时，接手的人只能看到 `revise`。现在审核员在同一事务里提交决定和意见。取数员重启后可以这样找回上一版并交新稿。

```python
# 审核员
store.decide(ticket, "revise", feedback="引用的是第四季度，请改用全年列")

# 取数员可以在另一个进程运行，revise 是应用自己的修订函数。
for job in store.revision_page(limit=100):
    draft = job["ticket"]
    candidate = revise(draft["target"], draft["candidate"], job["feedback"])
    store.submit(draft["task_id"], draft["revision"], candidate)
```

新稿提交后，任务从返工队列转入待审队列。意见可以是模型给出的文本，也可以是规则复核员返回的字段列表。两个复核员同时退回同一稿时，首个提交成功的意见会保留，另一份不同意见得到 `conflict`。旧库升级时会保留历史退稿，未记录过的理由返回 `None`。[存储与分页接口](review_store.py)

已知任务号的取数员可以调用 `revision_request(task_id)`，直接读取自己的退稿。数据库里同时有其他任务等待返工时，各取数员仍能独立继续工作。

单独运行下面的用例可以验证进程边界。审核进程写完退稿后立即退出，取数进程根据恢复出的输入匹配保存的模型调用。只有目标、原稿、意见和证据表都匹配时，回放才会交出下一版。[原始模型交互](model-handoff.json)

```shell
python -m unittest -v test_review_store.ReviewStoreTests.test_new_researcher_can_resume_after_reviewer_exits
```

### 两个取数员同时接手同一批退稿

在本目录运行 `python worker_recovery.py`。实验创建 12 个合成任务，每个任务有自己的发行人和原表单元格标识。第一个取数进程提交 3 份修订后立即退出。两个新进程只拿到同一个数据库的位置，分别每页读取 2 项。为复现竞争，程序让两者都读完剩下的 9 份退稿，再允许写入。[并发恢复实验](worker_recovery.py)

| 在这个调度中观察什么 | 应当看到什么 |
| --- | --- |
| 两个取数员为同一任务交不同候选 | 对 9 个任务，各有一个提交成功，另一个收到冲突。成功方重投同一候选时取得原票。 |
| 两个复核员各自批准全部 12 份新稿 | 24 次送达得到 12 次发布和 12 次重复回执。逐项检查最终答案都属于自己的任务，且版本号都是 2。 |
| 生成候选的工作量 | 12 个任务实际生成了 21 份候选。数据库保护了最终稿，但同时领取任务的两个取数员仍会各做一遍返工。 |

这项实验只运行本地函数。重复生成在这里可以计数，线上模型费用和延迟需要单独测量。

## 24 个情形的分母

A 问苹果全年，B 问第四季度。A 先后提交两稿，B 提交一稿。每条审核意见都由 ClaimCheck 对它实际审阅的草稿和原目标计算。三稿提交后送达四条回执：A 第一版、A 第二版及 B 第一版的两次相同回执。共有 12 个可区分的排列；交换 A 的两版哪份正确，得到 24 个情形。每个情形既核对最终原表单元格，也核对发布成功的次数。[原始目标与数据](../006-claim-check/) · [枚举代码](schedule_replay.py)

对照策略保留任务号，但由最先抵达的回执决定当前稿件的命运。这是我们构造的异步基线。早期 AG2 示例逐次等待复核，那里能够直接复现的问题是对单位换算的误拒。上述数量只描述这个有限调度集合，不能用来估算线上发生率。

## 真实的复核与修订

我们用同一个 `gpt-6.1-sol-fast` 分别承担复核员与取数员，两者使用独立请求和角色提示。四次在线调用使用了公开的苹果表格。第一稿为正确的全年数，第二稿是主动注入的季度稿；实验刻意等到第二稿入库后才处理第一稿的审核意见。每次模型判断都另外经过独立的 ClaimCheck 核对。

| 次序 | 角色 | 实际发生的事 |
| --- | --- | --- |
| 1 | 复核员 | 对第一稿给出通过。回执抵达时已过期，数据库没有发布答案。 |
| 2 | 复核员 | 退回第二稿，指出 `net-sales-1` 是季度数，并在反馈中给出全年单元格和金额。 |
| 3 | 取数员 | 根据这条反馈改引 `net-sales-3`，提交 FY2024 全年 391.035 十亿美元。 |
| 4 | 复核员 | 批准第三稿。独立核验通过，协调器发布该版本。 |

一条轨迹可以让读者核对各角色实际见到的证据、给出的意见和状态变化。它没有测量不同模型的优劣、自然错答的频率或网络延迟。保存的记录可以逐条离线核对。已有指定网关授权与环境变量的使用者，可以用 `python model_handoff.py --live --record fresh-run.json` 单独采样一次。[原始角色输入与输出](model-handoff.json) · [在线调用及离线重放](model_handoff.py)

## AG2 原有入口与对照

另一个入口使用 AG2 1.4.1 的两个具名 Agent 和本地规则。运行以下两行可看到旧版实际复核员因单位不同而拒绝等值金额；新复核员同时核对原始问题、金额和出处，接受等价换算，并能退回“用季度答全年”。拿掉反馈中的 `target.period`，取数员仍会选季度；恢复该字段，才会改选全年。亚马逊的两个重叠审核案例分别覆盖新版正确和新版错误。[双 Agent 交接](reliable_handoff.py) · [早期串行实验](README.md)

```shell
python -m pip install -r requirements.txt
python reliable_handoff.py
```

## 上游实测

| 协作环节 | 在公开版本上复现了什么 | 复现与修复分支 |
| --- | --- | --- |
| 发现可委派的 Agent | AG2 1.4.1 的父 Agent 能调用后台研究员，但客户端查询能力清单时看不到研究员。把同一研究员注册成前台工具后会出现在清单里。 | [AG2 #3819](https://github.com/ag2ai/ag2/issues/3819) · [修复分支提交](https://github.com/ZrsMaaa/ag2/commit/ae418890e56feb34f50605d78657ab1e4a7cab8f) |
| 汇合并行结果 | Pydantic Graph 2.80.0 的嵌套 map 多次初始化一个共享 join。让初始化工厂依次返回 100、101 等种子，同一张图的两次运行得到 103、103；修复后是 103、101。 | [Pydantic AI #17214](https://github.com/pydantic/pydantic-ai/issues/17214) · [修复分支](https://github.com/ZrsMaaa/pydantic-ai/tree/fix/initialize-shared-downstream-join-once) |
| 从首轮路由到后续交接 | LangGraph Swarm 0.1.0 用 Pydantic 模型作父状态时，默认 Agent 还没收到首条消息就出现字段缺失。修复分支同时覆盖 Alice 转交 Bob 后，同一检查点的下一轮仍交给 Bob。 | [LangGraph Swarm #135](https://github.com/langchain-ai/langgraph-swarm-py/issues/135) · [修复分支提交](https://github.com/ZrsMaaa/langgraph-swarm-py/commit/e5ce612c7ec469d17486b346d313f571c3b2687e) |

Pydantic 项目的机器人独立复现了共享 join 的问题，并针对报告提交了补丁。我们用 issue 里的同一段程序复测了三个版本。发布版 2.80.0 和 PR 的父提交 `190c03e` 都输出 `103, 103`，机器人提交 `73770cc` 输出 `103, 101`。补丁新增的嵌套 map、全空 map 两项用例在 asyncio 和 Trio 下均能区分这两个提交。报告和独立修复分支来自 ZrsMaaa，上游 PR 的提交作者为 pydanty。[原始报告与复现](https://github.com/pydantic/pydantic-ai/issues/17214) · [项目回复](https://github.com/pydantic/pydantic-ai/issues/17214#issuecomment-7608457512) · [上游补丁与测试](https://github.com/pydantic/pydantic-ai/pull/17216/commits/73770ccafff1e461e674db423929a965c3e89dbc)
