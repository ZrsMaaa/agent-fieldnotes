# 中途订阅后，复核员会把同一笔费用算两次吗？

取数 Agent 分四次发送一份合成费用报告，金额依次是 10、20、20、5 元。两笔 20 元分别发生，真实合计是 55 元。复核员在发送过程中加入，先收到整份任务的快照，再从同一条 gRPC 订阅接收追加内容。

在 A2A Python SDK 1.4.1 上，如果第一笔 20 元刚存好、还没广播，这笔费用会同时出现在快照和后续更新里。流式预览据此算出 75 元，遇到 58 元限额就会误判超额。反过来，如果按金额去重，两笔真实的 20 元会被合成一笔，35 元的结果又会错误放行本应超过 50 元限额的报告。

## 对照结果

每行从一次新的任务开始。暂停点使用 SDK 的公开 `TaskObserverPlugin.on_task_event`，取数员和复核员各自建立 gRPC 连接。金额单位为分。

| 订阅时已保存的明细 | 1.4.1 按流拼接 | 1.4.1 按金额去重 | 1.4.1 读取最终任务 | PR #1676 按流拼接 |
| --- | ---: | ---: | ---: | ---: |
| 1000 | 5500 | 3500 | 5500 | 5500 |
| 1000、2000 | 7500 | 3500 | 5500 | 5500 |
| 1000、2000、2000 | 7500 | 3500 | 5500 | 5500 |
| 1000、2000、2000、500 | 6000 | 3500 | 5500 | 5500 |

