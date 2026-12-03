# 纪录片字幕授权操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `stage-caption` | revision |
| 2 | `add-titles` | accepted |
| 3 | `publish-caption` | state |
| 4 | `replace-aliases` | version |
| 5 | `search-captions` | status |
| 6 | `record-permission` | permission_version |
| 7 | `search-captions` | matched_assets, dictionary_versions |
| 8 | `search-captions` | status |
| 9 | `reserve-delivery` | issued, revision |
| 10 | `verify-delivery` | valid |
| 11 | `revoke-permission` | revoked |
| 12 | `verify-delivery` | valid, reason |
| 13 | `stage-caption` | revision |
| 14 | `publish-caption` | state |
| 15 | `record-permission` | permission_version |
| 16 | `search-captions` | matched_assets |
| 17 | `verify-delivery` | valid, reason |

巡映多站联选的端到端演示见 [`fixtures/tour.json`](../fixtures/tour.json)（27 步），
运行 `python3 -m service --db state/tour.sqlite3 demo --scenario fixtures/tour.json`，
动作与业务规则说明见 [巡映联选](TOUR.md)。该场景覆盖最差站相关度排序、首站确认前
失权全站重选、首站锁定后新版不迁移、缺授权同版补证、确认重试不重复发证与撤权停用。
