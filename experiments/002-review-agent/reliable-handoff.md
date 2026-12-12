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

### 框架检查点重放与外部副作用

复核员批准苹果 FY2024 全年营收 391.035 十亿美元后，还要把已审报告写入独立的归档库。实验为 LangGraph 检查点、审核状态和归档各用一个 SQLite 文件。我们分别在审核事务提交后、归档事务提交后让工作进程立即退出，此时当前节点都还未向图返回结果。新进程打开同一检查点，用相同的 `thread_id` 和 `invoke(None, config, durability="sync")` 继续。

| 进程退出的位置 | 只在首次批准时追加归档 | 重投原批准，归档端按任务号和版本去重 |
| --- | ---: | ---: |
| 审核已经提交，归档尚未开始 | 恢复后 0 份 | 恢复后 1 份 |
| 归档已经提交，节点尚未返回 | 恢复后 2 份 | 恢复后 1 份 |

第一行重放审核节点，审核库认出相同回执并返回 `duplicate`。如果看到这个值就结束，原本还没写出的报告会漏掉。第二行重放归档节点，直接追加会写出第二份。修订后的路径保存原始审核票、决定和反馈，对重复的批准也投递原票。归档库用任务号和版本做唯一键，在同一事务内确认内容一致；相同键但内容不同会报错。过期批准、冲突决定和重复退稿都不能触发归档。[图和归档实现](checkpoint_handoff.py) · [边界测试](test_checkpoint_handoff.py)

在本目录运行以下命令，每种组合都会创建独立的临时库、终止第一个工作进程，再用另一个进程恢复。`--json` 会打印中断时等待的节点、票据摘要和恢复前后的归档数。

```shell
python -m pip install -r requirements-langgraph.txt
python checkpoint_recovery.py --json
python -m unittest -v test_checkpoint_handoff
```

