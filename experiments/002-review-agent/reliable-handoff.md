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
    task, version = draft["task_id"], draft["revision"]
    claim = store.claim_revision(task, version, ttl_seconds=120)
    if claim is None:
        continue
    draft = claim["ticket"]
    candidate = revise(draft["target"], draft["candidate"], claim["feedback"])
    store.submit(task, version, candidate, claim_token=claim["token"])
```

新稿提交后，任务从返工队列转入待审队列。意见可以是模型给出的文本，也可以是规则复核员返回的字段列表。两个复核员同时退回同一稿时，首个提交成功的意见会保留，另一份不同意见得到 `conflict`。旧库升级时会保留历史退稿，未记录过的理由返回 `None`。[存储与分页接口](review_store.py)

已知任务号的取数员可以调用 `revision_request(task_id)`，直接读取自己的退稿。数据库里同时有其他任务等待返工时，各取数员仍能独立继续工作。

单独运行下面的用例可以验证进程边界。审核进程写完退稿后立即退出，取数进程根据恢复出的输入匹配保存的模型调用。只有目标、原稿、意见和证据表都匹配时，回放才会交出下一版。[原始模型交互](model-handoff.json)

```shell
python -m unittest -v test_review_store.ReviewStoreTests.test_new_researcher_can_resume_after_reviewer_exits
```

### 两个取数员同时接手同一批退稿

在本目录运行 `python worker_recovery.py`。实验创建 12 个合成任务，每个任务有自己的发行人和原表单元格标识。第一个取数进程提交 3 份修订后立即退出。两个新进程只拿到同一个数据库的位置，分别每页读取 2 项。为复现竞争，程序让两者都读完剩下的 9 份退稿，再允许写入。[并发恢复实验](worker_recovery.py)

| 实测项目 | 直接生成后提交 | 领取当前版本后生成 |
| --- | --- | --- |
| 候选生成函数的实际调用次数 | 21 | 12 |
| 两个取数员同时发现的 9 份退稿 | 9 份提交成功，另 9 次提交冲突 | 9 份提交成功，另 9 次在生成前跳过 |
| 24 次批准送达 | 12 次发布，12 次重复回执 | 12 次发布，12 次重复回执 |

两组各自使用新建的数据库，逐项核对最终版本、发行人、期间和出处。领取组把 SQLite 写事务放在模型调用之前，短事务只登记当前版本的令牌和截止时间。持有者在事务外生成候选，提交时再核对令牌。

升级时，旧进程可能仍在运行。数据库会拒绝旧客户端直接向已领取的版本追加新稿。其他尚未领取的任务仍可按原接口提交。

**进程拿了任务就退出怎么办？** 领取默认有效 120 秒。到期后，下一次扫描可以重新领取。旧进程随后送来的新稿会被拒绝。已经成功提交但丢失回执的进程，可以重投相同候选取回原票。过期只影响后续提交，已经发出的模型请求仍可能运行；任务超时重算时仍会产生额外调用。这里的 21 和 12 是指定调度下的本地生成次数，线上费用和延迟需要另行测量。[中断与接手测试](test_revision_claim.py)

我们还用苹果财报退稿做了一次在线抽查。两个取数员通过独立数据库连接尝试修订同一版本，首个取数员收到一次 `gpt-6.1-sol-fast` 回复，另一个在调用前跳过。模型改引全年单元格 `net-sales-3`，ClaimCheck 核对通过，数据库发布第 2 版。离线回归测试会在第一个模型调用尚未返回时启动第二个取数员，可以复验同样的竞争时序。[模型入口测试](test_model_handoff.py)

### 模型回复慢于领取期限

在固定领取期限的版本 `9ab520a` 上，把租约设为 0.25 秒，让录制的模型回复在约 0.35 秒后返回。即使只有一个取数员，提交也会失败，数据库停在第 1 版。若第二个取数员在到期后接手，两者都会生成新稿。[当时的模型入口](https://github.com/ZrsMaaa/agent-fieldnotes/blob/9ab520a9cf6d754ed14a0e84fd11b9d43b4a7ae3/experiments/002-review-agent/model_handoff.py)

现在，模型和 AG2 的返工入口都在等待期间自动续期。每次续期只限原任务、原版本和仍然有效的令牌。默认租约为 120 秒，单次尝试的总时限为 300 秒。两个时长可以独立设置。取数进程退出后，从最后一次成功续期算起，经过一个租约间隔就可接手。模型一直没有返回时，总时限还会截断最后一次续期。已发往服务商的请求可能继续运行，晚到的回复无法发起提交。[返工执行代码](revision_worker.py)

一次在线验证把初始租约设为 1 秒。苹果财报修订请求使用 `gpt-6.1-sol-fast`，等待网关回复用时 5.32 秒。第二个取数员在请求开始 1.3 秒后尝试领取，跳过了模型调用。第一名取数员成功提交，ClaimCheck 核对全年金额 391.035 十亿美元和单元格 `net-sales-3` 后发布第 2 版。耗时记录来自这一次请求。

在本目录运行以下测试。测试让模型请求占用默认线程池的唯一线程，并在初始租约过后启动竞争者。其余用例覆盖进程在续期后直接退出、数据库时钟先达到总时限，以及底层请求仍在运行时由另一取数员交稿。接班者按数据库中的到期时间尝试领取；本地收到超时回执时，两个时钟可能相差一个计时刻度。

```shell
python -m unittest -v test_slow_revision
```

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
