# 空卷接替值班手册

这份手册只覆盖一件事：**把已经退下的那一侧换成空卷，同时当前线路继续服务**；
换出来的空卷由分发进程按目录缺口补齐、再次核验后可以接任。所有命令都在项目根目录
执行，步骤不跳过、不并行。

> 演练记录：`ops/records/native.jsonl`（53 行，`python ops/rehearse.py --driver native`
> 产出）。每行是某一步的原始 JSON；下文用 `step` 名引用。同一套步骤也能在真实
> Compose 栈上跑（需要 Docker）：`python ops/rehearse.py --driver compose
> --out ops/records/compose.jsonl`。本机没有 Docker，所以只有 native 记录；
> 两条路径的步骤名和证据字段完全相同。

## 0. 一次性准备

```sh
cp -n .env.volgen.example .env.volgen
COMPOSE=(docker compose -f compose.yaml -f ops/compose.blank-volume.yaml
         -p capespool --env-file .env.volgen)
"${COMPOSE[@]}" up -d --build --wait
```

`.env.volgen` 是换卷时**唯一**要动的文件，里面是两个带生成号的卷名：

```
CAPE_VOLGEN_HEADLAND=capespool_headland_g1
CAPE_VOLGEN_CHANNEL=capespool_channel_g1
```

每个新生成号首次挂载时是一个空卷；旧卷不删，便于回看或复原。`ops/rotate.py` 的所有
步骤都在 `switchboard` 容器里执行（它持有 `/state` 和回环网关）：

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py <step> ...
```

每个步骤打印一行 JSON，`ok:false` 时看 `reason`，不要凭感觉继续。

## 1. 先看状态

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py board        # step: board
```

每一侧有一个 `label`：

| label | 含义 |
|---|---|
| `in-service` | 正在服务的一侧（卷身份 = `route.active_volume`） |
| `retired-old` | 已退下、还挂着旧数据的卷 |
| `blank-standby` | 空卷（`objects: 0`，卷身份是新 incarnation） |
| `filling` / `filled-awaiting-verification` | 候选正在补齐 / 已补齐但还没有本代次校验 |
| `filled-verified-ready-to-hand-over` | 已补齐，并拿到**本代次、本卷**的字节级校验，可接任 |

`sample_confirmed_here` 来自 depot 对同一份已确认样本的实读重算，不是从目录或旧校验
推断的。数据经 `/cape/probe` 取得；`/cape/state` 保持只读目录、不触网，所以控制台和
演练的高频轮询不会拖慢下载。`first_seen_as` 用来区分卷身份是原生一侧还是新卷。

## 2. 发布已确认的标定样本（≥ 1 MiB）

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py confirm      # step: confirm
```

固定 1 MiB，内容由种子确定性生成，任何进程都能重算同一份字节。记录里必须同时有
`sample`（sha256）、`bytes: 1048576`、`publish_ms` 和两侧 `incarnation`。后文所有
「字节级证据」都指这份样本。

## 3. 六路首发贯穿全程

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py \
  lanes --lanes 6 --hold 900 --pause 0.9 &                            # step: lanes
```

每条 lane 用 `PUT` 首发新版本、再 `GET` 读回逐字节比较；任何失败都计入 `first_errors`。
这一步必须**先于所有控制动作**启动，直到最后的 `lanes-stop`。

## 4. 把一侧正常交接出去，留下旧卷

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py wait-clear --within 90   # pair + 校验
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py record-prior --label authorized-before-retire
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py switch --within 60
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py finish --within 60
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py retire-evidence \
  --volume <刚退下的 active_volume> --side <side>
```

`retire-evidence` 把该卷标成历史证据。之后任何校验若只是重复这份旧校验（同卷、同代次），
换线会以 `retired-volume-evidence-reused` 拒绝——**旧卷的校验结果不能移作新卷证据**。

## 5. 只更换已经退下的一侧

先预检。目标侧必须是 `solo` 下未被使用的一侧（不是 `route.active`），且该侧无在途：

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py preflight --side <retired>
```

通过后记下 `old_identity`。然后只重建这一侧容器，并把 `.env.volgen` 里**这一侧**的
生成号 +1：

```sh
"${COMPOSE[@]}" rm -sf <retired>
sed -i 's/^CAPE_VOLGEN_<RETIRED>=.*/CAPE_VOLGEN_<RETIRED>=capespool_<retired>_g<N+1>/' .env.volgen
"${COMPOSE[@]}" up -d --no-deps <retired>
"${COMPOSE[@]}" up -d --wait          # 只等健康，不重建另一侧
```