本实验使用 LangGraph 1.2.14 和 SQLite 检查点包 3.2.0，覆盖一个审核库对应一个支持幂等写入的归档库。同步检查点保证进入下一步前持久化图状态；邮件、支付及其他远程服务能否安全重试，还取决于接收端如何处理同一业务请求。这是上游文档明确描述的恢复行为。[实验脚本](checkpoint_recovery.py) · [LangGraph 重试与幂等](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency) · [检查点持久化模式](https://docs.langchain.com/oss/python/langgraph/checkpointers#durability-modes)

### 回退工作流时保留审核意见

复核员用 ClaimCheck 对照苹果 2024 财报，批准引用全年营收 391,035 百万美元的第一稿。发布进程通过 DBOS 收到批准，随后模拟发布端离线，工作流进入失败状态。我们分别保留原稿，或让取数员在工作流失败后、原进程退出前再交一稿，把第四季度的 94,930 百万美元写成全年。后一种情况下，复核员立即发出第二稿的退回意见。这条消息还没被读取。

第一个进程正常退出后，接班进程只从本地数据库读工作流历史和稿件，复核员不再发消息。每行包含原稿和换稿两种情况，各跑一次。表中“发布”表示审核库保存了已接受的答案。

| 回退位置和消息策略 | 只有第一稿 | 发布端离线期间交了第二稿 |
| --- | --- | --- |
| 从第一次接收开始，默认删除 | 未收到批准，等待复核 | 两条都没收到，第二稿等待复核 |
| 从发布失败步骤开始，默认删除 | 复用已记录的批准，发布第一稿 | 第一稿的批准已过期，第二稿仍在等待复核 |
| 从第一次接收开始，开启 `keep_messages=True` | 重读批准，发布第一稿 | 先判定第一稿的批准已过期，再退回第二稿 |

前两行在 DBOS 3.7.0 和 [Python PR #1010 的固定提交](https://github.com/ZrsMaaa/dbos-transact-py/commit/26dc5fbf8e052d3e5caa9ce7fc5dbfce4e638843) 上结果相同。第三行使用该提交新增的选项。回退到接收之后可以复用第一次接收的结果，但默认策略仍会清掉所有未读消息。开启保留后，DBOS 负责让消息重新可读，`ReviewStore.decide` 再按原票的任务号、版本和内容判断是否有效。六组中，只有原稿未变且批准可用时才发布，引用单元格都是 `net-sales-3`。

在本目录用 Python 3.12 和独立虚拟环境复跑。输出列出收到的版本、逐条处理结果、当前稿状态和发布单元格。先用发布版跑四组。

```shell
python -m pip install dbos==3.7.0
python dbos_recovery.py
python -m unittest -v test_dbos_recovery
```

再用相同依赖换装固定提交，跑六组。源码归档不带 Git 标签，构建时需要指定本地版本名。以下为 Bash 命令，使用 PowerShell 时将第一行换成 `$env:PDM_BUILD_SCM_VERSION = "0.0.0+g26dc5fb"`。

```bash
export PDM_BUILD_SCM_VERSION=0.0.0+g26dc5fb
python -m pip install --no-deps "dbos @ https://github.com/ZrsMaaa/dbos-transact-py/archive/26dc5fbf8e052d3e5caa9ce7fc5dbfce4e638843.tar.gz"
python dbos_recovery.py
python -m unittest -v test_dbos_recovery
```

实验使用本地 SQLite、固定财报和规则复核。第一轮故障发生在写入审核决定之前，未模拟发布成功后进程突然退出。使用的 DBOS Python SDK 采用 MIT 许可。[上游源码](https://github.com/dbos-inc/dbos-transact-py) · [问题 #1008](https://github.com/dbos-inc/dbos-transact-py/issues/1008) · [修复提案 #1010](https://github.com/dbos-inc/dbos-transact-py/pull/1010) · [实验脚本](dbos_recovery.py) · [黑盒测试](test_dbos_recovery.py)

### 两份审批逆序到达

两份草稿回答同一个问题：苹果 FY2024 全年净销售额是多少？`draft_a` 引用全年列，回答 391.035 十亿美元。`draft_b` 引用了第四季度的 94.930 十亿美元，也把它标成全年。两个 LangGraph 节点同时暂停审批，各自获得一个 interrupt ID。ClaimCheck 根据报表证据生成两条决定，实验让它们按与待审列表相反的顺序送达。

第一进程将检查点和带地址的回复写入磁盘后退出。新进程读取 SQLite 并处理回复。表中“通过”和“退回”都是图中的审批记录。

| 应用如何提交回复 | 全年稿 `draft_a` | 误用季度金额的稿 `draft_b` |
| --- | --- | --- |
| 把列表直接交给 `Command(resume=...)` | 保持待审 | 保持待审 |
| 丢弃回复地址，按到达顺序重新配给待审 ID | 退回 | 通过 |
| 保留回复原有的 interrupt ID 和草稿标识 | 通过 | 退回 |

第二组构造的 ID 全部有效，LangGraph 能执行它收到的决定。错误发生在应用把决定配给另一份草稿时。`submit_decisions` 在恢复调用之前核对整批回复的 ID、草稿和决定。回执存在检查点中，相同回复可重投；已经记录的决定如果收到矛盾回复，调用会报错。路由器调用共用同一个检查点文件旁的 SQLite 锁库，两个进程同时递交回复时会依次核对最新状态。

如果进程在两份审批请求全部写入前退出，用同一路径和 `thread_id` 重新调用 `start_reviews`。测试分别在写入零份和一份请求时终止子进程，两种情况下都能恢复出两份待审请求，先前已经写入的 ID 继续有效。`read_reviews` 可查看当前检查点。

提交决定也有一个中断窗口。原版在全年稿的回执落盘后退出，重启时季度稿仍待审，直到调用方重发回复。现在 `submit_decisions` 会先校验整批回复，再把决定写入同一个 SQLite 检查点文件。此后即使提交进程退出，`start_reviews` 也能按原 ID 补齐缺少的回执。若只提交了全年稿的决定，季度稿会继续待审。若进程在这批决定写入数据库之前退出，调用方仍需重发。

回归测试分别在图开始处理回复前、全年稿回执落盘后，以及两份回执都落盘但调用尚未返回时终止提交进程。每次都从数据库重启，检查全年稿获批、季度稿退回，并检查重复启动和重发后各只有一条回执。[进程退出与恢复测试](test_parallel_reviews.py)

从 `experiments/002-review-agent` 目录运行。复跑使用本地财报夹具，不需要模型密钥。

```console
python -m pip install -r requirements-langgraph.txt
python parallel_review_replay.py
python parallel_review_replay.py --json
python -m unittest -v test_parallel_reviews
```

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

审核员在同一事务里提交退稿决定和意见。即使它在通知取数员之前退出，接班进程也可以只凭数据库路径找到下一份可办的退稿。下面的 `revise` 是应用自己的异步修订函数。

```python
from review_store import ReviewStore
from revision_worker import run_next_revision

async def repair_one(database_path, revise):
    async def generate(job):
        draft = job["ticket"]
        return await revise(draft["target"], draft["candidate"], job["feedback"])

    return await run_next_revision(ReviewStore(database_path), generate)
```

新稿提交后，任务从返工队列转入待审队列。意见可以是模型给出的文本，也可以是规则复核员返回的字段列表。两个复核员同时退回同一稿时，首个提交成功的意见会保留，另一份不同意见得到 `conflict`。旧库升级时会保留历史退稿，未记录过的理由返回 `None`。[存储与分页接口](review_store.py)

`claim_next_revision()` 按任务号选择一份最新退稿，跳过仍由其他进程持有的租约，并在同一个写事务里领取。模型调用在事务结束后开始。返回 `None` 表示本次没有领到工作，后续退稿或租约到期后可再尝试。异步入口 `run_next_revision()` 会在等待修订期间续期，失去租约时也可能返回 `None`。

默认会领取任意目标。只能处理一组目标时，可传入 `eligible_targets`，每项是一个完整的原始目标对象。空集合表示当前没有能处理的工作。目标中的额外限定字段也参与匹配。领取顺序由任务号决定，持续退回的低编号任务可能排在更早退回的高编号任务前面。已知任务号和版本时，使用 `run_revision(store, task_id, version, generate)`。查看所有当前退稿时，使用 `revision_page()`，其中也包括其他人正在处理的稿件。

在本目录运行 `python queue_discovery.py` 可复查事务数。实验把 500 份仍在处理的退稿排在唯一可领的退稿前面。每页 100 份，分页后逐份领取需要 6 页、501 次写事务；直接领取需要 1 次写事务，两者领到同一个任务。计数只覆盖发现并领取这一段。SQLite 仍要检查排在前面的记录，写入也仍由 SQLite 串行执行。[事务数对照](queue_discovery.py) · [双进程领取和到期接班测试](test_queue_recovery.py)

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

**进程拿了任务就退出怎么办？** 领取默认有效 120 秒。到期后，下一次扫描可以重新领取。旧进程随后送来的不同候选会被拒绝。已经成功提交但丢失回执的进程，可以重投相同候选取回原票。已经发出的模型请求仍可能运行，任务超时重算时仍会产生额外调用。这里的 21 和 12 是指定调度下的本地生成次数，线上费用和延迟需要另行测量。[中断与接手测试](test_revision_claim.py)

我们还用苹果财报退稿做了一次在线抽查。两个取数员通过独立数据库连接尝试修订同一版本，首个取数员收到一次 `gpt-6.1-sol-fast` 回复，另一个在调用前跳过。模型改引全年单元格 `net-sales-3`，ClaimCheck 核对通过，数据库发布第 2 版。离线回归测试会在第一个模型调用尚未返回时启动第二个取数员，可以复验同样的竞争时序。[模型入口测试](test_model_handoff.py)

### 模型回复慢于领取期限

领取本身也可能迟到。复现实验让 SQLite 先提交一份 1 秒租约，等接班者在到期时领走任务、提交第 2 版，再把原回执交给第一个取数员。在 `072e8f6` 上，两名取数员都调用了生成函数，数据库里却只有一个第 2 版。按任务号领取和从队列领取都能复现。[旧版本执行代码](https://github.com/ZrsMaaa/agent-fieldnotes/blob/072e8f67218bbf23b426799993ec0109e772aff2/experiments/002-review-agent/revision_worker.py)

取数员现在会在进入生成函数前检查数据库写入的到期时间。已到期就跳过。若只剩通常一次续租等待的时间或更短，会先续租并检查新回执。租约已经覆盖整个请求预算时，可直接用剩余预算生成。运行 `python -m unittest -v test_claim_receipt` 可复查旧取数员的调用次数、接班者发布的内容，以及租约只剩 1 纳秒时原取数员能否续期。这组测试使用本地回调记录调用次数。[回执送达测试](test_claim_receipt.py)

在固定领取期限的版本 `9ab520a` 上，把租约设为 0.25 秒，让录制的模型回复在约 0.35 秒后返回。即使只有一个取数员，提交也会失败，数据库停在第 1 版。若第二个取数员在到期后接手，两者都会生成新稿。[当时的模型入口](https://github.com/ZrsMaaa/agent-fieldnotes/blob/9ab520a9cf6d754ed14a0e84fd11b9d43b4a7ae3/experiments/002-review-agent/model_handoff.py)

现在，模型和 AG2 的返工入口都在等待期间自动续期。每次续期只限原任务、原版本和仍然有效的令牌。默认租约为 120 秒，单次尝试的总时限为 300 秒。两个时长可以独立设置。取数进程退出后，从最后一次成功续期算起，经过一个租约间隔就可接手。模型一直没有返回时，总时限还会截断最后一次续期。已发往服务商的请求可能继续运行，晚到的回复无法发起提交。[返工执行代码](revision_worker.py)

一次在线验证把初始租约设为 1 秒。苹果财报修订请求使用 `gpt-6.1-sol-fast`，等待网关回复用时 5.32 秒。第二个取数员在请求开始 1.3 秒后尝试领取，跳过了模型调用。第一名取数员成功提交，ClaimCheck 核对全年金额 391.035 十亿美元和单元格 `net-sales-3` 后发布第 2 版。耗时记录来自这一次请求。

在本目录运行以下测试。测试让模型请求占用默认线程池的唯一线程，等另一个数据库连接读到已提交的续期，再把测试时钟推进到初始租约的到期时刻，让竞争者尝试领取。进程退出的用例在最后一次续期的到期前 1 纳秒和恰好到期时各试一次。其余用例覆盖数据库时钟先达到总时限，以及底层请求仍在运行时由另一取数员交稿。

```shell
python -m unittest -v test_slow_revision
```

### 服务端已经执行，取数进程却没存下答复

一份退稿可能停在同一版，却有两种完全不同的经历：取数员在发送前退出，或服务端已执行、回包途中取数员退出。我们用了独立的本地 HTTP 服务，每收到一次 POST 就在自己的 SQLite 库记录一次执行。旧版本在第二种情形下接班，会再发一次相同的 POST。租约令牌每次接班都会更换，把它作为请求标识仍会执行两次。[旧版模型入口](https://github.com/ZrsMaaa/agent-fieldnotes/blob/4b5390978d9547d85ebd87ce757e5bbe94db2680/experiments/002-review-agent/model_handoff.py)

| 取数进程退出的位置 | 普通接班新增的取数请求 | 如何继续 |
| --- | ---: | --- |
| 调用意图已登记，尚无本地答复，包括服务端已执行但响应丢失 | 0 | 返回本次尝试编号。查到确切答复时可补录。若决定接受可能重复执行的成本，可按该编号重试。 |
| 答复已保存，新稿尚未提交 | 0 | 从数据库取回同一次答复，提交新稿并交给复核员。 |
| 新稿已提交，审核尚未保存 | 0 | 复核员读取待审稿，重新检查证据和期间。 |

领取退稿和登记调用意图共用一个 SQLite 事务。登记项绑定任务、原稿版本、服务标识及完整请求，包括模型、参数、提示词与财报。答复保存在同一数据库中。接班者如果更换模型或财报，会收到请求不匹配错误。并发授权同一个不确定尝试时，至多一方获得新的发送资格。即使旧答复随后到达，也无法覆盖新尝试。复核员自己的调用仍可能重放。[调用日志](model_call_journal.py) · [并发测试](test_model_call_journal.py) · [进程中断测试](test_model_call_recovery.py)

在本目录运行 `python -m unittest -v test_model_startup test_model_call_recovery test_model_resume_cli test_concurrent_resume` 即可离线复验。要在实际网关运行苹果示例，以下第一条会发起模型调用，完成后写入新的 JSON 记录。数据库路径一旦出现，就可以用第二条从已提交的稿件恢复。若原取数员仍持有有效租约，等它到期再试。

```shell
python model_handoff.py --live --record apple-run.json --database apple-run.sqlite
python model_handoff.py --live --resume --database apple-run.sqlite
```

首次启动会在同目录的临时库中写入苹果年度营收任务、首稿和原始财报快照，关闭 SQLite 连接，再以不会覆盖已有文件的方式把库放到指定路径。在这之前进程退出，目标路径仍然可用于重新开始。文件就位后才会发出第一个模型请求。若接班时只有第 1 稿，程序直接准备实验中原定的第 2 稿，交给复核员，然后完成财报修订。

恢复时使用库中的财报快照。较早的库可以从已记录的取数请求中还原财报。旧库若只有初始任务或原定的待审首稿，程序校验本地财报与历史版本的 SHA-256 后补存快照。其余已处理过的草稿缺少证据时会停止恢复。

**两个进程同时恢复时，谁能继续修订？** 例如进程 A 正在复核第 2 稿，进程 B 已提交并退回第 3 稿。A 的审核结果过期后会停止，不会接着替第 3 稿调用取数员。即使 A 刚成功退回第 2 稿，也只能领取这一版。若有其他进程抢先推进，请核对最新稿后另行恢复。

首次运行和恢复时，程序都在写入预设季度稿的同一事务内确认首稿仍待审。若首稿刚被退回，程序会停止并保留反馈。若另一进程已写入同样的季度稿，本次运行也会停止，避免接手对方的稿件。

两个复核员仍可能分别发出模型请求。相同决定和反馈可以重放，互相矛盾的决定会报告 `conflict`。过期或无效的回执也会让恢复命令以非零退出码结束。首次运行和恢复都从库中读取原表快照。复核员和取数员各自获得一份副本，即使调用方在等待期间修改了传入的财报，ClaimCheck 仍按原表核对。[并发恢复与财报核对测试](test_concurrent_resume.py)

恢复命令先以只读方式识别任务及其原始目标。零字节文件无法证明属于哪次运行，遇到这种旧文件可保留现场，换一个新路径开始。误选其他业务的 SQLite 文件时，程序会在建表和模型调用前退出。[启动与恢复测试](test_model_startup.py)

当程序报告 `UncertainModelCall` 时，默认保留现场。若服务商提供查询且已核实同一次请求的原始答复，调用 `ModelCallJournal(path).complete(task_id, revision, attempt, answer)` 补录后即可恢复。若选择重新发送，在恢复命令末尾加 `--retry-attempt <本次尝试编号>`。示例只为取数调用登记意图。直接使用 Python 接口时，传入 `model` 启用该行为，自定义服务另传 `provider` 区分端点或配置。使用普通回调且省略模型标识时，仍采用已有的接班重试行为。[模型入口](model_handoff.py)

LangGraph 1.2.14 的对照也体现了这条边界。在同一线程恢复时，已写入检查点的任务返回值可以重用；任务在保存返回值之前失败时，同一任务 ID 会再次调度执行。服务端能否识别重复请求取决于具体接口的契约。上述实验统计客户端 POST 和本地服务执行次数，线上计费需服务商记录确认。[LangGraph 保存结果的恢复路径](https://github.com/langchain-ai/langgraph/blob/70dd64065bffaa3b6ab61a33f1f020fb54db8efa/libs/langgraph/langgraph/pregel/_runner.py#L746-L763)

同一退稿的所有模型取数员都需要走带模型标识的恢复入口。旧版取数员和通用 AG2 规则队列只认识租约，租约到期后仍可能独立生成。运行这组实验时应让它们使用各自的审核库。

一次在线抽查使用相同的苹果财报。取数员调用 `gpt-6.1-sol-fast` 得到 391.035 十亿美元并保存答复，在提交新稿前立即退出。此时审核库仍显示第 1 版待返工。租约到期后，接班者从日志取回同一答复，新增模型调用为 0。ClaimCheck 核对原表全年列 `net-sales-3` 后，审核库发布第 2 版。[公开请求、答复和恢复记录](saved-model-answer.json)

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

### 两个取数员各自只持有一家公司的财报

同一个 SQLite 文件里有亚马逊和苹果两份 FY2024 营收退稿。亚马逊任务号排在前面，苹果取数员先启动。在此前的通用领取入口上，苹果取数员先取得了亚马逊的租约，随后因为苹果表里没有 AMZN 全年营收而报错。此时亚马逊取数员即使持有正确财报，也得等这份租约到期。`python -m unittest -v test_model_handoff.AG2HandoffTests` 包含这个旧行为的对照用例，可看到同一份稿一直到原租约到期才可重新领取。[当时的领取实现](https://github.com/ZrsMaaa/agent-fieldnotes/blob/0c2351be13d7f175e2a4f71d41dbef965254f63b/experiments/002-review-agent/review_store.py) · [对照用例](test_model_handoff.py)

现在 `repair_next_with_evidence(store, researcher, evidence)` 从本地证据表列出有唯一单元格的目标，每项包含发行人、指标、财年和期间。在发放租约前，SQLite 将这些目标与建任务时保存的完整目标比对。缺少年份、同一目标有两条候选单元格、或任务带有表格未覆盖的额外限定时，稿件会留给其他取数员。这里假设应用提供可信的证据表；最终金额和引用仍须通过 ClaimCheck 复核。指定 `eligible_targets` 时需要 SQLite 支持 `json_each`，SQLite 3.38 起默认包含这项功能。

在本目录安装 `requirements.txt` 后，运行 `python reliable_handoff.py --json`，查看 `mixed_evidence_returns`。两位 AG2 取数员按顺序在同一库接班，苹果稿发布第 2 版，引用 `net-sales-3`，为 391.035 十亿美元；亚马逊稿也发布第 2 版，引用 `ops-r8-c14`，为 637,959 百万美元。这次使用离线规则。并发回归另行让两个取数员的生成过程重叠，检查各自提交到正确的任务。[AG2 实验](reliable_handoff.py) · [领取与并发测试](test_queue_recovery.py)

### 稿件和引用都来自另一家公司

苹果取数员领到了正确任务，但退稿中写的是亚马逊全年营收 637.959 十亿美元，附的也是亚马逊原表。复核员在苹果表中查不到该来源，留下 `source_not_found`。原先的规则取数员只会修改反馈点名的字段，因此仍然去苹果表里找 AMZN，报错后任务停在第 1 版。把两家公司对调也出现同样结果。另一次用苹果季度数回答全年问题，去掉引用后，旧取数员会为季度数补回真实的季度出处，还需要再次退稿。[旧版规则](https://github.com/ZrsMaaa/agent-fieldnotes/blob/f15656997c1a3c9514c0e4982641cec1897850e1/experiments/002-review-agent/reliable_handoff.py)

修订时，遇到缺少引用、找不到来源或找不到单元格，规则取数员改用建任务时保存的公司、指标、财年和期间，在自己的原表里重新定位。只有定位到唯一单元格才能交新稿，之后仍需复核员独立验算并批准。已有退稿可直接重试；遇到文本反馈或旧库中缺失的反馈，取数员会先用自己的原表核对旧稿。引用能解析且审核员给出了字段列表时，仍逐项处理列出的字段。[规则实现](reliable_handoff.py) · [修订与重新审核的测试](test_model_handoff.py)

我们还给现有的模型取数入口各发了一次相同的跨公司退稿。温度设为 0，`gpt-6.1-sol-fast` 分别交回苹果 391,035 百万美元（`net-sales-3`）和亚马逊 637,959 百万美元（`ops-r8-c14`）。ClaimCheck 核对两张原表后，两份任务都发布了第 2 版。这两次请求使用修复前就已有的模型入口，只描述这两个固定输入上的表现。[两次模型请求、答复与核验记录](cross-issuer-model.json)

```shell
python -m unittest -v test_model_handoff.AG2HandoffTests test_cross_issuer_replay
```

前一组需要安装本目录的 AG2 依赖。后一组仅需 Python 标准库，会从财报样例重建输入，逐份重放上面的模型答复并核验数据库结果。

### 单位换算和延迟回执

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
