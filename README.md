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

## 设备订阅

`GET /cape/feed?cursor={位置}&limit={条数}&wait_ms={毫秒}` 交付断线后可接续的发布位置。每次发布和换线都在提交目录的同一事务里追加一条带当时线路快照的位置；重投与超时重发不追加。不带 `cursor` 时从当前提交边界开始，只看到此后确认的事实，早先版本不会被当成新发重放。带 `cursor` 时只返回该位置之后的条目，条目里的 `position` 就是设备下次应带的位置，`next` 已包含本次已读到的最后一条，读到空页即已追平。

- `kind=edition`：版本在该条目记录的线路上已落地，可直接按 `url` 领取；`generation/phase/active/active_volume` 是发布提交时的线路。
- `kind=line`：`pair`/`switch`/`finish` 的提交位置，`effective=true` 表示这一笔真正改换了服务线路，`active` 是此后从哪条线领取。
- 未在该线路落地的版本不会出现在页里；因此暂停复制期间的积压不会被误报为可领取。
- 位置已不可继续（保留裁剪越过它，或 `epoch` 与当前目录不符）时返回 `410 position-superseded`，并在 `X-Cape-Resync`、`X-Cape-Retained-From`、`X-Cape-Edge`、`X-Cape-Epoch` 给出可辨认的重同步边界（`epoch:序号`）；设备应从这里重新同步，而不是假定没有缺口。
- 位置格式为 `{epoch}:{序号}`；格式错误返回 400，超前于当前提交边界的返回 400 `cursor-ahead`。

在网页开通双送，待复制落地后校验候选。操作也可通过 `POST /cape/operation/{pair|pause|resume|inspect|switch|finish}` 执行，正文为 `{"generation": 当前线路代次}`。`inspect` 的 `checked` 以去重后的字节对象计数，`edge` 是纳入读证据的最后回执。暂停后可验证候选缺失和超出校验边界的积压。换线后新请求改走新侧，旧线在途数归零且补齐后才能结束收尾。`PUT /cape/profile` 接收 `rev,chunk_bytes,delay_ms`，影响后续请求。状态与操作返回的机读 `reason` 可纳入证据。

## 独立容器演练

```sh
docker compose run --rm --no-deps client
docker compose run --rm --no-deps client python -m drill.run --lanes 6 --details
```

演练须在独送阶段启动，在结束时回到原当前路由与独送阶段。每轮使用新的系列与输入。独立客户端并发发布并回读范围，发布流覆盖开放双送、正反向切流和原地重载。演练安排有意冲突、暂缓复制、证据边界后新写、尝试提前收尾、旧请求继续读取以及两端的独立内容核算。详细结果包含每次首发回执、请求起止与延迟、读取的线路和代次、操作窗口、每侧卷身份与字节核验。客户端使用同一单调钟给并发事件打时间戳，延迟以首次请求为口径。常用检查可用 `--workflow` 选择 `publish`、`retry`、`ranges`、`pair`、`hold`、`inspect`、`switch`、`drain`、`reload`、`evidence` 或 `subscribe` 获取该工作流的摘要。`subscribe` 以两个订阅者验收：一个在持续连接上跟着读，另一个在候选积压时离开，跨过接替后从上次已处理的位置恢复；期间穿插另一个系列的首发和一次因客户端超时而重投的旧版本。它核对两者拿到同一顺序的本系列新版本与生效线路变化、各条目的线路代次与实际换线一致、从保留边界之前恢复会得到重同步边界，并统计发布事实成立到条目可取的 P99。

独立自动化测试套件延后。上述演练和检查均从真实运行入口执行。
