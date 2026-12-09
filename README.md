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

`PUT /cape/edition/{系列}/{版号}` 接收原始字节，单包最多 2 MiB。系列及版号首位须为英文字母或数字，其余可加短横线和下划线，最多 48 字符。首发为 201，重投为 200，输入冲突为 409。`GET /cape/edition/{系列}/{版号}` 和 `GET /cape/bytes/{摘要}` 交付相同的不可变表示。下载响应带 ETag、`X-Cape-Line`、`X-Cape-Generation` 和 `X-Cape-Profile`。响应支持全量、单个合法范围（`206` + `Content-Range`，含后缀 `bytes=-n`），也支持一次请求多个离散区间：`Range: bytes=4064-4127,1000-1063,-64` 返回 `206` 与 `Content-Type: multipart/byteranges; boundary=...`，每个部分自带绝对 `Content-Range: bytes 起-止/总长` 和该区间字节。重叠或重复区间会合并为不相交的绝对区间（相邻区间不合并），设备按响应里的绝对区间切片即可复原原请求的每一项。请求集合内所有区间都越界时返回带总长的 `416`（`Content-Range: bytes */<总长>`）；混合越界时只交付可满足的片段。无法解析的范围头按整包处理。`If-Range` 接受精确的强 ETag，不匹配（含过期验证头）时单范围与多范围都按现有整包语义交付 `200`。

在网页开通双送，待复制落地后校验候选。操作也可通过 `POST /cape/operation/{pair|pause|resume|inspect|switch|finish}` 执行，正文为 `{"generation": 当前线路代次}`。`inspect` 的 `checked` 以去重后的字节对象计数，`edge` 是纳入读证据的最后回执。暂停后可验证候选缺失和超出校验边界的积压。换线后新请求改走新侧，旧线在途数归零且补齐后才能结束收尾。`PUT /cape/profile` 接收 `rev,chunk_bytes,delay_ms`，影响后续请求。状态与操作返回的机读 `reason` 可纳入证据。

## 独立容器演练

```sh
docker compose run --rm --no-deps client
docker compose run --rm --no-deps client python -m drill.run --lanes 6 --details
```

演练须在独送阶段启动，在结束时回到原当前路由与独送阶段。每轮使用新的系列与输入。独立客户端并发发布并回读范围，发布流覆盖开放双送、正反向切流和原地重载。演练安排有意冲突、暂缓复制、证据边界后新写、尝试提前收尾、旧请求继续读取以及两端的独立内容核算。详细结果包含每次首发回执、请求起止与延迟、读取的线路和代次、操作窗口、每侧卷身份与字节核验。客户端使用同一单调钟给并发事件打时间戳，延迟以首次请求为口径。常用检查可用 `--workflow` 选择 `publish`、`retry`、`ranges`、`multirange`、`pair`、`hold`、`inspect`、`switch`、`drain`、`reload` 或 `evidence` 获取该工作流的摘要。

### 多段范围验收（r007）

```sh
docker compose run --rm --no-deps client python -m drill.multirange --details
# 等价的统一工作流入口：
docker compose run --rm --no-deps client python -m drill.run --workflow multirange --lanes 6 --details
```

该验收从真实 HTTP 入口执行并在失败时以非零码退出：发布确定性的 1 MiB 标定包，分别在 `headland`（连续 BLOB）与 `channel`（4 KiB 分片）两种布局上核对六段矩阵（跨 4 KiB 边界、重叠、重复、后缀、一项整体越界），逐部分校验字节并按绝对区间复原原请求每一项；单独验证全部越界返回 `416 bytes */1048576`；用有效与过期强 `If-Range` 各跑一次（过期必须回到 `200` 整包）；在六路首发线程并发期间连续发 30 个六段请求（每有效段 ≤ 64 字节），按发起到读完整个多段响应计 P99（30 个样本的 P99 即最慢样本）并要求 ≤ 100 ms；最后用放慢的六段响应在消费途中执行真实 `pair → inspect → switch`，断言响应头与全部片段始终来自切换前的同一线路、代次和版本，切换后的新请求走新线，收尾后把路由复原到初始线路。可用 `--origin` 指向非 Compose 地址（或设 `CAPE_ORIGIN`），`--requests`、`--p99-limit-ms` 可调。

独立自动化测试套件延后。上述演练和检查均从真实运行入口执行。
