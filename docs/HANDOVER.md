# 岬递 · 交接值班手册

本手册给**下一位值守人员**在干净环境复验用。目标是把交接中“切不过去”的三种表面症状拆开：

1. **复制没跟上**（候选缺对象，paired 阶段）；
2. **候选暂时不可达**（面板绿灯，独立探测才看得出来）；
3. **旧连接仍占着线路**（已换线，draining 阶段旧线在途不为零）。

手册的每条结论都配一次真实运行的记录：面板上的**代次**，与一个**独立的公开结果**（候选实读缺项、复制积压是否推进、旧线在途数）对齐。判定只允许三种去向：**继续交接**、**等待**、**补核**。

- 随附证据：`docs/handoff-evidence.json`（本次记录运行的完整面板快照、建议输出、操作响应、两侧卷实读）。
- 判定工具：`drill/handover.py`（只读：`GET /cape/state`、两个配送端 `GET /health`、按最新摘要 `POST /proof`）。
- 复验脚本：`drill/handover_verify.py`（从独送跑到独送，逐组重建上述面板）。

> 记录运行的环境说明：本工作区没有 Docker，记录用与交付代码相同的 `cape.gateway`、`cape.depot`（`contiguous` 与 `segmented` 各一）、`cape.ferry` 在本机多进程复现；候选停启通过终止/重启 `channel` 进程（同一持久卷，卷身份不变）实现；`bell` 用 6379 上的最小 RESP 兼容桩代替 Redis。Compose 路径的复验命令与操作见第 7 节，代码路径与记录一致。

---

## 1. 先固定判定顺序（不要先猜）

一次“切不过去”先看**阶段**，再看**该阶段里最先出现的那个阻断条件**。顺序错了就会把“复制没跟上”误当成“旧连接没结束”。

| 阶段 | 依次检查 | 对应症状 | 结论 |
|---|---|---|---|
| `paired` | ① 候选 `/health` 不可达 | 候选暂时不可达（面板可能全绿） | 等待：保持原线路 |
| `paired` | ② `paused=1` 且 `backlog>0` | 复制被暂缓，候选缺项 | 等待：先 `resume` |
| `paired` | ③ `backlog>0`（未暂停） | 复制追赶中 | 等待：归零后补核 |
| `paired` | ④ 证书不可用（无/非本代次/非本卷/缺项） | 证据缺失或失效 | 补核：`inspect` |
| `paired` | ⑤ 证书边界 < 最新回执 | 边界后有新写 | 补核：`inspect` 后再换 |
| `paired` | 以上都通过 | 证据齐全且覆盖最新 | 继续：`switch` |
| `draining` | ① 旧线在途 > 0 或旧线积压 > 0 | 旧连接仍占线 / 补齐未完 | 等待：分别见 E、F |
| `draining` | 以上都为零 | 旧线结清 | 继续：`finish` |
| `solo` | — | 无交接 | 按需 `pair` |

候选不可达排在第一位：它会让 `inspect`/`switch` 都无法完成，必须先恢复候选再看其它条件。

两条硬规则：

- **代次是操作的入场券。** 任何 `switch`/`finish`/`pause`/`resume` 请求都带当前 `generation`；代次不符返回 `409 stale-generation`，必须重读面板。
- **证书绑定“代次 + 候选卷 + 实读边界”。** 跨卷、跨代次的绿灯不能用；边界之后的新写必须重新 `inspect` 才能算“覆盖最新回执”。

---

## 2. 接手时先抄下这块（以后所有判断都以它为准）

从面板 `/cape/state` 抄，或者直接留 `drill/handover.py advise` 的 `panel` 字段：

```text
接手时间（UTC）           :
线路代次 generation       :
阶段 phase                : solo / paired / draining
活动线路 active / 卷       :
候选线路 other / 卷        :
暂缓 paused               : 0 / 1
待复制 backlog            : 个目录对象
在途下载 active_downloads : {"headland": n, "channel": m}
传输设定 rev/chunk/delay  :
目录最新回执 receipt      :
最新回执摘要 digest       :
证书 id / 代次 / 侧 / 卷 / 边界 edge / 缺 / 不符 / clear :
独立探测：候选 health（可达/不可达，卷身份）           :
独立探测：最新摘要 /proof（在/缺）                     :
独立探测：活动线路最新摘要 /proof（在/缺）             :
本次决定：继续 / 等待 / 补核 + 下一步命令 + 依据        :
```

