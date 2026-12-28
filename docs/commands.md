# RTLink 指令与 AI 查询

QQ 指令以 `/rtlink` 开头，查看勋章也可以直接发送 `/勋章`。发送 `/rtlink help` 可查看带绑定截图的普通用户帮助。管理员操作、AI 工具和复杂检索参数也在本文列出。

---

## 普通用户指令

| 指令 | 说明 | 示例 |
| --- | --- | --- |
| `/rtlink` | 强制同步当前来源，成功后生成个人画像。缺少可评级的成绩时提示当前状态 | `/rtlink` |
| `/rtlink bind <apikey> <player_id> [server]` | 在 QQ 私聊绑定菌菌并选为当前来源。`server` 可选 `cn` / `jp` / `custom`，省略时读取插件配置，默认 `cn` | `/rtlink bind tk_xxx 30053354 cn` |
| `/rtlink bind sakura <token>` | 在 QQ 私聊绑定 Sakura 并选为当前来源。接口识别玩家 ID | `/rtlink bind sakura <48 位 Token>` |
| `/rtlink source [kinoko\|sakura]` | 查看或切换当前来源，成绩、缓存和历史独立保存 | `/rtlink source sakura` |
| `/rtlink unbind` | 解绑当前来源，保留历史与其他来源绑定 | `/rtlink unbind` |
| `/勋章 [页码或名称]` 或 `/rtlink 勋章 [页码或名称]` | 查看自己的勋章墙，每页最多 16 枚，最近获得的排在前面。每枚显示编号和北京时间的获得日期。群聊和私聊均可按名称查详情 | `/勋章`、`/rtlink 勋章 2`、`/勋章 初次连结` |
| `/勋章 #播放编号` 或 `/rtlink 勋章 #播放编号` | 在群聊或私聊播放管理员已配置的勋章 GIF。播放编号对应勋章种类，仅持有人可播放 | `/勋章 #1` |
| `/rtlink score <曲名或ID>` | 查鬼和里魔王的单曲成绩，支持难度前缀、曲名别名和精确曲目 ID。已游玩但未参与评级时会注明原因或状态 | `/rtlink score 鬼夏祭`、`/rtlink score 1502` |
| `/rtlink dan [年份] [区域] [段位] [曲名]` | 查段位道场课题曲、普通/金合格条件、开放时间与来源（覆盖 2022–2026 日版/国际版，以及国服 2023/2024/2025，以及 2026 五级～十段）。参数顺序不限，均可省略：只给曲名时反查该曲出现过的段位；只给年份+段位时列出完整三曲。曲名支持别名，也可写「鬼 天竺2000」限定难度 | `/rtlink dan 2026 十段`、`/rtlink dan 十段 国服`、`/rtlink dan 六天` |
| `/rtlink 段位 …` | 上一条的中文写法 | `/rtlink 段位 2026 达人` |
| `/rtlink rating` | 生成完整实力画像图片（Rating 环 + 七维能力 + 强弱项 + 表现证据 + 冷门配置观察） | `/rtlink rating` |
| `/rtlink update` | 强制同步当前来源，返回综合 Rating、各档评价和皇冠数量及本次成绩变化的汇总图。评分输入有变化时记录快照 | `/rtlink update` |
| `/rtlink profile` | 查看个人画像，包括 Rating 环、评价和皇冠统计、配置概览、BEST 20 与最多 8 首提升建议。优先使用有效缓存 | `/rtlink profile` |
| `/rtlink progress` | 全部 18 种配置 × 7 个 BPM 档的当前评分/理论满分、样本与同版本历史 | `/rtlink progress` |
| `/rtlink 进步榜 [日期]` | 查看本群默认 RT 进步榜（初始月榜），支持 `RT 进步榜` 和 `RT进步榜` | `/rtlink 进步榜 2026-11-15` |
| `/rtlink 进步日榜 [年-月-日]` | 指定日期的日榜，默认今天，也可只填本月几号 | `/rtlink 进步日榜 2026-11-15` |
| `/rtlink 进步周榜 [年-月-日]` | 指定日期所在的自然周，周一开始，默认本周 | `/rtlink 进步周榜 11-15` |
| `/rtlink 进步月榜 [年-月]` | 指定月份的月榜，默认本月，也可只填今年几月 | `/rtlink 进步月榜 2026-11` |
| `/rtlink weakness` | 生成节奏型弱项图片：核心弱项排行、冷门配置观察、练习路径与参考谱面 | `/rtlink weakness` |
| `/rtlink improve [评价] [难度]` / `/rtlink 提升 …` | 按分区查看升评价的判定和连打路线。省略评价时尝试常见评价的上一档，省略难度时同时查看鬼和里魔王 | `/rtlink improve 金雅`、`/rtlink 提升 紫雅 鬼` |
| `/rtlink <评价> [难度]` | 上一条的简写，可以省略 `improve`。参数顺序不限；纯数字按「先评价、后难度」解析（`/rtlink 5 5` = 评价金雅 + 里谱面） | `/rtlink 金雅`、`/rtlink 紫雅 鬼`、`/rtlink 极 里` |
| `/rtlink library` | 查看公共谱面分析库与安装状态 | `/rtlink library` |
| `/rtlink alias <曲名或ID> <别名>` | 申请歌曲别名并提交审核。含空格的曲名可用引号包起来，别名允许空格 | `/rtlink alias 夏祭り 夏祭`、`/rtlink alias "Tokyo Shandy Rendezvous" 东京香迪` |
| `/rtlink help` / `/rtlink 帮助` | 返回包含绑定实图、指令、评级和安全说明的完整帮助长图 | `/rtlink 帮助` |
| `/rtlink about` | 查看插件信息 | `/rtlink about` |

