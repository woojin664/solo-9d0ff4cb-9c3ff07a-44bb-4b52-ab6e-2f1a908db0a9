# Modbus TCP 单连接网关（仅 FC03）

一台只允许一条 TCP 连接的 Modbus TCP 仪表，要同时服务两套巡检程序。
本仓库是一个纯 Python 网关：对外接受任意多个客户端，对内只维持一条仪表连接，
把多笔 FC03 读取并发压在同一条连接上转发，并按事务号把回包准确送回原客户端。
对刚读过的寄存器，网关在 5 秒内直接复用读数，不再打扰仪表。

## 组成

| 服务 | 端口 | 作用 |
| --- | --- | --- |
| `gateway` | 5020（Modbus）/ 8081（状态 JSON） | 只转发功能码 03，单条上游连接，事务号改写与还原，5 秒读数缓存 |
| `meter` | 1502（Modbus）/ 8082（控制 JSON） | 模拟仪表：单连接限制、可延迟/乱序/断线，可切换读数 |
| `web` | 8080 | Flask 演示页：单路/双路读取 + 仪表控制 + 网关/仪表状态面板 |

## 启动

```bash
docker compose up --build
```

打开 <http://localhost:8080>。

不用 Docker 时：

```bash
python -m pip install -r requirements.txt
python -m simulator &     # 仪表
python -m gateway &       # 网关
python -m web.app         # 页面
```

## 网关关键设计

### 单连接 + 并发在途

网关只维护一条到仪表的 TCP 连接（`gateway/core.py` 的 `_UpstreamLink`）。
请求不再串行等待：客户端帧一到就改写事务号并写入仪表 socket，回包由独立的
读循环按 MBAP 长度前缀切帧。TCP 是字节流，Modbus/TCP 的长度前缀让回包切分
与「哪笔请求先发」无关，所以仪表可以任意顺序回包。

### 事务号：改写、还原、隔离

两套巡检程序可能各自从同一个号开始编（例如都用 7）。网关在转发前把事务号
换成**当前在途请求中唯一**的内部号（`_allocate_txid`），并在 `_pending` 里记录
`内部号 → (原事务号, 原从站号, 客户端会话)`。回包按内部号查表，重写回原事务号
和原从站号后写给原会话。

- 内部号在途集合与「墓碑」集合都避开，保证不会把回包错配给新请求。
- 回包带来原样的事务号；客户端连接与请求不绑定，客户端断开不影响映射表本身。

### 超时、迟到回包、断开

- 每笔在途请求有一个 `request_timeout` 定时器。超时后：从映射表摘除、给客户端回
  Modbus 异常 `0x0B`（gateway target failed to respond），并把内部号放进墓碑
  （`late_response_quarantine`，默认 `max(30s, 2×timeout)`），期间不复用。
- 真正的迟到回包到达时映射表里已无该内部号 → 直接丢弃并计数
  `late_responses_dropped`，绝不会串到别的客户端。
- 客户端断开（或写不出去）：该会话的在途请求全部摘除并进入墓碑；之后的迟到回包
  同样丢弃。
- 仪表断线：上游 supervisor 立刻让**全部在途读取**以 `0x0B` 失败；断线期间新请求
  立即以 `0x0A`（gateway path unavailable）失败，不排队不挂起。随后自动重连
  （退避 `reconnect_delay`），重连成功后清空墓碑——旧 socket 已销毁，旧号不可能
  再有回包，因此可以安全复用。

### 只转发 FC03

其它功能码在网关本地直接回 `0x01 illegal function`，不会打到仪表；数量、
地址越界同样本地拒绝。仪表返回的 Modbus 异常原样转发（保留客户端事务号）。

### 读数缓存（5 秒）

巡检程序常常把同一段寄存器连读两遍。网关把成功 FC03 读数的每个寄存器以
`(从站号, 地址)` 为键放进内存缓存（`gateway/cache.py`），有效期从**请求写到
仪表时**起算，默认 5 秒（`GATEWAY_CACHE_TTL`，设为 0 关闭）。命中时不再向
仪表发请求，直接用本次请求的事务号回包。