交接双方都要签这一块。**没有代次和证书编号的交接记录视为无效**。

判定工具（只读，10 秒内出结论）：

```sh
docker compose run --rm --no-deps client python -m drill.handover advise
```

它把“面板事实”“证书是否可用”“候选与活动两侧对最新摘要的实读”放在同一份输出里，并给出 `decision` 与 `next`。真实记录里 15 次调用全部 **≤ 10.9 ms**（面板与实读都在同一局域网内），远低于验收要求的 2 分钟。

---

## 3. 五组真实记录（面板 ↔ 独立公开结果）

以下数值全部来自 `docs/handoff-evidence.json` 的同一次记录运行（系列 `handover-ea0aa356c4`，2026-12-09 23:40:38–23:40:56 UTC，18.5 秒内完成六组）。建议里的 `generation` 是当时的实际值；复验会重新生成，**以当时面板为准**。

本次运行：六组共 **310 次首发全部 201**（A 6、B 41、C 260、D 2、F 1；E 只做换线与在途，不新发），回执 1–310 不重复；结束时两侧卷各 310 个对象、各实读 **18 029 475 字节**，卷身份分别为
`headland=abb154aa3f3c496089cb9f542a3dcc09`（contiguous）、`channel=a1a5089838f043738a6a69354f90d5f0`（segmented）。

### 案例 A — 复制暂缓（先恢复，不要反复 inspect）

面板（代次 2，23:40:38.545Z）：

| 字段 | 值 |
|---|---|
| phase / generation | `paired` / **2** |
| active / 活动卷 | `headland` / `abb154aa…` |
| other / 候选卷 | `channel` / `a1a50898…` |
| paused | **1** |
| backlog | **6** |
| 在途 | headland 0, channel 0 |
| 最新回执 | 6（`lane-3`，`9c740a3e…`，2048 字节） |
| 证书 | id 1，代次 2，侧 channel，卷 `a1a50898…`，边界 6，**缺 6**，不符 0，`clear=false` |

独立结果：

- 候选 `/proof` 对 `deferred` 的摘要 `b1c97df1…` → **null（缺）**。候选卷身份 `a1a50898…` 与面板登记一致。
- 活动线路对同一摘要：**在**（尺寸 2048）。
- 仍在用的原线路实际读出字节：`deferred` 字节 4092–4111，`X-Cape-Line: headland`，`X-Cape-Generation: 2`，ETag `"b1c97df1…"`，20 字节、SHA-256 `a7d5a226…` 与发布源一致（`inspect` 的 missing 6 项里含这一摘要）。

判定：**等待（先恢复复制）** → `POST /cape/operation/resume {"generation": 2}`；积压归零后重跑 advise。
误操作对照：`switch` 返回 **409 `inspection-required`**（当时 `inspect` 未通过，这是“证据缺失”，不是“复制落后”）。
记录的建议耗时 3.7 ms。

### 案例 B — 候选暂时不可达（面板全绿，只有独立探测能拆穿）

面板（代次 2，23:40:38.699Z 与 23:40:38.706Z，两次读数完全相同）：

| 字段 | 停摆前 | 停摆后 |
|---|---|---|
| phase / generation | `paired` / **2** | `paired` / **2** |
| paused / backlog | 0 / 0 | 0 / 0 |
| 证书 | id 2，代次 2，侧 channel，卷 `a1a50898…`，边界 6，缺 0，`clear=true`，实读 6 项 / 36 195 字节 | **同左，完全未变** |

只看面板会判“可以换线”。独立探测：候选 `/health` **不可达**；记录里在停摆期间实际发出的 `switch` 返回 **503 `depot-unavailable`**。
停摆期间继续写入：回执 7–47，其中最新 `burst-39`（`928cb606…`，2048 字节）；面板 `backlog=41`，但证书仍是边界 6 的旧绿灯（面板读数 23:40:39.687Z）。
活动线路：`while-offline` 0–63 字节读出，`X-Cape-Line: headland`、代次 2、ETag `"2c22a0c7…"`，SHA-256 `a485b252…`；活动卷 `/proof` 同时保有 `while-offline`（5000）与 `burst-39`（2048）。
候选恢复后（卷身份仍为 `a1a50898…`，未换卷）同一面板：`backlog=41`，证书仍为边界 6。