## 管理员指令

| 指令 | 说明 | 示例 |
| --- | --- | --- |
| `/rtlink aliaslist` | 查看待审批别名清单 | `/rtlink aliaslist` |
| `/rtlink aliasapprove all\|<编号...>` | 批量通过别名审批 | `/rtlink aliasapprove all` 或 `/rtlink aliasapprove 1 2` |
| `/rtlink list` | 查看全部绑定 | `/rtlink list` |
| `/rtlink storage` | 查看存储用量（含回收空页提示） | `/rtlink storage` |
| `/rtlink cleanup` | 回收数据库空页（VACUUM） | `/rtlink cleanup` |
| `/rtlink library retry` | 手动重试安装或修复公共谱面分析库 | `/rtlink library retry` |

---

## LLM 工具（模型可自动调用）

v0.22.0 的五个玩家查询入口（除公共 `query_dan_course` 外）均支持 `target="caller" | "bot"`：默认查询当前发言者；`bot` 查询管理页设置的可可子独立账号。用户说「我的」用 `caller`，说「你的/可可子的」用 `bot`；比较双方分两次调用。不能传入任意用户 ID。操作与返回对象说明见 [账号管理](account-management.md)。

主 AI 直接收取查询结果。升级自 v0.21.1 或更早版本后，可重载插件或开启新会话，使用 `query_rtlink(queries=…)` 刷新旧的 `question` 用法。

`query_dan_course` 只读公共课题目录，不能用它判断个人成绩是否同步。查询个人判定应使用 `query_song_brief` / `query_taiko_score`，评估课题曲条件使用 `evaluate_player_dan`。当前未接入实际段位参战次数和逐次过段历史，三首单曲最佳记录也不能代替这些记录。

| 工具名 | 作用 | 参数 |
| --- | --- | --- |
| `query_rtlink` | 首选统一只读查询，一次组合玩家统计、多曲对比、检索、历史、谱面和段位等最多 24 项 | `queries`（对象数组）、`export`（可选布尔值）、`target` |
| `get_player_overview` | 玩家 Rating、能力摘要、主要弱项及少量成绩证据 | `target` |
| `recommend_practice` | 一次给出必要玩家背景及 5 首练习曲、依据和目标 | `goal`、`level`、`target_rank`、`scope`、`target` |
| `query_song_brief` | 单首歌曲的鬼/里成绩、定数、音符和主要配置摘要；发言者未绑定也可看公共资料 | `song_name`（必填）、`level`（可选）、`target` |
| `query_dan_course` | 按曲名、别名或 ID 反查各届段位，或查询课题曲与合格条件；无需绑定 | `song_name`、`song_no`、`year`、`region`、`rank`（均可选） |
| `evaluate_player_dan` | 用玩家三首课题曲的最佳记录核对可计算的合格条件 | `year`、`rank`、`region`、`target` |

原有命令保留，其余旧查询名通过 `query_rtlink` 使用；推荐可直接调用 `recommend_practice`，无需先查概览或逐曲补查。每条消息默认最多执行 2 次不同查询，可在 AstrBot 插件配置中调整 `ai_query_limit_per_message`，设为 `0` 时停用 AI 查询。整个批次计一次，重复查询提示复用材料，新消息重新计数。原五个入口每次最多返回 2500 字符。统一入口最多返回 32000 字符，大结果自动发送完整 JSON 附件并为各项保留摘要；`export=true` 可主动导出。预算只限制本插件的查询工作，不限制其他插件或整个 Agent 的模型轮次。

