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

## 退役旧版本清单

`POST /cape/retire` 一次提交整张退役清单，正文为
`{"generation": 当前线路代次, "entries": [{"family": 系列, "edition": 版号, "ticket": 原首发令牌}, ...]}`，
最多 64 项。清单在单个数据库写事务内生效：逻辑退役标记、绑定原首发令牌的终结墓碑、两侧物理释放计划以及新的控制序号同时提交。因此：

- 退役后的版号不能再经 `GET /cape/edition/{系列}/{版号}` 领取；同版号首发返回 `409 edition-retired`，用原首发令牌重投也返回 `409 edition-retired`，不能借它把版本恢复。
- 与仍在使用的版本共享字节（同摘要）的退役版本只做逻辑退役：摘要继续按 `GET /cape/bytes/{摘要}` 和活动版号完整交付，两侧都不收回共享对象。
- 交付在接单时固定线路，随后在同一把锁内登记在途引用。退役标记也在该锁内提交：已经接单的慢速下载继续完整交付，退役提交之后才接单的请求收到 `410 edition-retired`。
- 物理释放按卷进行。分发暂缓时计划保持 `pending`，两侧对象都不消失；恢复复制后，一旦该对象在每一侧都没有在途下载，两侧释放立即执行（网关按同一把锁判定）。旧线一侧要等旧线收尾、在途归零、积压清零后才满足同样条件。
- 同一退役请求重投是 `200`，并返回原有决定（`replayed: true`）；不同令牌或不同版号返回 `409`。

`GET /cape/retired` 返回逻辑退役清单、每一侧的物理状态（`pending` 待释放、`removed` 已移除、`absent` 原本不在、`sharing` 与仍活动的版本共享）及释放计划；`GET /cape/state` 的 `retired`、`reclaims`、`release` 给出同样事实。两个配送端的 `GET /archive` 与 `GET /inventory` 是独立于目录的物理证据：`archive` 记录每个摘要落地过的释放墓碑与控制序号，`inventory` 反映当前占用。

## 独立容器演练

```sh
docker compose run --rm --no-deps client
docker compose run --rm --no-deps client python -m drill.run --lanes 6 --details
```

演练须在独送阶段启动，在结束时回到原当前路由与独送阶段。每轮使用新的系列与输入。独立客户端并发发布并回读范围，发布流覆盖开放双送、正反向切流和原地重载。演练安排有意冲突、暂缓复制、证据边界后新写、尝试提前收尾、旧请求继续读取、一张 12 个 64 KiB 版本的退役清单（其中一个与在役版本同字节、一个正被设备慢速下载）、在暂缓复制时发起退役并在恢复复制后重投同一清单、以及两端的独立内容核算。详细结果包含每次首发回执、请求起止与延迟、读取的线路和代次、操作窗口、每侧卷身份、退役清单的逐项原因与物理状态、慢速下载的完整字节、迟到投递被拒后的释放状态与两侧核验。客户端使用同一单调钟给并发事件打时间戳，延迟以首次请求为口径。常用检查可用 `--workflow` 选择 `publish`、`retry`、`ranges`、`pair`、`hold`、`inspect`、`switch`、`drain`、`reload`、`evidence` 或 `retire` 获取该工作流的摘要。

独立自动化测试套件延后。上述演练和检查均从真实运行入口执行。