判定：**等待（保持原线路服务）**，不要换线、不要反复 inspect；候选恢复后重跑 advise → `wait:catch-up-then-reverify`（建议耗时 3.5 ms / 3.7 ms）。
记录结论：这一步同时是“判为暂缓且原线路仍保留服务”的验收案例（两次读出都落在 `headland` 且字节正确）。

### 案例 C — 候选追赶（积压归零 ≠ 可以直接换）

追赶过程：暂停复制、写入 260 个 64 KiB 对象、恢复。恢复复制后应追的是案例 B 遗留 41 项 + 本轮 260 项 = 301 项；采到第一个追赶样本时已有 4 项追上，所以首样本是 `backlog=297`。面板 `backlog` 单调下降到 0（采样 297→265→233→201→169→137→105→73→41→9→0，起止 23:40:49.317Z→23:40:53.080Z，约 3.8 秒）。

面板（代次 2，追赶中 23:40:49.317Z / 归零 23:40:53.080Z）：

| 字段 | 追赶中 | 积压归零 |
|---|---|---|
| backlog | 297 | 0 |
| 最新回执 | 307（`caught-259`，`7107cc97…`，65536 字节） | 同左 |
| 证书 | id 2，边界 **6**，`clear=true` | **仍是 id 2，边界 6** |
| 在途 | 0 / 0 | 0 / 0 |

独立结果：追赶中 `POST /proof` 对 `7107cc97…` → **null（缺）**；归零后同一摘要可读。
判定：追赶中 = **等待**（`wait:catch-up-then-reverify`，建议耗时 5.2 ms）。
归零后证书边界 6 < 最新回执 307 → **补核**（`reverify`，3.5 ms），命令 `POST /cape/operation/inspect {"generation": 2}`。
补核结果：id 3、代次 2、同候选卷、边界 **307**、checked 307、实读 **17 162 475 字节**、缺 0。
补核后 → **继续换线**（`continue:switch`，3.0 ms）：`switch` 200，进入 `draining`，代次 **3**，活动 `channel`。
**验收读（按判断继续后读到正确线路字节）**：`caught-259` 0–4095，`X-Cape-Line: channel`、`X-Cape-Generation: 3`、ETag `"7107cc97…"`，4096 字节、SHA-256 `24585f26…` 与源一致。

### 案例 D — 核验边界后有新写（证书仍绿，但边界落后）

面板（代次 **5**，活动 `channel`，候选 `headland`）：

| 时点 | paused | backlog | 最新回执 | 证书 |
|---|---|---|---|---|
| 边界前暂停（23:40:53.384Z） | 1 | 0 | 308（`long`，850000 字节） | 无 |
| `inspect` 后 | 1 | 0 | 308 | id 4，代次 5，侧 headland，卷 `abb154aa…`，**边界 308**，checked 308，实读 18 012 475 字节，clear |
| 边界后新写（23:40:53.498Z） | 1 | **1** | **309**（`after-edge`，`27f4a664…`，13000 字节） | **仍是 id 4，边界 308**，clear |
| 恢复并归零（23:40:53.619Z） | 0 | 0 | 309 | 仍是 id 4，边界 308 |

独立结果：

- 新写后候选 `/proof` 对 `27f4a664…` → **null（缺）**（暂停中，复制未跟上）。
- 同一面板下 `switch` 两种拒绝：**409 `candidate-has-backlog`**（积压 1）与 **409 `stale-generation`**（用旧代次 4）。
- 归零后候选对最新摘要：**在**，但证书边界 308 < 309 → 证据未覆盖最新回执。

判定：新写时 = **等待/先恢复**（advise 会给出 `wait:resume-then-catch-up`；同一面板上 `switch` 已实测返回 `candidate-has-backlog`，复验脚本会再断言一次该 advise 结论）；归零后 = **补核**（`reverify`，10.9 ms）→ `inspect` 得 id 5、边界 **309**、checked 309、实读 18 025 475 字节 → **继续换线**（4.5 ms）。
结果：`switch` 200 进入 `draining`，代次 **6**，活动 `headland`。
同一个公开入口的读：`after-edge` 0–63，`X-Cape-Line: headland`、代次 6、ETag `"27f4a664…"`，64 字节、SHA-256 `e9038fce…` 与源一致。

### 案例 E — 旧流未结束（可以换线，不能收尾）

面板（代次 **8**，23:40:54.010Z）：

