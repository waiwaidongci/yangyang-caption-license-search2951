# 巡映联选（多站同一修订版字幕）

巡映团在多个站点放映同一部片子，各站用本地片名检索。本模块在既有
catalog / rights / languages / retrieval 之上增加巡映单（tour）编排，
动作经同一套 CLI 与 HTTP `/v1/actions/{action}` 暴露，全部只依赖标准库。

## 业务规则与实现对应

| 业务要求 | 实现 |
| --- | --- |
| 各站用本地片名找**同一修订版** | `select-tour` 对每站构造检索请求，取各站命中的资产交集；候选单位是资产当前发布修订号，交集保证所有站命中同一 `(asset, revision)` |
| 每站都得搜到这版 | 候选必须出现在**每一站**的标题命中里；任一站无文本命中则该候选不可选，诊断写入 `diagnostics` |
| 整个放映窗各由**一份授权**覆盖 | 每站调用 `rights.matching`，要求单条未撤回最新许可满足 `grant.start <= 窗口起` 且 `grant.end >= 窗口止`；相邻许可不拼接 |
| 按最差一站的相关度排 | 候选 `tour_score = min(各站加权相关度)`，按 `(-tour_score, -quality, asset)` 排序；单站分数与 `search-captions` 的加权口径一致 |
| 首站确认前入选版失权 → 全站重选 | `confirm-station` 在未锁定时于同一写事务内重新执行 `analyze_selection` + 落盘新一轮计划；`select-tour`/`plan-tour`/`reselect-tour` 也可显式重选。若重选无可行版本，确认返回 `confirmed:false, reason:"no_common_selection"`，不发证、不锁定 |
| 首站确认后上新版仍用确认字幕 | 首个成功确认把 `tour.selected_*` 与 `status=locked`、`locked_station_id` 固化；此后 `select-tour` 只读回锁定决定，发布新修订不移动钉选 |
| 缺授权的站等同版补证 | 锁定后某站无覆盖许可时，`confirm-station` 返回 `reason:"missing_authorization"` 与 `supplement`（含 `asset/revision/region/purpose/start/end`）；用 `record-permission` 为**同一修订号**补许可后重试即可发证 |
| 已发凭证保留原据、失权停用 | 每站凭证写入 `clearance`（与普通交付回执同表、同引用）并在 `tour_credential` 建立 `(tour,station)→receipt` 映射；引文（命中片名 + 授权版本）不可变。`get-tour` 与 `verify-tour-credential` 实时复核原授权版本，撤回后状态为 `disabled / license_revoked` |
| 撤权与确认并发认先办成的那笔 | 所有动作经 `Application` 的 `BEGIN IMMEDIATE` 写事务串行提交；撤权先提交则确认读到撤权后的状态并触发重选，确认先提交则凭证有效签发、随后撤权将其停用 |
| 确认重试不重复发证 | 领域层以 `(tour_id, station_id)` 唯一凭证自然幂等：重复 `confirm-station` 返回同一 `receipt` 与 `duplicate:true`，不新增行；`confirm-station` 同时声明为可重放动作，HTTP/CLI 的 `Idempotency-Key` 重试返回缓存回执（`replayed:true`） |
| 回读带各站命中的片名和授权 | `get-tour`（别名 `tour-detail`/`tour-state`/`tour-read`）返回每站 `matched.{locale,title,matched_terms,score,revision}` 与 `authorization`（当前覆盖许可明细）以及 `credential`（原据 + 实时状态） |

## 动作一览

| 动作 | 输入要点 | 说明 |
| --- | --- | --- |
| `create-tour` | `tour_id`、`subtitle?`、`purpose?`、`start?/end?`（巡映默认窗）、`quality_floor?`、`stations[]` | 建单并登记站点；站点可继承巡映默认 `purpose/subtitle/start/end/quality_floor` |
| `add-tour-station` | `tour_id` + 单站字段 | 锁定前追加站点；锁定后拒绝 |
| `select-tour` | `tour_id` | 全站检索、授权过滤与最差站排序，落盘计划；别名 `plan-tour`、`reselect-tour`、`tour-select` |
| `confirm-station` | `tour_id`、`station_id`、可选 `receipt/credential_id` | 确认一站并签发该站凭证；首站成功即锁单；别名 `confirm-tour-station`、`tour-confirm-station` |
| `get-tour` | `tour_id` | 回读巡映单、排序快照、各站命中片名/授权/凭证 |
| `list-tours` | `{}` | 列出巡映单与站点/凭证计数；别名 `tours` |
| `verify-tour-credential` | `receipt` 或 `tour_id+station_id`、可选 `on` | 按**钉选修订**与原授权版本复核（不受当前发布修订影响）；别名 `verify-tour`、`tour-verify` |

站点字段：`station_id`（1–32 位字母数字与 `._:-`，单内唯一）、
`region`（两位国家/地区码）、`query`（本地片名，1–160 字符）、
`locale`（片名检索主语言标签，默认 `en`）、`fallback_locale?`、
`subtitle?`（字幕轨语言过滤，如 `zh`）、`purpose?`（默认 `screening`）、
`start/end`（该站放映窗，`YYYY-MM-DD`，1–365 天）、`quality_floor?`。

## 端到端示例

```sh
python3 -m service --db state/tour.sqlite3 demo --scenario fixtures/tour.json
python3 -m service --db state/tour.sqlite3 actions
python3 -m service --db state/tour.sqlite3 get-tour --json '{"tour_id":"T-TOUR-1"}'
python3 -m service --db state/tour.sqlite3 verify-tour-credential \
  --json '{"receipt":"tour:T-TOUR-1:SH","on":"2027-04-11"}'
```

`fixtures/tour.json` 共 27 步，覆盖：双站本地片名命中与排序、首站确认前
撤权 + 新版发布后的全站重选、首站锁定后发布第三版不迁移、次站授权被撤后
同版补证、确认重试不重复发证、撤权后凭证停用与回读。

HTTP 等价调用：

```sh
curl -s -X POST localhost:8080/v1/actions/create-tour \
  -H 'Content-Type: application/json' \
  -d '{"tour_id":"T1","subtitle":"zh","stations":[...]}'
curl -s -X POST localhost:8080/v1/actions/select-tour -H 'Content-Type: application/json' -d '{"tour_id":"T1"}'
curl -s -X POST localhost:8080/v1/actions/confirm-station -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: confirm-sh-1' -d '{"tour_id":"T1","station_id":"SH"}'
curl -s -X POST localhost:8080/v1/actions/get-tour -H 'Content-Type: application/json' -d '{"tour_id":"T1"}'
```

## 状态机

```
draft ──select──▶ selected ──首站确认──▶ locked
  │                │  ▲                    │
  │                └──┘ 重选(失权/再次select)│  后续站确认 / 同版补证
  └─ 计划无可选版本 ─▶ blocked ──select──▶ selected
```

`locked` 为终态：钉选 `(asset, revision)` 不再随发布或重选改变；
已签发凭证的有效性只取决于其原始授权依据是否仍被当前有效版本覆盖。