### 群 AI 直接发榜

在当前 QQ 群单独调用 `show_rtlink_leaderboard(period="week", date="2026-11-15")`，即可发出该日期所在周的 RT 进步榜。可选的 `period` 用 `day`、`week` 或 `month`，留空沿用默认榜单。`date` 按北京时间填写，日榜和周榜用 `YYYY-MM-DD`，月榜用 `YYYY-MM`，留空查询本期。

此工具与上表共用每条消息的查询次数，同一次调用的多页榜图只计一次。插件直接发图后结束本轮，不向模型返回成员和排名数据。工具不接受群号、账号或定时设置，也不触发成绩同步。

### 统一只读查询清单

`queries` 是原生对象数组，每项为 `{"tool":"下表名称","args":{参数}}`，`args` 可省略。共接入 20 个已有只读查询及 2 个状态查询；同类查询可重复出现以对比多首歌、多个难度、年份或分页范围。批内相同参数的查询复用首项结果，返回 `same_as` 指向其一基索引。

| 子查询名 | 内容 | 参数 |
| --- | --- | --- |
| `get_player_overview` | 玩家概览、主要弱项和证据 | 无 |
| `get_player_rating` | Rating、七维能力、覆盖谱面 | 无 |
| `get_player_profile` | 强弱项、全连/全良与七维能力 | 无 |
| `get_rhythm_weakness` | 常见节奏弱项及冷门配置观察 | 无 |
| `get_difficulty_stats` | 谱面数、全连率、均值与最高定数 | `level` 可选 |
| `get_rank_distribution` | 评价档数量与代表曲 | `level` 可选 |
| `get_genre_strength` | 曲风分区统计 | 无 |
| `get_accuracy_summary` | 平均精度、区间、最好/最差曲目 | `level` 可选 |
| `query_taiko_score` | 单曲成绩与 Rating | `song_name` 必填，`level` 可选 |
| `query_song_brief` | 单曲成绩和公共谱面摘要 | `song_name` 必填，`level` 可选 |
| `get_song_full` | 单曲鬼/里完整能力 | `song_name` 必填 |
| `search_scores` | 组合筛选、排序、门槛和补分路线 | 见下文自定义检索参数；`level` 支持 `4,5` |
| `get_recent_scores` | 最近更新的最佳成绩（非逐局游玩流水），最多 10 项 | `days` 可选，1–3650，默认 1 |
| `get_growth_trend` | 已存单曲历史成绩变化 | `song_name` 可选，默认 Rating 最高曲目 |
| `get_improvement_candidates` | 接近全连/全良的候选 | `level` 可选 |
| `find_rank_improvements` | 分区升评价候选与完整补分路线 | `target_rank`、`level` 可选 |
| `recommend_practice` | 5 首练习推荐及背景/依据 | `goal`、`level`、`target_rank`、`scope` 可选 |
| `get_chart_analysis` | TJA 整曲、指定小节或特征 | `song_name` 必填；`level`、`route`、`detail`、`start_measure`、`end_measure`、`limit`、`offset` 可选 |
| `query_dan_course` | 段位曲目、条件、歌曲反查 | `year`、`region`、`rank`、`song_name`、`song_no` 可选 |
| `evaluate_player_dan` | 用课题最佳成绩核对段位条件 | `year`、`rank` 必填，`region` 可选 |
| `get_library_status` | 公共谱面库和安装状态 | 无 |
| `get_source_status` | 当前数据源、绑定状态和服务器 | 无 |

以上子查询在统一入口内均开启；原来关闭的独立工具名不额外注册。`set_song_alias` 和 `generate_rating_image` 不属于只读查询，未接入统一入口。

玩家查询固定使用批次开始时的来源，并按缓存规则复用一份分析结果。每项独立返回状态。`completed` 表示方法已执行，具体成绩、缺失原因和谱面状态见 `data`。`complete` 表示文本是否保留本次查询返回的全部材料。发言者或可可子的当前来源未绑定时，公共段位、谱面、库状态和来源状态仍可查询，单曲摘要会标注成绩缺失的原因。

谱面 `detail` 支持 `summary`、`segments`、`features`，`route` 支持 N/E/M/single。`segments` 可指定小节范围，`limit` 上限 20；检索 `limit` 上限 200。附件保留本次 `limit/offset` 范围，不会自动抓取剩余分页；若 `nextOffset` 非空，可在第二次调用中补查。附件保存在插件数据目录 `query_exports/`；部分消息平台可能不支持文件发送，失败时会返回 `attachment.status=failed`，不能声称附件已送达。