| 字段 | 值 |
|---|---|
| phase | `paired`（换线前） |
| 活动 / 候选 | `headland` / `channel`，卷 `abb154aa…` / `a1a50898…` |
| 证书 | id 6，代次 8，侧 channel，边界 309，checked 309，实读 18 025 475 字节，clear |
| 在途 | **headland 1**（那条长下载已接单） |
| 传输设定 | rev 2 / 8192 字节 / 22 ms |
| 最新回执 | 309（`after-edge`） |

长下载接单时的固定头：`X-Cape-Line: headland`、`X-Cape-Generation: 8`、`X-Cape-Profile: 2`、ETag `"582b7170…"`、Content-Length 850000。

判定与执行：

1. 换线前：证书齐、积压 0 → **继续换线**（`continue:switch`，6.3 ms）。`switch` 200 → `draining`，代次 **9**，活动 `channel`。
2. 换线后同一时刻面板：`draining`，代次 9，`other=headland`，**在途 `{"headland": 1}`**，backlog 0，证书已清空。
   → **等待**（`wait:old-stream`，6.6 ms）；`finish` 返回 **409 `previous-line-busy`**。
3. 旧流结束（23:40:56.667Z）：完整 850 000 字节、SHA-256 `582b7170…` 与 ETag 一致（接单时的线路/代次/设定被钉住，未串段）；在途归零。
   → **继续收尾**（`continue:finish`，3.7 ms），命令为 `finish {"generation": 9}`。（记录运行随后把“真正收尾”交给案例 F 完成，以保持同一条在途记录前后可比；F 结束后回到独送，代次 10。）
4. 换线后的面板同时成立两件事：`active=channel`（新请求走新线）与 `other=headland`、在途 1（旧线只把已接单的那一条读完；接单时的线路、代次与设定被钉住）。案例 C/D 的“继续后读”发生在它们各自的换线之后，同样落在新线——这就是“旧连接仍占着线路”的正解：**换线可以继续，收尾必须等**。

### 对照案例 F — 表面症状相同，原因不同（收尾被拒 ≠ 旧流占线）

面板（代次 **9**，`draining`，活动 `channel`，旧线 `headland`）：

| 字段 | 值 |
|---|---|
| paused | 1（人为暂缓，制造积压） |
| backlog | **1**（`during-drain`，`a4f10bf5…`，4000 字节） |
| 在途 | **headland 0, channel 0** |
| 证书 | 无（收尾阶段不看证书） |

独立结果：旧线 `/proof` 对 `a4f10bf5…` → **null（缺）**；`finish` 返回 **409 `previous-line-has-backlog`**。

与案例 E 的对照：

- 同样是 `finish` 被拒，E 是 **409 `previous-line-busy`**（在途 1），F 是 **409 `previous-line-has-backlog`**（在途 0、积压 1）。
- E 该等，F 该先 `resume` 让复制推进（`wait:replication`，3.6 ms）；归零后（23:40:56.839Z）→ `continue:finish`（5.2 ms）。
- F 的 `finish` 在此前已被拒一次；记录里再跑的 `finish`（同代次 9，积压归零后）返回 **200**，面板从 `draining`/代次 9 变为 `solo`/代次 **10**，活动仍为 `channel`。这一步同时补上了 E 未执行的那次收尾。
- 只看“结束收尾失败”这一个表面是分不出来的；必须把**在途数**和**积压数**分开读。这也是交接时最常见的误判点。

---

## 4. 2 分钟验收流程（复验者视角）

从“拿到当前面板”开始计时：

| 时间盒 | 动作 |
|---|---|
| 0–25 s | 抄第 2 节面板块（代次、阶段、paused、backlog、在途、证书 id/边界、最新回执） |
| 25–40 s | 跑 `drill.handover advise`，读 `decision` 与 `next` |
| 40–55 s | 必要时跑一次独立实读（候选 `/proof` 最新摘要；draining 时看旧线在途） |
| 55–90 s | 按第 1 节顺序落判定：继续 / 等待 / 补核，写下 `next` 命令里的 generation |
| 90–120 s | 重读一次 `/cape/state` 确认代次未变；把第 2 节表格交班签字 |

记录运行的实测：**15 次判定，最慢一次 10.9 ms**（`docs/handoff-evidence.json` 的 `advice_latency` 与 `acceptance.slowest_ms`）；单次判定本身远低于 2 分钟，人工抄录与签字是时间盒的主要成本。

两类验收记录已固定在记录里：

