# 岬递 · 标定包配送交接

岬递让台站发布固定标定版本，设备并发下载相同版本的完整字节或所需区间。值班员可以在发布请求继续到达时切换实际服务线路，等旧连接收尾后再下线旧线路。两种底层布局对外使用同一份字节契约。

## 本地启动

需要 Docker 和 Compose。构建镜像使用 Python 3.12，应用无额外 Python 依赖。首次构建需要基镜像，基镜像已缓存时可离线构建。运行不连接在线服务。

```sh
docker compose up -d --build --wait
```

浏览器访问 `http://127.0.0.1:8095`。可用 `CAPE_PORT` 改绑定端口。网关只发布到本机回环地址。两个配送端、Redis 和分发进程只在独立 Compose 网络内。控制台及内部 API 供受信任本地演练使用。`docker compose stop` 停止演练并保留数据。

- `headland` 在独立 SQLite 卷以连续 BLOB 保存字节。`channel` 在另一卷按 4 KiB 持久化分片。
- `switchboard` 和独立的 `ferry` 共享本地目录卷。目录保存源字节、回执、已落地事实、当前代次、校验及参数变更。
- `bell` 中的消息提示分发进程安排复制。目录才是待复制状态及恢复来源。Redis 停止时，首次写入仍以目录和活动线路的结果返回。Redis 恢复或唤醒超时以后再继续分发。
- 单网关进程拥有在途下载引用，进程重启会断开该进程已有的请求；重启配送端且保留原卷则保留对象与卷身份。活动卷不可直接替换。

## 可观察入口

```sh
printf 'mast-calibration-v1' > /tmp/cape-calibration.bin
curl -sS -X PUT -H 'Idempotency-Key: mast-v1' --data-binary @/tmp/cape-calibration.bin \
  http://127.0.0.1:8095/cape/edition/mast/v1
curl -si -H 'Range: bytes=4-14' http://127.0.0.1:8095/cape/edition/mast/v1
curl -sS http://127.0.0.1:8095/cape/state
```

`PUT /cape/edition/{系列}/{版号}` 接收原始字节，单包最多 2 MiB。系列及版号首位须为英文字母或数字，其余可加短横线和下划线，最多 48 字符。首发为 201，重投为 200，输入冲突为 409。`GET /cape/edition/{系列}/{版号}` 和 `GET /cape/bytes/{摘要}` 交付相同的不可变表示。下载响应带 ETag、`X-Cape-Line`、`X-Cape-Generation` 和 `X-Cape-Profile`。响应支持单个合法范围，无法满足时返回带总长的 416。多范围与无法解析的范围按整包处理。`If-Range` 接受精确的强 ETag，不匹配时交付整包。

在网页开通双送，待复制落地后校验候选。操作也可通过 `POST /cape/operation/{pair|pause|resume|inspect|switch|finish}` 执行，正文为 `{"generation": 当前线路代次}`。`inspect` 的 `checked` 以去重后的字节对象计数，`edge` 是纳入读证据的最后回执。暂停后可验证候选缺失和超出校验边界的积压。换线后新请求改走新侧，旧线在途数归零且补齐后才能结束收尾。`PUT /cape/profile` 接收 `rev,chunk_bytes,delay_ms`，影响后续请求。状态与操作返回的机读 `reason` 可纳入证据。

## 成套校准套件

一次台站校准由主表、补偿表和说明包共同生效。`PUT /cape/edition/{系列}/{版号}` 仍逐件发布；套件入口把若干**已发布版本**固定为一个可重试、原子确认的成套指针，设备不再逐地址拼凑两轮校准。

```sh
# 登记并确认套件：成员引用既有 系列/版号；全部可解析时一次事务冻结
curl -sS -X PUT http://127.0.0.1:8095/cape/suite/round-2026w49-alpha \
  -H 'Content-Type: application/json' \
  -d '{"members":[
    {"role":"main","family":"mast","edition":"main-v1"},
    {"role":"comp","family":"mast","edition":"comp-v1"},
    {"role":"note","family":"mast","edition":"note-v1"}]}'
# 设备读取冻结清单（含每个成员的 digest、bytes 与下载地址）
curl -sS http://127.0.0.1:8095/cape/suite/round-2026w49-alpha
# 把设备当前指针切到该套件（只能指向已确认套件）
curl -sS -X POST http://127.0.0.1:8095/cape/suite/round-2026w49-alpha/activate
curl -sS http://127.0.0.1:8095/cape/suite/current
```