第一行的首段更新会替换已有的费用明细，重复收到它仍得 5500。其余三行中的重复更新都是追加。上游修复给本地任务快照标记修订号，让服务端跳过快照已经包含的更新，后写入的同额明细仍能送达。[上游修复及回归测试](https://github.com/a2aproject/a2a-python/pull/1676)

## 复核员何时作出决定

流中的金额供预览。复核员随后调用 `GetTask`，核对任务 ID、`COMPLETED` 状态，以及唯一的 `expenses` 报告。本次任务约定四笔费用，最终报告必须恰好有四个 Part，每个 Part 都用 ASCII 数字表示一笔非负整数分。报告缺失、重复、明细条数不符或金额不能解析时，复核结果为 `unavailable`。通过这些检查后，复核员按实际明细求和，合计等于限额时记作 `within_limit`。

在四个订阅时点，最终任务中的 5500 分都超过 5000 分限额，且都在 5800 分限额以内。本例还给每笔费用附上独立的 `receipt_id`。复核员将任务中的编号和金额与独立保存的原始清单逐一匹配。发送端用另一笔费用替换原明细时，即使条数仍然是四条，复核结果也会是 `unavailable`。没有原始清单时，旧的金额-only 报告继续按条数检查。每次复跑都启动本机服务并传输一份报告，复核逻辑按规则执行。

## 跨语言费用复核

取数员和客户端可以分别使用 A2A Python SDK 和 JavaScript SDK。两个方向都从任务的第一条事件开始读，逐笔核对凭证编号、整数分、追加标志和最后一段标志。流结束后，客户端用任务 ID 调用 `GetTask`。复核员用这次读取的报告与原始凭证清单核对。JavaScript 客户端通过 SDK 的 ProtoJSON 格式把读到的任务交给 Python 复核员。

| 取数员发送的报告 | 收到的明细合计 | 50 元限额 | 58 元限额 |
| --- | ---: | --- | --- |
| 四张原始凭证 | 55 元 | 超额 | 限额内 |
| 同样四张，换序发送 | 55 元 | 超额 | 限额内 |
| 少一张 20 元餐票 | 35 元 | 无法核实 | 无法核实 |
| 第二张餐票换成重复的 5 元停车票 | 40 元 | 无法核实 | 无法核实 |
| 两行都用第一张 20 元餐票的编号 | 55 元 | 无法核实 | 无法核实 |
| 火车票与停车票互换金额 | 55 元 | 无法核实 | 无法核实 |

六份报告在协议层都标记为已完成。使用 JavaScript 服务端时，Python 客户端还在同一个 `context_id` 下并发提交这六份报告。等所有流结束，再按提交的逆序读取六个不同的任务 ID，每次都取回了对应的明细。两个方向在 Python SDK 1.4.1 和固定提交 `7402a0c` 上得到相同结果，JavaScript SDK 均为 1.3.0。

## 复跑

在本目录的 Python 3.12 虚拟环境中执行。首次安装需要网络，实验运行时只连接本机。

```shell
python -m pip install -r requirements.txt
python report_review.py
python -m unittest discover -v
```

输出记录实际 SDK 版本、订阅时的快照、各自重建的明细、合计和两档限额下的决定。`report_review.py` 还会重放重复较便宜的凭证、重复同额凭证和金额被替换的凭证。按行数求和的旧逻辑可能放行这些报告，带原始清单的复核逻辑会返回 `unavailable`。要重放表格右列，在另一虚拟环境安装受测提交，再运行同一个脚本。

```shell
python -m pip install "a2a-sdk[grpc] @ git+https://github.com/ZrsMaaa/a2a-python.git@7402a0ce8bcd8ef5ccd557d2230c06f02cf295cc"
python report_review.py
```

发布版来自 PyPI。实验使用 A2A Python SDK 的公开 gRPC 和插件接口。SDK 采用 Apache-2.0 许可。[PyPI 1.4.1](https://pypi.org/project/a2a-sdk/1.4.1/) · [上游源码与许可证](https://github.com/a2aproject/a2a-python/tree/v1.4.1)

复跑跨语言实验时，在装好上述 Python 依赖的环境中使用 Node.js 22，在本目录执行以下命令。测试会启动本机 gRPC 服务，结束后自动关闭。JavaScript SDK 采用 Apache-2.0 许可。[npm 1.3.0](https://www.npmjs.com/package/@a2a-js/sdk/v/1.3.0) · [JavaScript SDK 源码](https://github.com/a2aproject/a2a-js)

```shell
npm ci
python check_js_interop.py
```

## 回执丢失后的记账

### 问题

A2A 的 `Send Message` 幂等是可选能力。传输消息带有 `message_id`，应用却需要一个由提交方保留的稳定报销单号。若服务已经提交账本，响应在返回前丢失，客户端重试可能得到一个新的任务 ID。只按任务 ID 记账会把同一张报销单算两次。

### 实验安排

`booking_retry.py` 启动真实的本机 A2A gRPC 报告服务和一个记账服务。记账服务对每次请求执行以下顺序：

1. 将原始请求转发给报告服务，取得真实任务 ID。
2. 用 `GetTask` 读回已完成任务，按独立的 `receipt_id` 和整数分清单复核四张凭证。
3. 用 SQLite 事务按稳定的 `claim_id` 写入每张凭证。
4. 第一次提交后、返回 gRPC 响应前注入一次 `UNAVAILABLE`。

随后关闭并在同一地址重建记账服务。客户端重新发送完全相同的 protobuf 字节。每次记账调用都重新打开并关闭 SQLite 连接，因此实验同时覆盖了服务重启后的持久状态。账本使用 `receipt_id` 唯一约束。相同 `claim_id` 和相同凭证集合返回 `already_booked`，换票、改价或跨单复用凭证会整笔回滚。

### 实测结果

| 观察项 | 发布版 Python SDK 1.4.1 | 对照提交 `7402a0c` |
| --- | ---: | ---: |
| 第一次客户端结果 | `UNAVAILABLE`，提交后注入 | `UNAVAILABLE`，提交后注入 |
| 第一次提交后读账本 | 1 笔、5500 分 | 1 笔、5500 分 |
| 重试客户端结果 | 新任务 ID、`already_booked` | 新任务 ID、`already_booked` |
| 最终按 `claim_id` 记账 | 1 笔、5500 分 | 1 笔、5500 分 |
| 独立按两个任务 ID 记账 | 2 笔、11000 分 | 2 笔、11000 分 |

两次请求的 SHA-256 相同。两次真实任务都经 `GetTask` 独立复核为 5500 分。按任务 ID 的对照账本只用于展示重复记账的后果，不参与幂等账本。故障注入位于本实验的记账服务中，结果说明应用层账本规则如何处理回执丢失，不代表所有 A2A 服务端都提供幂等保证。

### 复跑

在 Python 3.12 虚拟环境中执行：

```shell
python booking_retry.py
python -m unittest discover -v
```

实验会打印两次真实任务 ID、请求摘要、客户端状态、逐笔复核金额以及两份 SQLite 账本的最终汇总。测试还覆盖相同报销单更换等额凭证、跨单复用凭证、超限、未完成任务、SQLite 大整数和两个独立连接并发重试。

### 用报销单号查回执

提交方收到 `UNAVAILABLE` 时，手里可能只有自己发出的 `claim_id`。能读取记账服务 SQLite 账本的对账人员可以直接查这张单，即使报告服务和记账服务都已关闭。在本目录执行，路径换成记账时使用的账本。

```shell
python claim_status.py /path/to/claims.sqlite expense-55
```

命令只用 Python 标准库，以只读方式打开账本。查到已记账的单据时，JSON 包含 `status: "booked"`、`total_cents` 和按凭证编号排序的 `receipts`。这个例子合计 5500 分，`meal-17` 和 `meal-19` 两张 2000 分餐票都保留。

已有账本中查不到这张单时，结果为 `not_found`。这个结果描述查询时已提交的数据。如果记账事务还在进行，可在提交后再查。账本路径错误或缺少凭证表时，命令打印错误并以非零状态退出。

直接运行 `python booking_retry.py` 可以用临时账本复跑。输出中的 `receipt_after_lost_reply` 是第一次提交后、重试前查到的四张凭证。下面的测试只提交一次，关闭两个 gRPC 服务后，再用独立 Python 进程查询同一张单。

```shell
python -m unittest -v test_booking_retry.BookingRetryTests.test_reconcile_lost_reply_after_both_services_stop
```

### 记账进程在提交边界退出

`booking_crash.py` 把记账服务放在独立 Python 进程里。第一次请求仍通过真实 A2A gRPC 服务生成报告，记账进程在指定边界调用 `os._exit(73)`。提交前的退出点位于四行凭证写入之后、SQLite 事务提交之前。提交后的退出点位于账本函数返回之后、gRPC 回执送出之前。报告服务所在进程在两次请求之间持续运行。

| 记账进程退出时点 | 第一次客户端结果 | 重发前按单号查询 | 新进程收到相同请求 | 最终账本 |
| --- | --- | --- | --- | --- |
| 写入四行后、提交前 | `UNAVAILABLE` | `not_found` | `booked` | 1 笔、5500 分 |
| 提交后、回执前 | `UNAVAILABLE` | `booked`，四张凭证 | `already_booked` | 1 笔、5500 分 |

两个场景的客户端错误相同。查询同一个 SQLite 账本时，已提交的凭证可直接读回。提交前退出留下的未提交写入由 SQLite 回滚。实验覆盖记账进程退出和重启，报告服务与操作系统继续运行。

```shell
python booking_crash.py
python -m unittest -v test_booking_crash
```

### 由提交方远程核对回执

客户端收到 `UNAVAILABLE` 时还没有任务 ID。它保留了原报销单号、请求字节和自己的凭证清单。等原记账进程退出、报告服务关闭后，提交方调用 `await reconcile_claim(address, claim_id, expected_receipts)`。这个调用通过 A2A `SendMessage` 把报销单号发给只读打开 SQLite 账本的回执 Agent。凭证清单留在客户端，用来逐张比对回执中的编号和整数分，凭证顺序可以不同。

| 服务退出时点与提交方持有的凭证 | 首次远程查询 | 重发记账请求 | 提交方的最终结果 |
| --- | --- | ---: | --- |
| 提交前退出，持有原始四张凭证 | `not_found` | 1 次 | `confirmed`，5500 分 |
| 提交后退出，持有原始四张凭证 | `confirmed` | 0 次 | `confirmed`，5500 分 |
| 提交后退出，持有另一张同额餐票 | `conflict` | 0 次 | `conflict` |

运行 `python remote_recovery.py` 会用三个独立账本回放上表。第三组的两份清单都是四张凭证、合计 5500 分，区别只在一张 2000 分餐票的编号。只有第一组启动替代记账服务，重发原来的 protobuf 字节，再向回执 Agent 查一次。替代记账服务在解码前计算请求体的 SHA-256，测试会将它与原始请求的摘要比对。三组最终账本各有一笔 5500 分的记录。

提交方在首次发送时把凭证编号和对应的整数分保存在内存中。查询返回 `not_found` 后，它还要核对当前清单与这份快照，编号和金额都一致才重发。原报告服务和替代报告服务都从实验的固定数据源取票。测试另行覆盖了两种换票情况。若提交前退出且客户端清单已换票，客户端报告 `conflict`，不重发。若重发时替代报告服务换了票，记账服务返回 `FAILED_PRECONDITION`。这两种情况下账本都保持为空。

`not_found` 表示查询时在可读账本里查不到已提交记录。实验在原写入进程退出后查询，重试仍沿用同一报销单号。账本打不开时，回执服务返回 gRPC `UNAVAILABLE`，客户端结束本次恢复。回执中出现其他单号、重复凭证或与明细不符的总额，也会使核对失败。

金额在结构化消息中使用十进制字符串，因为 protobuf `Value` 用双精度浮点数表示 JSON 数字。客户端核对时把字符串解析为整数分。本机服务使用合成凭证，监听回环地址。

使用本实验的 Python 3.12 环境运行。输出包含进程退出位置、首次查询、替代记账服务实际收到的提交和最终核对结果。[只读服务与提交方核对逻辑](receipt_service.py) · [故障回放](remote_recovery.py)

```shell
python remote_recovery.py
python -m unittest -v test_remote_recovery
```

### 提交方和记账进程都退出后

上一个实验靠提交方在内存里保存原始请求。这里让记账进程在 SQLite 提交前或提交后调用 `os._exit(73)`，再让提交方收到 `UNAVAILABLE` 后调用 `os._exit(74)`。恢复工作交给新的 Python 进程。它拿到本地提交记录、当前凭证清单和两个 gRPC 地址，从记录里找回单号，无需打开服务端账本。

在本目录用上面的 Python 3.12 环境复跑。第一条命令输出四组 JSON，第二条还会验证并发恢复、清单不一致和回执滞后。

```shell
python client_restart.py
python -m unittest -v test_client_restart test_submission_record
```

| 场景 | 新进程查到的状态 | 每个新进程重发次数 | 核对结果 | 最终账本 |
| --- | --- | --- | --- | --- |
| `before_commit` 写入四行后、提交前退出 | `not_found` | 1 | `confirmed` | 1 笔，55 元 |
| `after_commit` 提交后、回执前退出 | `confirmed` | 0 | `confirmed` | 1 笔，55 元 |
| `lost_twice` 提交前退出，重发入账后又丢回执 | `not_found` → `confirmed` | 1 → 0 | `unknown` → `confirmed` | 1 笔，55 元 |
| `replaced_receipt` 提交前退出，恢复时换了同价餐票 | `not_found` | 0 | `conflict` | 0 笔 |

**新进程如何认出原单？** 首次发送前，[提交方](submission_record.py)在单独的 SQLite 文件中用一个事务保存原始 protobuf 字节、凭证清单和校验值。请求里有独立生成的报销单号和消息 ID。测试在服务端刚收到请求时就从客户端文件读出了相同的字节。恢复时只读原文件，文件丢失、损坏或首次写入未完成都会中止恢复。SHA-256 用于检查数据一致性，不能证明提交人身份。

**何时重发？** [恢复进程](client_restart.py)先远程查单。只有查到 `not_found` 且当前清单逐张匹配时，才原样发出保存的请求。新请求还在 `receipt_manifest_sha256` 中携带按票号排序后计算的清单摘要。记账服务先与自己的固定数据源核对，再取报告逐张复核。即使总额相同，只要双方最初的清单中有一张同价餐票的编号不同，或两张票的金额互换，首次提交和重试都会在入账前返回 `FAILED_PRECONDITION`。旧实验没有携带这个可选字段。

**怎样验证重发？** 对比 `booking_exit.request_hashes` 与各次 `recoveries[].request_hashes`。记账服务在解码前记录每次收到的请求摘要，空列表表示没有收到重发。[测试](test_client_restart.py)还用两种字段顺序编码同一条 protobuf 消息，确认发出的字节保留原顺序。收到写入成功的回复后仍要查回执。若回执服务仍返回 `not_found`，结果为 `unknown`，这一轮不再重发。若查询本身失败，调用方会收到相应的 RPC 错误。

**并发时会多记一笔吗？** 测试让两个恢复进程都读到 `not_found` 再继续。它们各发了一次相同请求，记账服务分别得到 `booked` 和 `already_booked`。同一个 SQLite 账本按报销单号保留一笔 5500 分的记录，其中两张 2000 分的餐票都在。这个结论依赖所有写入使用同一账本和单号。实验使用本机合成凭证，在原写入进程退出后才恢复，未模拟磁盘丢失、多主写入或真实支付。
