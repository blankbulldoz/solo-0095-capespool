# 签收采证与离线复查流程

交接窗口内同一标定版可被下载多次，`ETag`、线路、代次和时间都无法区分每一次签收。
本流程用两侧共持的**传输标识（transfer_id）**作为唯一对账键。

## 两侧记录约定

| 侧 | 落地文件 | 关键字段 | 完整口径 |
| --- | --- | --- | --- |
| 网关 | `gateway_transfers.jsonl` | `transfer_id, digest, expected_bytes, line, generation, profile_rev, accepted_at, ended_at, sent_bytes, outcome(sent/aborted/open), abort_reason` | `outcome=sent` 且 `sent_bytes=expected_bytes` |
| 设备 | `device_signoffs.jsonl` | 上同标识，外加 `received_bytes, complete, digest_ok, aborted, requested_at, completed_at` | **仅当** `received_bytes=expected_bytes` 且 `digest_ok=true` 才 `complete=true` |

设备可在请求头 `X-Cape-Transfer-Id` 携带自有标识；不合法或重复时由网关重新签发，
最终以响应头回传的标识为准，两侧记录的必须是同一个值。

## 判定口径（`review/reconcile.py`）

配对只认传输标识，再用摘要、线路、代次、约定长度交叉核对。**不使用时间窗猜测**：
设备时钟偏差、记录迟到、或同摘要的另一条成功传输，都不能顶替本条证据。

- `complete` 确实完整：设备完整且服务 `sent`，摘要与字节数一致。
- `incomplete` 确认未完整：两侧一致显示提前结束（设备断开 / 服务 `aborted`）。
- `conflict` 明确冲突：同一标识两侧结论相反，或摘要、线路、代次、长度对不上。
- `insufficient` 证据不足（暂缓）：缺传输标识、服务侧无记录、服务侧记录不唯一。

每个清单项都带 `device_record` 与 `gateway_record` 的 `{file, line}` 定位，
原样重报另带 `duplicate_of` 指回首条，后补证据来源项带 `supplement=true`。

## 三轮复演（同一批流水）

1. 同摘要两次下载中拿掉一条的共同传输标识 → 该条 `insufficient`，不能借同摘要成功传输顶包。
2. 补回来自原演练、能唯一对应的服务侧记录（`--supplement`）→ 改判 `complete`。
3. 同一标识下设备完整、服务提前结束的样件 → `conflict`。

## 运行

```sh
python3 -m review.cli --device 设备.jsonl --gateway 网关.jsonl \
    [--supplement 后补.jsonl ...] --out 输出目录
```

输出 `review_checklist.jsonl`（机读）、`review_checklist.csv`（可导入表格）、
`review_summary.json`（计数与耗时）。工具不联网，重复执行字节一致，
200 条规模实测约 10 毫秒，时限要求 10 秒。