不要 `down`。换卷后 30 秒内必须二选一：拿到新卷的字节级证据，或给出确切原因且原线继续
服务。

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py post-rotate --side <retired> --within 30
```

- 成功：`kind: byte-level`、`new_volume` 是新 incarnation、`old_volume ≠ new_volume`、
  `sample` 与 `bytes` 与第 2 步一致，且 `serving_line.ok: true`（服务侧仍按字节交付样本）。
- 失败（允许的分支）：`reason: candidate-incomplete-within-window`，附 `backlog`、
  `candidate_objects`、`serving_line.ok` / `serving_line.line`。这就是「确切待处理原因」，
  服务侧仍在原线服务。

想主动演示「待处理原因」，可在此之前暂停分发进程制造真实缺口，给出原因后再恢复：

```sh
"${COMPOSE[@]}" stop ferry
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py post-rotate --side <retired> --within 30
"${COMPOSE[@]}" start ferry
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py post-rotate --side <retired> --within 60
```

**只停 ferry 不会停服务侧。** 演练记录里两个分支都跑到了：
`post-rotate-headland` → `byte-level`、`elapsed_s ≈ 0.5`；`post-rotate-channel` →
`candidate-incomplete-within-window`（`candidate_objects: 0`），恢复后
`post-pending-evidence` 在 0.5 秒内给出同一新卷的字节级证据。`post-rotate` 本身会
`pair` 新卷。

## 6. 把空卷补齐成可接任的候选

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py wait-clear --within 90   # step: wait-clear
```

`wait-clear` 等到 `backlog: 0`，然后立刻取一份**本代次、本候选卷**的校验，并核对：
`certificate.side/volume/generation` 必须等于当前 `route.other/other_volume/generation`；
且与任何已退下证据不同（`distinct_from_priors: true`）。

## 7. 慢下载持有旧线，确认结束前不换卷

新卷已补齐、仍是双送时，在**正在服务**的一侧开一个刻意放慢的下载（真实网关 GET，
固定接单时的线路、代次、传输修订）：

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py \
  slow-open --side <serving> --escort-bytes 1048576 --delay-ms 55 &   # step: slow-open
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py \
  slow-check --side <serving> --expect-open                           # step: slow-check
```

`slow-check` 必须给出 `volume_unchanged: true`、`in_flight: 1`、`open: true`。
在它结束前先确认空卷接替的预检不会落到服务侧：

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py preflight --side <serving>
#   → 拒绝 not-solo（线路仍在双送，任何一侧都不会被空卷接替）
```

切换到已补齐的新卷（旧线进入收尾），随后立即核对这条流仍钉在旧线，并确认三次拒绝：

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py switch --within 60
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py slow-check --side <old> --expect-open
#   → phase: draining, in_flight: 1, volume_unchanged: true, pinned.line: <old>
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py preflight --side <old>      # 拒绝 not-solo
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py finish-refused              # previous-line-busy
```

这三次拒绝合起来说明：慢下载结束前，该卷既不会被换走，旧线也不会被提前退下。

等它自然结束，核对读到的是同一份样本、且仍在接单时的线上：

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py slow-wait --within 30
#   → bytes_read: 1048576, digest == 样本摘要, pinned.line: <old>, volume_unchanged: true
```

下载结束后收尾，旧线才允许退下：

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py finish --within 60
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py retire-evidence --volume <旧卷> --side <old>
```

## 8. 只更换第二侧（另一条已经退下的卷）

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py preflight --side <retired-2>
"${COMPOSE[@]}" rm -sf <retired-2>
sed -i 's/^CAPE_VOLGEN_<RETIRED2>=.*/CAPE_VOLGEN_<RETIRED2>=capespool_<retired2>_g<N+1>/' .env.volgen
"${COMPOSE[@]}" up -d --no-deps <retired-2>
"${COMPOSE[@]}" up -d --wait
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py post-rotate --side <retired-2> --within 30
```

这一侧换卷时，另一侧仍在服务；30 秒窗口同样以字节证据或待处理原因收口。

## 9. Redis 暂时断连的对照

先有一对正在双送、候选已通过校验的线路。停 bell（Redis），让首发在**没有**消息唤醒的
情况下继续提交，候选的待复制回执留在目录里：

```sh
"${COMPOSE[@]}" stop bell
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py redis-down --count 3      # step: redis-down
```

输出必须同时包含：

- `first_ok: 3`、`first_errors: 0`：断连期间首发仍完成，且每次读回逐字节一致；
- `bell_reachable: false`；
- `pending_receipts`：这 3 个回执的摘要，仍在候选侧缺失（`backlog_after > 0`）；
- `switch_status: 409`、`switch_reason: candidate-has-backlog`：换线被拒，旧线继续服务；
- `serving_line.ok: true`：服务侧仍在发第 2 步样本的实际字节。

恢复 Redis 与分发，观察待复制回执重新推进：

```sh
"${COMPOSE[@]}" start bell
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py redis-up --within 60       # step: redis-up
```

`redis-up` 依次证明：`backlog` 归零（`recovered_in_s`）；新卷实读同一份样本
（`new_volume` 为新 incarnation，`old_volume` 不同，`sample_reproof: byte-level`）；
断连期间的 3 个回执在新卷上都有实际字节（`receipts_verified_on_new_volume: 3`）；
校验绑定新卷本代次（`certificate.volume == new_volume`，`generation` 为本代）；
旧卷证据没有被复用（`prior_volumes_checked ≥ 1`）；换线后服务侧实际字节
`live_bytes_ok: true`、`live_bytes == 1048576`、`serving_line` 为新线。