- **只复用当前连接、同一从站的成功读数。** 换从站或换（重连后的）仪表连接
  都不会命中；仪表断线时立即清空整个缓存——设备可能已经重启、换值。
- **整段必须来自同一笔回包。** 每个寄存器记录写它的那笔请求的序号；请求的
  范围里只要混了两个不同序号的值，就当作未命中，向仪表重读整段。这样调用方
  拿到的永远是仪表某一瞬间的一致快照，而不是拼接出来的中间态。
- **重叠地址以发出较晚的成功读取为准。** 序号在请求发往仪表时分配，不按回包
  到达顺序。两笔重叠读取乱序回包时，较晚发出的那笔覆盖重叠地址；较早那笔只
  补上没被覆盖的地址。
- **迟到回包仍写缓存。** 请求超时/客户端断开后，网关仍为内部事务号保留一份
  墓碑元数据（范围、序号、缓存到期时刻）；真正的迟到回包到达时不会转发给任何
  客户端，但会把其中「未被较新读数覆盖」的地址写进缓存，且沿用请求发出时定下
  的到期时刻，不会因为迟到而延长寿命。如果整段的最新读数都来自同一笔（迟到）
  回包，后续相同/子范围的读取就能命中；否则整段重读。

### 背压与上限

- 单客户端接收缓冲上限 64 KiB，超长直接断开。
- 每客户端回包队列上限 1024 帧，写不出去说明客户端不读了，断开而不是无限缓冲。
- 全局在途上限 `max_inflight`（默认 4096），超出回 `0x06 server busy`。

## 演示页

- **通道 A / 通道 B**：地址、数量、事务号、从站号各自可改；默认「强制两路同事务号」。
  「只读 A」「只读 B」分别发起一路（重复读同一段即可看到缓存命中），
  「同时读取两路」在两路不同线程里同时发起，结果分栏显示读数、耗时、回包事务号。
- **仪表行为控制**：切换模拟读数（寄存器值整体偏移）、统一延迟回包、
  先到先回 / 后到先回、卡住下一次回包（`stall`）、断开 / 恢复仪表、全部复位，
  以及手动「清空读数缓存」。
- **状态面板**：网关的连接状态、在途数、成功/超时/丢弃迟到回包计数，
  以及**缓存命中 / 未命中 / 条目数 / 清空次数**；仪表的设置、接入/拒绝连接数、
  **仪表实收笔数**（真正到达仪表的 FC03 请求数，缓存命中时不增加）、
  当前读数偏移，以及仪表实际看到的最近事务号（同号并发时这里应显示两个不同的改写号）。

模拟仪表在**收到请求的那一刻**取定本次读数；之后切换读数、延迟或乱序回包，
都不会改变这笔请求的答案。

## 测试与实测

```bash
pytest -q                       # 35 个用例（codec 7 + 网关 10 + 缓存 10 + 页面 8）
python scripts/verify_stack.py  # 对已启动的栈跑七个验收场景
```

`tests/` 直接起真实的 meter + gateway（随机端口）跑异步集成测试，覆盖：
同号双客户端乱序回包、单连接多笔同号并发、超时后重试、迟到回包丢弃、
客户端断开后同号复用、仪表断线与恢复、非 03 功能码拒绝、仪表异常转发、
40 笔同号压力；`tests/test_cache.py` 覆盖子区间命中、跨从站不命中、
两笔回包拼段未命中、重叠乱序回包、迟到回包只补未覆盖地址、断线清空、
TTL 过期、模拟仪表取定读数；`tests/test_web.py` 通过 Flask test client
跑通页面链路、单路缓存命中、切换读数与清空缓存。

`scripts/verify_stack.py` 用真实 socket + HTTP 驱动黑盒栈，输出七行结论。
最近一次在本机（非 Docker）实跑：

