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

## 独立容器演练

```sh
docker compose run --rm --no-deps client
docker compose run --rm --no-deps client python -m drill.run --lanes 6 --details
# r006 三次演示：热调档接管 + 断开释放 + 六路首发（标准输出最后一行为证据 JSON）
docker compose run --rm --no-deps client python -m drill.r006 --lanes 6
# 也可走工作流别名：python -m drill.run --workflow r006
```

`drill.r006` 依次执行三场演示并在任一断言失败时以非零码退出：

1. **接管提速**：发布约 850,000 字节标定包并完成开双送、补齐、校验；先置慢档（8192 字节/段、30 ms），换线前后各发一个 128 KiB 节奏探针（头部 `X-Cape-Line`/`X-Cape-Profile` 与到达间隔可区分旧线慢节奏和新线快节奏）；设备以原慢档带 `Range: bytes=0-849999` 与精确强 `If-Range` 开始读，收到首个 8 KiB 后才执行换线并提交快档（65536 字节/段、0 ms）。断言完整旧流从首字节起 1.8 秒内结束、字节与源一致、响应仍锁定原线路/代次/范围/ETag，且网关 `transfers` trace 记录旧流中段切换到快档修订；随后用旧修订提交 `PUT /cape/profile`，保留 `409 stale-profile` 证据。
2. **主动断开**：另开一条 1024 字节/段、60 ms 的慢档旧线流，在换线与设定更新同窗口由客户端关闭套接字；轮询 `/cape/state` 的旧线在途计数必须在数秒内归零（trace 结局为 `aborted:BrokenPipeError`），随后 `finish` 顺利回到独送，不等待残留连接。
3. **六路首发**：在同一轮运行内调用 `drill.run.scenario(6)` 官方六路全流程，六路首发标记全部成功、`first_errors=0`，并完成两侧卷的独立字节核验。

每场演示另含一次六路并发首发小批次（6/6 回执）。证据 JSON 含全部时间戳、探针到达序列、trace 修订切换、断开释放轨迹、旧修订拒绝响应与六路演练摘要；设置 `CAPE_R006_EVIDENCE=/path/r006-evidence.json` 可额外落盘。

演练须在独送阶段启动，在结束时回到原当前路由与独送阶段。每轮使用新的系列与输入。独立客户端并发发布并回读范围，发布流覆盖开放双送、正反向切流和原地重载。演练安排有意冲突、暂缓复制、证据边界后新写、尝试提前收尾、旧请求继续读取以及两端的独立内容核算。详细结果包含每次首发回执、请求起止与延迟、读取的线路和代次、操作窗口、每侧卷身份与字节核验。客户端使用同一单调钟给并发事件打时间戳，延迟以首次请求为口径。常用检查可用 `--workflow` 选择 `publish`、`retry`、`ranges`、`pair`、`hold`、`inspect`、`switch`、`drain`、`reload` 或 `evidence` 获取该工作流的摘要。

独立自动化测试套件延后。上述演练和检查均从真实运行入口执行。