- **按判断继续后读到正确线路字节**（案例 C）：`continued_read` = `caught-259` 0–4095，`line=channel`、`generation=3`、4096 字节、SHA-256 `24585f26…`、ETag `"7107cc97…"` 均与源一致。
- **判为暂缓且原线路仍保留服务**（案例 A/B）：`held_reads` = `deferred` 4092–4111 与 `while-offline` 0–63，均 `line=headland`、代次 2、字节逐段比对通过；其中 B 的停摆期间还实际写入并实读到 `burst-39`。

---

## 5. 交接记录模板（直接抄）

```text
交接时间（UTC）:
线路代次        : ______
阶段            : ______
活动线路/卷     : ______ / ______
候选线路/卷     : ______ / ______
paused / backlog: ______ / ______
在途下载        : headland ____ , channel ____
最新回执/摘要   : ______ / ______
证书 id/代次/边界/缺/不符/clear : ______ / ______ / ______ / ______ / ______ / ______
独立探测        : 候选可达? ______  最新摘要在候选? ______  最新摘要在活动? ______
判定            : 继续 / 等待 / 补核
下一步命令      : POST /cape/operation/______ {"generation": ______}
依据（案例字母）: ______
签字（交/接）   : ______ / ______
```

交接时**实际可用的代次与证据**必须写清：例如本案 C 的交接点是“代次 2 + 证书 id 3 + 边界 307 + checked 307”；D 是“代次 5 + 证书 id 5 + 边界 309”；E 换线后是“代次 9、证书已清空、旧线在途 1”。只写“已校验”不算。

---

## 6. 不要做的事

- 不要用**上一个代次**的请求重试 `switch`/`finish`（只会得到 `stale-generation`，真实记录见 D）。
- 不要在**候选不可达**时反复 `inspect`/`switch`（`503 depot-unavailable`），活动线服务本身不受影响。
- 不要把**积压归零**当成“证据覆盖最新回执”（C 与 D 都是归零后还要补核）。
- 不要把 `finish` 的两种 409 混为一谈：`previous-line-busy` 等旧流，`previous-line-has-backlog` 等复制（E vs F）。
- 不要在收尾阶段沿用 `paired` 阶段的证书：换线后证书被清空（E 的 `inflight` 面板 `certificate=null`）。
- 不要在没有记录代次、证书编号与两侧实读的情况下交接。

---

## 7. 干净环境复验（Compose）

```sh
docker compose up -d --wait
docker compose run --rm -i --no-deps client python -m drill.handover_verify
```

- 复验从**独送**开始、到**独送**结束，使用新的随机系列名；记录运行实测为两侧卷各 310 个对象、各 18 029 475 字节、回执 1–310 不重复、310 次首发全 201（复验按脚本断言与输出收口）。
- 脚本在案例 B 需要候选暂时不可达时会提示：在**另一个终端**执行 `docker compose stop channel`，回车后它探测到不可达才继续；提示恢复时执行 `docker compose start channel` 再回车。容器重启保留原卷，卷身份不变。
- 逐组断言：A 暂缓+积压+候选缺项；B 面板全绿但候选不可达、停摆期间写入与读回；C 追赶中途缺最新摘要、归零后补核、补核后换线与新线读；D 边界 308 < 回执 309、两种 409、补核到 309；E 换线后在途 1、finish 409、旧流 850000 字节按原线路读完；F 在途 0/积压 1、finish 409、resume 后可收尾。
- 输出末尾的 `acceptance` 给出 `advice_calls`、`slowest_ms`、`within_two_minutes`、`continued_read`、`held_reads`、`both_sides_bytes_verified`；全为真即视为本次 2 分钟验收通过。
- 说明：本手册的第 3 节数值来自上文的本地多进程记录运行；第 7 节的 Compose 命令按仓库既有入口编写，但**本工作区没有 Docker，未在此处实跑**。首次在干净环境执行时，请以脚本断言和 `acceptance` 输出为准；若停启提示与你们的 Compose 服务名不同，改用 `CAPE_CANDIDATE_STOP_CMD` / `CAPE_CANDIDATE_START_CMD` 传入等价命令。

单次手动查询（不改任何状态）：

```sh
docker compose run --rm --no-deps client python -m drill.handover advise
```

思路相同的现有演练也可交叉验证：

```sh
docker compose run --rm --no-deps client python -m drill.run --workflow hold
docker compose run --rm --no-deps client python -m drill.run --workflow switch
docker compose run --rm --no-deps client python -m drill.run --workflow drain
```