例如同时查询玩家分布、精度、两首歌和歌曲所属段位，只需一次调用：

```json
{
  "queries": [
    {"tool": "get_rank_distribution"},
    {"tool": "get_accuracy_summary", "args": {"level": "鬼"}},
    {"tool": "get_song_full", "args": {"song_name": "夏祭"}},
    {"tool": "query_song_brief", "args": {"song_name": "六天"}},
    {"tool": "query_dan_course", "args": {"song_name": "六天"}}
  ]
}
```

查询零不可的指定定数区间歌曲，同时取得近期成绩和指定小节：

```json
{
  "queries": [
    {"tool": "search_scores", "args": {"ng_max": 0, "constant_min": 10.5, "constant_max": 10.7, "sort": "accuracy", "limit": 50}},
    {"tool": "get_recent_scores", "args": {"days": 7}},
    {"tool": "get_chart_analysis", "args": {"song_name": "夏祭", "level": "鬼", "detail": "segments", "start_measure": 50, "end_measure": 70, "limit": 20}},
    {"tool": "get_chart_analysis", "args": {"song_name": "夏祭", "level": "鬼", "detail": "segments", "start_measure": 50, "end_measure": 70, "offset": 20, "limit": 20}}
  ],
  "export": true
}
```

询问「六天属于哪个段位」时，调用 `query_dan_course(song_name="六天")` 即可，结果按年份和区域列出段位及曲序；可附加 `year`、`region` 缩小范围。判断玩家过段能力使用 `evaluate_player_dan`。

`recommend_practice` 参数：

- `goal`：`general`（默认综合练习）、`weakness`（补节奏弱项）、`accuracy`（精度）、`full_combo`（全连）、`score_rank`（提升评价）、`explore`（探索未玩曲）。
- `level`：鬼/4 或里/5；省略看鬼/里。其他难度或无效值明确报错，不悄悄放宽。
- `target_rank`：仅 `score_rank` 支持；白粹、铜粹、银粹、金雅、粉雅、紫雅、极或 2–8。省略取所选难度常见评价的上一档，已经是极时仍取极。
- `scope`：`played`、`unplayed`、`all`；省略默认 `played`，`explore` 默认 `unplayed`。精度、全连、升评价仅支持 `played`；`explore` 仅支持 `unplayed`。

候选固定最多 5 首不同歌曲，同一首鬼/里只保留排序更靠前的一个难度，无条数和翻页参数。依据不足时返回较少候选并说明。未玩曲需匹配公共配置并附已玩参考，已玩但未评级的曲目不会误报为未玩；不推测精度或过关概率。评价推荐保留实测/估算门槛、连打资料不足及不可行路线提示。单曲摘要不提供原始特征或逐小节查询；同名歌曲无法唯一定位时先由用户明确 ID。

---

## 难度别名与组合名

| 难度 | 别名（数字/中文/英文） |
| --- | --- |
| 鬼（魔王） | `4` / `鬼` / `魔王` / `oni` / `mania` |
| 里鬼（里魔王） | `5` / `里` / `里鬼` / `里魔王` / `ura` |
| 松（困难） | `3` / `松` / `困难` / `hard` |
| 竹（一般） | `2` / `竹` / `一般` / `普通` / `normal` |
| 梅（简单） | `1` / `梅` / `简单` / `easy` |

- 组合名：查询时可写 `鬼夏祭`、`里夏祭`（难度前缀 + 曲名）。
- 曲名支持**别名**：国服名、日文名、罗马字（ESE 谱面）与人工整理的简称/黑话，
  例如 `六天`（第六天魔王）、`北埼玉`、`罗特`、`顿卡马`、`天狗囃子`。
  匹配规则与维护方式见 [song-aliases.md](song-aliases.md)。
- 仅鬼/里（4/5）参与评级，1–3 难度查询会提示「不在评级范围内」。
- 节奏配置按内置谱面库覆盖率分组；覆盖率低于 3% 的冷门配置不进入核心弱项排行，仅单列观察。
- 成功同步且评分输入变化时才写历史；查看图片或文本不会重复追加。新版配置历史按绑定玩家、服务器、数据源、算法和资源哈希隔离，不混用旧 BPM 档。`/rtlink progress` 显示最近 90 次有效同步，少于两次时提示等待更多记录。
- BPM 档：超慢速 `[0,110)`、慢速 `[110,140)`、常规 `[140,180)`、高速 `[180,220)`、超高速 `[220,280)`、急速 `[280,330]`、激光级 `>330`。分母为全曲库全良按相同配置算法计算的理论满分；无配置或计分样本不足显示 `—`。
- 配置表按当前评分 / 配置理论满分配色。BEST 20 分列单谱 Rating、固定 AI 定数与精度；表现配色按当前 Rating / 全良 Rating 上限沿用 50/60/70/80/90/95/100% 门槛，定数单独展示。评价图标仍取真实 `bestScoreRank`；全良皇冠产生淡彩虹边框，精度实际达到 100% 时精度文字才用彩虹色。同步升降只追踪最高分与玩家 Rating。