契约与不变量：

- 套件标识与系列/版号同文法（首位字母或数字，其余可含 `-`、`_`，最多 48 字符）；成员 1–12 个，`role` 可省略（按位置命名 `member-N`），也接受 `"系列/版号"` 字符串或 `{"digest":"<64hex>"}` 引用。
- `PUT /cape/suite/{id}` 是幂等登记兼确认入口：新套件全部成员都已发布时返回 `201` 与冻结清单；同一标识、同一成员规范重投返回 `200` 和**同一份回执、同一个 `suite_digest`**。
- 末件尚未发布时，登记以 `pending` 持久化并返回 `409 suite-incomplete`（响应 `missing` 指出仍缺的角色）；此后用**完全相同**的请求重试，末件补齐即在一个目录写事务内确认。`POST /cape/suite/{id}/confirm` 是只重估已存规范的轮询入口。
- 未确认套件对设备不可读：`GET /cape/suite/{id}` 返回 `409 suite-not-confirmed`，激活返回 `409`，`GET /cape/suite/current` 不会把指针移到半成品——任何时刻都取不到半套。
- 同一套件标识用不同成员规范重试返回 `409 suite-conflict`，原套件（含 pending 规范与已冻结摘要）原样保留。
- 确认时冻结每个成员的 `digest` 与 `bytes`，`suite_digest` 是有序成员 `(role,digest,bytes)` 的规范化摘要。套件只按内容摘要引用既有发布与字节对象：两个套件共用的成员在目录 `blob` 表和每个配送卷的 `inventory` 中都只有一个对象，不会变成两份；各容器仍按既有交接机制保存自己的副本。
- 成员字节仍走原契约：`GET /cape/edition/{系列}/{版号}` 或 `GET /cape/bytes/{摘要}`，支持范围、强 ETag 与 `If-Range`；套件清单里给出每个成员的 `url`。
- `GET /cape/suite` 返回全部套件与当前指针；`GET /cape/state` 的 `suites` 字段携带最近套件与当前指针，操作台可登记和启用套件。

成套场景的独立真实演练（三件各 256 KiB，跨 headland 连续 BLOB 与 channel 4 KiB 分片两个容器，六路首发全程并发）：

```sh
docker compose up -d --build --wait
docker compose run --rm --no-deps client python -m drill.suite --lanes 6
# 等价入口：docker compose run --rm --no-deps client python -m drill.run --workflow suite
```

演练先确认并激活旧三件套，在六路首发持续期间提交含两个既有版本和一个后到版本的新套件：末件缺失时断言任何读取都拿不到半套、换成员重试被 409 拒绝且原套件保留；随后执行一次 headland→channel 线路接替，切线前后旧套件成员摘要逐字一致并在两容器实读核验；末件补齐后立即重试，测量到确认的耗时（要求 ≤ 2 秒，本机约 20 ms）；新套件重试与多次 GET 摘要稳定，激活后设备逐件下载核对；最后反向归还初始线路。输出单行 JSON 证据（含六路首发计数、双卷身份与核算、切线窗口和全部检查点摘要），任一断言失败以非零码退出。

## 独立容器演练

```sh
docker compose run --rm --no-deps client
docker compose run --rm --no-deps client python -m drill.run --lanes 6 --details
```

演练须在独送阶段启动，在结束时回到原当前路由与独送阶段。每轮使用新的系列与输入。独立客户端并发发布并回读范围，发布流覆盖开放双送、正反向切流和原地重载。演练安排有意冲突、暂缓复制、证据边界后新写、尝试提前收尾、旧请求继续读取以及两端的独立内容核算。详细结果包含每次首发回执、请求起止与延迟、读取的线路和代次、操作窗口、每侧卷身份与字节核验。客户端使用同一单调钟给并发事件打时间戳，延迟以首次请求为口径。常用检查可用 `--workflow` 选择 `publish`、`retry`、`ranges`、`pair`、`hold`、`inspect`、`switch`、`drain`、`reload` 或 `evidence` 获取该工作流的摘要。

独立自动化测试套件延后。上述演练和检查均从真实运行入口执行。
