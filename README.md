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

`PUT /cape/edition/{系列}/{版号}` 接收原始字节，单包最多 2 MiB。系列及版号首位须为英文字母或数字，其余可加短横线和下划线，最多 48 字符。首发为 201，重投为 200，输入冲突为 409。`GET /cape/edition/{系列}/{版号}` 和 `GET /cape/bytes/{摘要}` 交付相同的不可变表示。下载响应带 ETag、`X-Cape-Line`、`X-Cape-Generation`、`X-Cape-Profile` 和全下载统一的传输标识 `X-Cape-Transfer-Id`（另有 `X-Cape-Transfer-Scope`、`X-Cape-Expected-Bytes`）。响应支持单个合法范围，无法满足时返回带总长的 416。多范围与无法解析的范围按整包处理。`If-Range` 接受精确的强 ETag，不匹配时交付整包。

### 传输采证与离线复查

每次全包下载接单时网关生成一个两侧共持的传输标识，并在进程内账本记录真实接单时刻、所用版号摘要、约定长度、线路、代次、传输修订，以及 `sent`（发送完成）或 `aborted`（设备断开等提前结束）和实发字节。设备侧只有在收满约定长度且 sha256 摘要与 ETag 一致时才把该标识记为完整，中途断开一律不完整。`GET /cape/transfers` 列出账本，`GET /cape/transfer/{标识}` 查单笔，`/cape/state` 的 `open_transfers` 暴露仍在传的流。

离线复查只按同一传输标识配对，辅以摘要核对，不使用时间窗或线路名猜测：时钟偏差、迟到记录或同摘要的另一条成功传输都不能顶替本条证据。判定分四类——`complete`（确实完整）、`incomplete`（两侧一致提前结束）、`conflict`（同一标识两侧结论或字节/摘要矛盾）、`insufficient`（缺标识、无服务侧记录或记录不唯一，只能暂缓）。每条清单项都带设备与服务原记录的文件名和行号，可逐项回查，并同时输出可导入的 JSONL 与 CSV。

在网页开通双送，待复制落地后校验候选。操作也可通过 `POST /cape/operation/{pair|pause|resume|inspect|switch|finish}` 执行，正文为 `{"generation": 当前线路代次}`。`inspect` 的 `checked` 以去重后的字节对象计数，`edge` 是纳入读证据的最后回执。暂停后可验证候选缺失和超出校验边界的积压。换线后新请求改走新侧，旧线在途数归零且补齐后才能结束收尾。`PUT /cape/profile` 接收 `rev,chunk_bytes,delay_ms`，影响后续请求。状态与操作返回的机读 `reason` 可纳入证据。

## 独立容器演练

```sh
docker compose run --rm --no-deps client
docker compose run --rm --no-deps client python -m drill.run --lanes 6 --details
```

演练须在独送阶段启动，在结束时回到原当前路由与独送阶段。每轮使用新的系列与输入。独立客户端并发发布并回读范围，发布流覆盖开放双送、正反向切流和原地重载。演练安排有意冲突、暂缓复制、证据边界后新写、尝试提前收尾、旧请求继续读取以及两端的独立内容核算。详细结果包含每次首发回执、请求起止与延迟、读取的线路和代次、操作窗口、每侧卷身份与字节核验。客户端使用同一单调钟给并发事件打时间戳，延迟以首次请求为口径。常用检查可用 `--workflow` 选择 `publish`、`retry`、`ranges`、`pair`、`hold`、`inspect`、`switch`、`drain`、`reload` 或 `evidence` 获取该工作流的摘要。

独立自动化测试套件延后。上述演练和检查均从真实运行入口执行。

## 签收采证与离线复查演练

六路首发贯穿一次真实换线：同一标定版（同摘要）在旧线与新线各下载一次，两次时间窗真实重叠，其中新线那一笔由客户端读到三分之一主动断开。网关与设备两侧分别记录同一个传输标识并各自落 JSONL。演练结束时回到起点的线路与独送阶段。

```sh
# compose 环境（生产口径，Python 3.12）
docker compose run --rm --no-deps client python -m drill.handoff_drill
# 本机无 Docker 时的等价真实栈（多进程 HTTP，自动起栈、演练、拆栈）
python3 -I scripts/local_stack.py -m drill.handoff_drill
```

落地输入写在 `drill-out/live/`：`gateway_transfers.jsonl`（服务侧接单与结束事实）、`device_signoffs.jsonl`（设备侧只在长度与摘要都通过后记完整）、`drill_summary.json`。

```sh
# 以真实流水扩充 200 条设备 JSONL（含 10 条原样重报、5 条后补证据）
python3 -m review.samplegen --live drill-out/live --out samples/signoff-review
# 从两份落地输入生成可导入复查清单（JSONL + CSV）
python3 -m review.cli --device 设备.jsonl --gateway 网关.jsonl \
    [--supplement 后补.jsonl ...] --out review-out/run
# 用同一批流水复演三次：缺标识暂缓 → 补回唯一服务侧记录改判 → 同标识矛盾判冲突
python3 -m review.replay --samples samples/signoff-review --out review-out/replay
# 一条命令跑完整条流水线（起栈、演练、扩充、三轮复查）
python3 -I scripts/pipeline.py
```

复查全程离线、只读输入只写输出目录，200 条规模从读入到写出约 10 毫秒（要求不超过 10 秒），重复执行产物字节一致。判定口径与字段见 `review/model.py`，对账规则见 `review/reconcile.py`，场景清单见 `samples/signoff-review/sample_manifest.json`。本机仅有 Python 3.11 时，`scripts/shim` 提供与 3.12 一致的 `itertools.batched` 兼容垫片，不进入生产镜像。
