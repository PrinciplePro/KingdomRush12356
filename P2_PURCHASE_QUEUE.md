# P2 显式经济军令 · purchase_queue

**交接状态**　方案 B-轻的 P1 已验收并冻结。本文记录下一阶段的施工要求，P2 尚未实现。开工以用户在新会话中的授权为准。本文不授权替换快照、实机测试或 P3。

先读 [AGENTS.md](AGENTS.md) 和 [HANDOFF.md](HANDOFF.md#standing-orders)。按需查阅 [军令代码索引](CONTEXT_MAP.md#standing-orders)、[购买机制](CONTEXT_MAP.md#purchase-mechanics) 和 [原生写操作](CONTEXT_MAP.md#native-orders)。历史文档中的几何 P2-A、P2-B 与本阶段无关。

## 五步计划

1. 保护基线。先执行 `git status --short`，保留工作区，复制开工时全部快照，核对 P1 冻结行为。
2. 扩展 Schema。允许 P1、P2 单独或组合授权，严格校验 FIFO 购买项、预留金币、限价、上限与参数冲突。
3. 实现购买闭环。按队首动态核价，逐项复核后同停点连买，借用施工完成停点，清空队列后按剩余预算推进。
4. 完善 Lua 守卫和归因。原子恢复，复合险情优先，保留冷卡预查、严格回执、失败停机和黑匣子证据。
5. 完成离线验收。覆盖三代真实 LuaJIT、Python 与 MCP，跑全量测试，展示相对开工副本的完整快照 diff，停下等审批。

## 1. 保护基线

- 仅在 `D:\My Coding\KingdomRush12356` 做开发。第一条命令为 `git status --short`。保留所有已有改动，按开工现场复制 `tests/snapshots/` 全部文件并记录 SHA-256。使用系统临时目录中彼此独立的基准与候选目录。
- P1 在 `438e172` 已提交，验收基线为 226 项离线测试和 19 份快照，包含已批准的 `mcp_tools.json` 38 行新增。该提交用于追溯。P2 的 diff 由实际开工副本决定。
- 保留四工具 `observe`、`inspect`、`act`、`execute`，只扩展 `execute.standing_orders`。未传、`null` 或 `[]` 均走旧路径，工具返回、桥接调用及黑匣子格式保持一致。保留现有手动 `act` 权限与行为。
- 保留 P1 单独授权的语义、上限、原生 `releasing` 判定、同一封锁只点一轮、`MAX_RESUMES=8` 和严格 `UNSETTLED`。共享代码可为组合授权做必要适配。用户已接受 #66 的 1 tick 帧边界误差，无需追查。
- 所有 Python 脚本与测试只用 `.\.venv\Scripts\python.exe`。仅读取本机三代原生文件做离线验证，保持 `allow_wave_peek=False`。不得启动或连接实机、修改 Steam 或任何存档、改动外部沙盒的提示词、SOP、战报或其他数据。

## 2. 授权与参数

- 同一次调用支持仅 `tower_unblock`、仅 `purchase_queue` 或两者并用。两种类型分别校验，拒绝未知字段、非法类型、表达式和未授权命令。不要把仅 P1 需要的 `tower_blocked` 触发条件强加给仅 P2 的调用。
- 只允许显式指定的 `build_tower`、`upgrade_tower`（含付费地基 `tw_unblock`）和 `buy_tower_power`。由调用方给出目标和购买意图。禁止自动卖塔、改集结点、选塔、选升级路线、改买替代品或插入未声明的步骤。原生模板与技能名从实时菜单核实。
- 严格 FIFO。每次购买前必须实测 `gold >= price + reserve_gold`，队列的 `reserve_gold` 默认 0。若该步指定 `max_price`，另需 `price <= max_price`。金额非负，保留塔位字符串及前导零。给队列长度和单次调用的动作数设明确硬上限，组合授权也受限。
- 队列与手动 `gold_trigger` 同时出现须在写入前返回 `INVALID_PARAMS`，覆盖显式传 0 的情况。无队列时保留原有 `gold_trigger` 行为。所有军令只在本次 `execute()` 有效，任何返回、异常、切关、重开、结局、弹窗或断线均终止授权。
- 具体队列项字段名、数值上限和组合报告形状尚未定稿。建议用有类型区分的严格结构，每类军令至多一条，拒绝空购买队列与重复类型。实现时说明选择，并用 MCP 参数绑定和拒绝用例锁定。

## 3. FIFO、施工与推进

| 当前事实 | 要求 |
| --- | --- |
| 初次推进或恢复前 | 从新鲜原生状态核查队首身份、菜单、模板、锁状态、等级及价格。使用真实报价加预留金设置内部 `gold_threshold`。处理起始金币已够、相邻同价、价格变化与阈值重新武装，避免重复空停。 |
| 金币不足 | 若尚未下单，等待正确的阈值停点。不得跳到便宜的后项。若已下单收到 `INSUFFICIENT_GOLD`，按失败交还。 |
| 已到合法内部停点且足额 | 只下队首一单。严格验证回执并重新读状态，确认后才能出队。下一项仍满足全部条件时可在同停点连买。每项都复核风险、目标、价格、余额、动作与时间预算。 |
| 建塔后目标仍在施工 | `settled=true` 可仅代表已扣款且旧实体被替换。若队首目标为 `constructing` / `build_animation`，在恢复时内部启用 `build_complete`，让游戏带正常险情保护推进。不能用暂停微步或硬编码约 0.8 秒等完工。按原塔位复核新实体和菜单，避免其他塔完工误触发。施工中缺少有效报价时禁止猜价。 |
| 调用方显式要求 `build_complete` | 保留调用方原始 `pause_on` 和内部借用标记。显式完工停点必须交还，即使同刻资金达标。内部等待结束后撤掉借用开关，保留调用方设置。 |
| 地基受阻或已建塔封锁 | 受阻地基仅按明确授权的 `upgrade_tower` 和原生 `tw_unblock` 选项解锁。已建塔未获 P1 授权或不可点击时立即交还。已获双授权也要先满足 P1 守卫。已受理破封但仍 `blocked=true` 时禁止硬发升级或购买。 |
| 队列耗尽 | 清零内部金币阈值，撤销内部施工监听，保留调用方停点与仍有效的 P1，按原剩余时间推进。遇到风险、限额或预算耗尽时明示原因交还。 |

## 4. 暂停守卫、回执与证据

- Python 与 Lua 在每次自动写入和恢复前核验数字 Slot 3、同局纪元、真实暂停、当前 tick、原停点 tick、事件序号、界面、目标及授权范围。泛化 `matches_pause` / `pause_guard`，仅允许本次授权可处理的 `tower_blocked`、`gold_threshold`、内部 `build_complete`。旧桥接若不能保障新写入，安全交还。
- 对主因和全部 `other_pause_reasons` 做联合判断。出现任何未授权原因或险情，**该停点零自动点击、零购买、零恢复**。覆盖 `leak_danger`、`life_lost`、`tower_destroyed`、`hero_died`、`new_enemy_type`、`path_activated`、`next_wave_ready`、`wave_start` 等。写入期间新出现冲突时立即停止余下动作。明确双授权同刻命中的处理顺序并测试。
- 恢复时在 Lua 内校验后原子提交剩余 `max_run_seconds`、内部 `gold_threshold`、`build_complete` 和解除暂停。使用一次模拟截止时间和一次墙钟 watchdog，扣除结算消耗，禁止跨恢复重置。保留原生结算所需的有界微步。
- 每次自动 `buy_tower_power` 前保留 `tower_details=True, cards_only=True` 冷卡读取，确保记录器获得首级冷却证据。保留 `_first_cooldowns`、`first_cooldown_sec` 及现有诊断，避免提前消耗上层事件游标。
- 严格核对目标、`settled == True`、原生回执、实际扣款与预期价格、模板或技能等级。任何购买错误、未结算、不一致或丢失回执均立即停止，保留原错误和已完成项。包括 `INSUFFICIENT_GOLD`、`TOWER_LOCKED`、`UPGRADE_LOCKED`、`TOWER_BLOCKED`、`TOWER_DESTROYED`、`INVALID_TARGET`、`settled=false`、`RECEIPT_UNAVAILABLE`。绝不自动重发、跳项或恢复未知结果。区分原生返回码与观察到的毁塔事件。
- 自动操作和恢复写入黑匣子时保留 `source="standing_order"`、触发原因、tick、指令、回执及错误。返回摘要说明已执行项、未执行队首或剩余项、恢复次数、中止或交还原因。不得给普通 `act` 行新增军令归因。

## 5. 离线验收与快照审批

- **真实原生链路**　覆盖 KR1、KR2、KR3 的离线 LuaJIT，验证建塔 → 原生施工完成停点 → 同塔升级、实际存在的付费地基解锁、技能 0→1→2 与冷卡归因。区分实际协程、原生菜单和模拟驱动，注明未覆盖项。
- **队列和组合**　覆盖 P1 单独、P2 单独、双授权、连续购买与余额不足、限价、阈值复用、施工显式与内部停点、无关塔完工、队列清空后剩余推进、同刻封塔与购买、上限、跨恢复预算、下一次调用授权过期。
- **失败与兼容**　覆盖非法参数及 `gold_trigger` 冲突、主次停因互换的 `leak_danger` 零写入、切关与弹窗、锁塔、毁塔、封塔、扣款或等级不符、未结算、回执丢失不重发、Slot 1 和非数字 3 拦截、黑匣子归因、无军令零变化及 P1 全部回归。
- 先跑定向回归，再用 `KR_SNAPSHOT_OUT` 指向已创建的全新系统临时子目录，运行 `.\.venv\Scripts\python.exe -B -m unittest discover -s tests`。对照开工副本检查文件集和内容，含 `mcp_tools.json`，列出全部变化及**未截断的精确 diff**。测试输出可能截断，不能充当完整差异。
- 交付改动清单、重要设计选择、测试命令和结果、失败与跳过、快照差异及未验证风险。区分待审批的快照断言失败与功能失败。**到此停止，等待用户确认**。仅在明确批准后替换指定文件，清除临时变量并重跑全量。实机与 P3 另行授权。

## 新会话开工提示词

以下是供用户复制的消息模板。仅当用户在新会话中实际发送授权时生效。

```text
请在 D:\My Coding\KingdomRush12356 开工实施方案 B-轻的 P2 显式经济军令 purchase_queue。我已看过并批准 P2_PURCHASE_QUEUE.md 中的五步计划，请按原计划直接执行。
第一条命令用 git status --short。保留现有改动，先读 AGENTS.md、HANDOFF.md、P2_PURCHASE_QUEUE.md 和 CONTEXT_MAP.md 的 Standing orders、Purchase mechanics，再核对当前源码。
P1 tower_unblock 已验收，冻结其行为。保持四工具、无军令兼容、MAX_RESUMES=8 和严格 UNSETTLED。只做 P2 离线验收，不连接游戏，不进入 P3，不改 Steam、存档或沙盒提示词、SOP、战报。
所有 Python 脚本和测试使用 .\.venv\Scripts\python.exe。开工前保存全部工作区快照，用 KR_SNAPSHOT_OUT 在临时目录生成候选。交付改动清单、测试结果、完整快照 diff 和未验证项。未经我逐项批准，不得覆盖快照。
```