---

## 检索子查询 `search_scores` 参数表（通过 `query_rtlink` 使用）

将筛选条件放在 `query_rtlink` 的 `search_scores` 子项中，多项条件同时生效。

### 匹配

| 参数 | 说明 |
| --- | --- |
| `query` | 关键词。可加难度前缀（`鬼夏祭`），可按 `match_mode` 分词 |
| `match_mode` | `contains`（包含，默认）/ `exact`（精确相等）/ `regex`（正则）/ `all`（空格分词全部命中）/ `any`（任一分词命中） |
| `match_fields` | `any`（曲名 + 日文名 + 分区 + 别名，默认）/ `title` / `titleJa` / `genre` / `alias` |
| `scope` | `played`（已有成绩并已评级，默认）/ `unrated`（打过但未参与评级）/ `unplayed`（没打过）/ `all`（全部谱面） |

### 筛选

| 参数 | 说明 |
| --- | --- |
| `level` | `4` / `鬼` / `魔王`、`5` / `里` / `里魔王`；多个用逗号或斜杠。省略或传 `0` 查询鬼和里魔王 |
| `genre` | 曲风分区关键词（`ナムコ`、`アニメ`、`J-POP`…） |
| `song_no` | 精确曲目 ID |
| `constant_min` / `constant_max` | 定数范围 |
| `rating_min` / `rating_max` | 单谱 Rating 范围 |
| `accuracy_min` / `accuracy_max` | 精度范围，可写 `0~1` 或 `0~100` |
| `score_min` / `score_max` | 分数范围 |
| `notes_min` / `notes_max` | 音符数范围 |
| `rank_min` / `rank_max` | 评价等级 1–8（1 无 / 2 白粹 / 3 铜粹 / 4 银粹 / 5 金雅 / 6 粉雅 / 7 紫雅 / 8 极） |
| `ok_min` / `ok_max` | 「可」数量范围；`ok_max=0` = 零「可」 |
| `ng_min` / `ng_max` | 「不可」数量范围；`ng_max=0` = 零「不可」 |
| `combo` | `full`（已全连）/ `no-fc`（未全连）/ `dondaful`（已全良）/ `no-miss`（零不可）/ `miss`（有不可） |
| `target_rank` | 目标评价；填了会给每条结果附上门槛、缺口、判定路线（转几个「可」「不可」，是否必须全良）与连打路线（还差几打 / 总打数 / 秒速 / 是否打得出来；无黄条会明确标注） |
| `reached` | `no`（未达成）/ `yes`（已达成）/ `all`（任意状态）。按达成状态筛选时需填写 `target_rank` |
| `gap_max` | 距 `target_rank` 的最大分数缺口。单独填写时默认查询未达成项 |

### 输出

| 参数 | 说明 |
| --- | --- |
| `sort` | `rating`（默认）/ `score` / `accuracy` / `constant` / `notes` / `gap` / `rank` / `updated` / `title` / `id`，也接受中文（如 `精度`）。按 `gap` 排序时需填写 `target_rank` |
| `order` | `desc`（默认）/ `asc` |
| `detail` | `brief`（默认，一行）/ `full`（附良/可/不可/连打/全连/全良与更新时间） |
| `limit` | 返回条数，默认 20，上限 200 |
| `offset` | 翻页偏移 |

**「不限」的写法**：下限用 `0`，上限用 `-1` 或直接省略；定数／Rating／精度／分数／音符数的上限传 `0` 也按「不限」处理。
`ok_max` / `ng_max` / `gap_max` 的 `0` 是有效条件，不会被忽略。

**示例**

```
query=夏, match_mode=all, level=里                        → 里谱面里含「夏」的曲目
ng_max=0, sort=accuracy, order=asc                        → 零不可里精度最低的
constant_min=10.5, constant_max=10.7, sort=accuracy       → 该定数段最需要提精度的
target_rank=紫雅, gap_max=3000, sort=gap, order=asc        → 差一点就能升到紫雅的
scope=unplayed, genre=ナムコ, sort=notes                   → 没打过的 Namco 曲，按音符数排
query=2000$, match_mode=regex                             → 曲名以 2000 结尾
```