随后结束收尾：

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py finish --within 60
```

> 演练中为了让「待复制回执」真实存在，断连期间也停了 ferry 进程；「首发仍完成」要求
> 的是**网关**路径不依赖 Redis。恢复后 `cape/ferry.py` 的 `wait()` 在 bell 不可达时
> 退回有限轮询（`RECOVERY_INTERVAL`），一恢复就按目录重算缺口，不依赖丢失的消息。

## 10. 重跑空卷接替步骤

重复第 5 步时必须仍然只动「已退下」的一侧。先跑两次预检：

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py preflight --side <serving>   # 拒绝 target-is-serving-line
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py preflight --side <retired>  # 通过
```

第一条被拒绝是关键证据：**重跑空卷接替不会误停当时正在服务的路线**。接着照常空卷、
`post-rotate`、`wait-clear`，再用正常的 `switch` / `finish` 接任或保持备用；不要为了
收尾去发明额外状态转换。演练记录：

- `rerun-guard-serving-side` → `target-is-serving-line`；
- `rerun-blank-retired` → 通过，`rerun-post-check` 给新卷字节级证据；
- `rerun-serving-line-unchanged` → `same_volume: true`、`in_flight_after: 0`；
- `rerun-fill-clear` / `rerun-switch` / `rerun-finish` → 新卷正常接任，最终 `phase: solo`。

## 11. 收尾

```sh
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py lanes-stop      # step: lanes-stop
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py profile --chunk 32768 --delay 0
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py verify          # step: verify
"${COMPOSE[@]}" exec -T switchboard python ops/rotate.py board           # step: board
```

`verify` 必须给出：`first_ok`（计数）、`first_errors: 0`、`replay_bad: 0`（每条首发重投
都返回原回执号，而不是新版本）、`read_bad: 0`（每个版本仍按字节可读）、
`events_covered_by_lanes: true`。`board` 最后应为 `phase: solo`，服务侧 `in-service`、
另一侧 `retired-old`。

## 记录核对清单

| 要求 | 记录里看什么 |
|---|---|
| 样本 ≥ 1 MiB 且已确认 | `confirm`: `bytes: 1048576`、`sample` |
| 六路首发贯穿且全部成功 | `lanes-final`: `first_ok`、`first_errors: 0`；`verify`: `events_covered_by_lanes: true` |
| 慢下载结束前不换该卷 | `slow-check` / `slow-check-after-switch`: `volume_unchanged: true`、`in_flight: 1`；`slow-preflight-guard`: `not-solo`；`finish-refused`: `previous-line-busy` |
| 慢下载按原线读完 | `slow-wait`: `bytes_read: 1048576`、`pinned.line` 为旧线、`digest` 为样本摘要 |
| 只换已退下的一侧 | `preflight-*`: `side` ≠ `route.active`；`blank-*`: 只重建该侧容器/目录 |
| 旧卷 / 新空卷 / 装满可交接 | `board-*` 的 `retired-old` / `blank-standby` / `filled-verified-ready-to-hand-over` |
| 换卷后 30 秒内二选一 | `post-rotate-headland`: `kind: byte-level`；`post-rotate-channel`: `reason: candidate-incomplete-within-window` + `serving_line.ok: true` |
| Redis 断连首发仍成功、回执待补 | `redis-down`: `first_ok: 3`、`pending_receipts`、`switch_status: 409`、`serving_line.ok: true` |
| 恢复后回执推进、核对新卷身份与字节 | `redis-up`: `recovered_in_s`、`new_volume`、`receipts_verified_on_new_volume: 3`、`sample_reproof: byte-level`、`live_bytes_ok: true` |
| 旧卷校验不能移作新卷证据 | `wait-clear` / `switch` / `redis-up` 的 `retired-volume-evidence-reused` 检查；`certificate.volume` 永远是新卷 |
| 重跑不误停服务侧 | `rerun-guard-serving-side`: `target-is-serving-line`；`rerun-serving-line-unchanged`: `same_volume: true` |

## 已知边界

- 演练记录来自 native 后端（同一套 `cape` / `drill` 模块，进程级隔离等价于容器隔离，
  卷用目录生成号区分）。本机没有 Docker，Compose 命令未在本机实际执行；步骤名和证据
  字段与 `--driver compose` 完全相同。
- 30 秒窗口以 `post-rotate` 的 `elapsed_s` 计，从换卷后第一次身份探测起算。
- `verify` 的 `operations_outside_lane_window` 会列出首发结束后才发生的收尾动作
  （末次 `finish` / `switch` / `inspection`），这是预期内的。
- 演练为了在 30 秒内制造「确切待处理原因」，临时停过 ferry；真实换卷时如果复制本来就
  没跟上，直接使用同一 `post-rotate` 输出即可，不需要人为暂停。