```
[ OK ] same transaction id, reordered answers: A=[7, 10] B=[607, 610, 613]; both kept client txid 0x0077; meter exceptions/connects unchanged (1)
[ OK ] timeout, retry, late answer dropped: timeout after 1017 ms -> exception 0x0B; retry returned [37, 40]; late answer dropped (total 1)
[ OK ] meter disconnect, fail fast, recover: in-flight read failed with 0x0B; offline read failed in 1 ms with 0x0A; after recovery read returned [67, 70] (connects=2)
[ OK ] repeated sub-range served from cache: read 10..19 then 12..15: second answer [43, 46, 49, 52] came from cache (meter requests stayed 7, cache_hits=1); 9..10 correctly went upstream (first read [37, 40, 43, 46, 49, 52, 55, 58, 61, 64])
[ OK ] overlapping, reordered reads: A=[0..3] answered last, B=[0..1] first; cached 0..1=[7, 10] and 2..3=[13, 16] without meter traffic; mixed 0..3 re-read (cache_hits +2)
[ OK ] late answer fills only uncovered addresses: #1 (0..3) timed out; late answer filled 2..3=[13, 16] from cache but left 0..1=[7, 10] from the newer read; mixed 0..3 re-read (late dropped=2)
[ OK ] disconnect clears the cache: cached entries went to 0 on disconnect; read after reconnect returned [307, 310] and did reach the meter (invalidations=6)

7/7 scenarios passed
```

## 配置

网关环境变量：`METER_HOST`、`METER_PORT`、`GATEWAY_LISTEN_HOST/PORT`、
`GATEWAY_REQUEST_TIMEOUT`（默认 3.0）、`GATEWAY_CONNECT_TIMEOUT`（2.0）、
`GATEWAY_RECONNECT_DELAY`（0.5）、`GATEWAY_MAX_INFLIGHT`（4096）、
`GATEWAY_CACHE_TTL`（5.0，0 关闭缓存）、`GATEWAY_STATUS_PORT`（8081）、`LOG_LEVEL`。
页面：`UI_GATEWAY_HOST/PORT`、`UI_GATEWAY_STATUS_HOST/PORT`、
`UI_METER_HOST`、`UI_METER_CONTROL_PORT`、`UI_CLIENT_TIMEOUT`（默认 6）。

网关状态口还提供 `GET /stats`、`GET /health`、`POST /cache/clear`
（演示页用它立即清空读数缓存）。

## 已知余项

- **缓存不理解仪表内部的变化。** 5 秒内仪表读数可能已经变了（电网负荷、温度），
  网关无法知道，只能靠 TTL 限制陈旧度；需要强一致的场景应把 `GATEWAY_CACHE_TTL`
  设为 0，或让调用方带写操作/刷新标志（本网关只做 FC03，没有写路径可作废缓存）。
- **缓存只按从站号区分，不区分连接来源。** 这是单上游结构决定的：两条客户端
  读同一从站同一段，会共享同一份读数。若将来接多个物理仪表，需要把仪表身份
  并入键。
- **迟到回包只能靠超时窗口猜**。Modbus 没有取消语义，网关不知道仪表何时放弃
  某笔请求；`late_response_quarantine` 期内不复用内部号，超过窗口后若仪表才回，
  理论上可能撞上同号新请求。默认 30 秒远大于常见仪表超时，但这不是协议保证。
- **重连后墓碑清空**依赖「旧 socket 关闭即旧回包不可能再被读到」这一事实，
  对 TCP 成立；如果将来改成多上游复用则需重新论证。
- 网关与页面都是单进程内存态：重启丢失统计与缓存；页面用 Flask 开发服务器，
  仅适合演示，生产应换 WSGI/ASGI 服务器并加认证。
- 仅实现 FC03（按需求）；没有实现 FC01/02/04、多从站网关路由、广播。
- 上游断线重连期间不接受「排队等重连」的请求，直接失败——这是为了不掩盖故障，
  若巡检程序需要缓冲，应在外层重试。
- 未做 TLS/Modbus Security，仪表与网关之间假定在可信网段。
