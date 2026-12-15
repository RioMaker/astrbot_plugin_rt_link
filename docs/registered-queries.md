# RTLink 谱面查询管理

使用 AstrBot 的 Dashboard 管理员账号，从侧栏打开 **RTLink**，在顶部切换 **查询管理** 和 **查询调试**。查询管理可以建草稿、改定义、启用、停用、软删除与恢复，并查看每一版的参数、状态和来源。恢复后的定义处于停用状态。人工编辑 AI 草稿会创建人工修订版本，原始来源仍是 AI。注册库保存于插件持久化目录的 `registered_queries.sqlite3`。

调试页载入登记的示例参数，可试跑已启用、停用、草稿或临时粘贴的未保存定义。每次运行显示排序后的实际结果、完整 JSON、定义版本、谱面库 buildId 和耗时。调试只读本地公共谱面库，不触发成绩同步、模型调用或群发送。

## 内置查询

| 查询 ID | 示例参数 | 按什么匹配 |
| --- | --- | --- |
| `find_configuration` | `{"pattern":"11121211","bpm":180}` | 连续击打的有序配色、拍间距；提供 BPM 或时间可靠的参考小节时，每个真实间隔还需满足 3%（最低 2 毫秒）误差 |
| `similar_configuration` | `{"pattern":"11121211","bpm":180}` | 逐位换色、拍间距与真实间隔的加权距离；不插入或删除击打 |
| `near_difficulty` | `{"song_name":"天竺2000","level":"鬼"}` | 两首谱面实际路线的时长、击打数、平均和峰值密度、间隔、连续击打与换色等加权距离 |

- 配色用 `1/3/d` 表示咚，`2/4/k` 表示咔，`G/b` 表示双色。显式配色支持 4–24 击，缺省间距是四分拍的 `1/4`（十六分音符）。非均匀节奏填写 `gaps`，例如 `["1/4","1/2","1/4"]`。
- 也可通过 `{"song_name":"天竺2000","level":"鬼","start_measure":30,"notes":8}` 选取参考配置。`start_tap` 可指定起始小节里的击打序号。配置可以跨小节，黄条和气球不计为击打。时间以 `#START` 起算。
- 同名谱面通过候选的 `chartKey` 与 `buildId` 消歧，再填入 `song_name` 与 `build_id`。`level` 与 `route` 选择参考身份，`match_level` 筛选结果。等价的回退路线只列一次，明确选用的回退参考仍显示来源。时间轴不可靠时不比较真实击速。
- 结果中的 `ESE-only` 表示谱面尚未与游戏目录核对。映射仅指当前 RTLink 曲库；目前没有分地区的实装查询接口。近似难度是公开谱面指标的距离，无法据此推断玩家掉点或过关能力。

定义用 JSON 声明 1–3 个有序步骤。每个步骤包括 `action`、`inputs`（允许调用者填写的参数名）与 `fixed`（管理员固定的参数值）。页面提供动作模板和参数说明。所有步骤与示例须通过同一白名单校验。过期 buildId、账号选择、非白名单动作和参数会被拒绝。

## 群 AI

群会话现有 AstrBot 人格、插件或工具权限允许时，AI 可使用 `query_rtlink_registered`，默认每条消息一次。查询结果由插件直接发送，成功后以 AstrBot 终止式工具结果结束模型循环。旧 `/rtlink` 指令与既有 AI 工具仍按原方式使用。AstrBot v4.29.4 默认的完整工具模式在选择工具时请求一次主模型。要保持单次主模型请求，请使用当前群配置的 `agent_runner.config.misc.tool_schema_mode = full`。在 `skills_like` 下宿主会先再请求一次以补全参数；该请求发生在插件执行前，空回复还可能触发宿主重试。模型服务的重试、其他插件或外部 Agent 的请求另计。

同一模型回复列出多个工具时，AstrBot 4.29.4 会继续执行同批的其他工具。默认一次限额覆盖本插件的登记查询与草稿；若群组要求整条回复最多一条消息，请只为该人格开放 `query_rtlink_registered`，关闭宿主的工具使用状态与工具结果展示（`provider_settings.show_tool_use_status`、`show_tool_call_result`），并保留默认一次限额。普通查询无需给人格开放旧账号查询工具。误投到旧 `query_rtlink` 的内置登记动作或本次目录里的自定义 ID 会在进入账号服务前结束，改用正确入口须由用户发起新一轮查询。

`registered_query_drafts_enabled` 默认关闭。开启后还需设置 `registered_query_draft_provider` 为与当前群 AI 不同的 AstrBot 聊天模型配置 ID。群 AI 只提交结构化的组合动作或固定筛选需求；独立模型返回经校验、限频和去重的草稿。每小时最多 6 次生成申请，待审 AI 草稿上限 20 个，限额与去重记录存于本地注册库。不同配置 ID 是否共享服务商额度取决于管理员的账户设置。管理员可以在管理页查看和启用。普通空结果、索引缺失和临时失败不生成草稿。

## 安装有序配置索引

从 v0.23.23 起，插件内置的公共谱面库已包含三种查询需要的索引。默认开启自动安装，升级后会在后台校验并切换版本，保留旧库。调试页最多等待正在进行的安装 2 秒。管理员可用 `/rtlink library` 确认安装状态为 `ready` 且 `library.configurationIndexVersion` 为 `1`，再运行「近似难度曲」的默认示例。

如果旧库返回 `index_required`，请先检查安装状态、配额和镜像文件。关闭自动安装时，管理员仍可用 `/rtlink library retry` 安装当前发布包。使用自定义谱面库且需要保留该库时，可按下文离线重建。

## 从本地谱面库重建索引

先确认本地已有完整 `chart_library` 目录，停止 AstrBot 后从更新后的插件目录执行以下命令。

```bash
python scripts/rebuild_configuration_index.py --library /path/to/astrbot/data/plugin_data/astrbot_plugin_rt_link/chart_library
```

脚本从该版本自己的原始 TJA 归档构建，核对归档和每张谱面的来源、难度、路线及击打计数，再原子切换到新 buildId。旧版保留，可修改 `current.json` 中的 buildId 回退。已生成当前索引时再次执行会直接显示当前 buildId。若要长期使用其他版本的自建库，请关闭自动安装。显式配置下载镜像或执行 `/rtlink library retry` 仍按固定发布包逻辑运行。维护完整上游数据的本地环境也可用 `scripts/build_chart_library.py` 生成包含索引的新版本。

## 离线验收

```bash
python -m pytest test -q --ignore=test/test_commands.py
node test/verify_registered_query_pages.cjs
python test/verify_registered_runner.py --library /path/to/indexed/chart_library
```

页面用例需要 Playwright、Chromium 和可运行 pytest 的 Python 环境，可设置 `RTLINK_PYTHON` 和 `RTLINK_CHROMIUM`。runner 用例需要安装 AstrBot 4.29.4，使用真实 runner 和工具执行器、模拟模型和发送适配器。仓库的 `test/test_commands.py` 是需要真实菌菌凭据的手动脚本。
