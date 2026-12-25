# Music Follow 音乐跟人走 for Home Assistant

人在哪个房间，歌就自动跟到哪个房间：**歌曲、队列、播放进度一起接力**，原房间暂停，全屋始终只留一路音乐。

> 非官方 Home Assistant 自定义集成。依赖 [TrackFerry](https://github.com) 的音箱接管/交接能力与 Home Assistant 的人在传感器。
> 全程本地局域网通信，不经过任何云端中转。

---

## 效果

| 场景 | 行为 |
| --- | --- |
| 主卧听歌 → 走到北卧 | 北卧音箱在约 12~20 秒内从同一进度接着放，主卧自动暂停 |
| 北卧传感器 3~4 分钟才报「无人」 | 不等源房间报无人，由「目标房间新有人」驱动快路径，仍压在 1 分钟内 |
| 多个房间同时都在播 | 自动收敛到一路；换房间时只跟人所在那一路接力，其余全部暂停 |
| 音箱断线 / 推流失败 | 旁路记录每次掉线的起止时间和失败次数，长期保存，方便事后排查 |
| 小爱语音直接点播 | 不接管（只接力 `source_kind == trackferry` 的播放），避免误抢 |

## 工作原理

```mermaid
flowchart LR
  A[HA 人在传感器] --> B[music_follow 集成<br/>每 1 秒轮询]
  C[TrackFerry /api/ha/state] --> B
  B -->|判定换房间| D[GET /api/devices/src/handoff<br/>读队列 + 进度]
  D --> E[POST /api/devices/dst/handoff<br/>同进度接管]
  E --> F[POST /api/devices/src/handoff/pause<br/>暂停源 + 其他房间]
  G[TrackFerry /api/logs] --> H[OutageMonitor<br/>每 30 秒旁路扫描]
  H --> I[/config/music_follow/outages.jsonl]
```

两套认证互不混用：
- `/api/ha/*`（读音箱状态）使用 HA 集成的 Bearer Token，从 `trackferry` 集成的配置项中读取；
- `/api/login` + Cookie 会话（handoff / pause / control）使用 TrackFerry 管理密码。

---

## 前置条件

1. **Home Assistant**（建议 2024.11+，已在 2026.12 验证）。
2. **TrackFerry** 已部署并处于运行状态，支持音箱接管（takeover）与交接（handoff）。
3. HA 中已安装 **TrackFerry 集成**（用于提供 `/api/ha/state` 的 HA Token）。
4. 每个参与房间至少有一个 **人在传感器**（`binary_sensor`、中文/英文枚举 `sensor`、`input_boolean`、`device_tracker`/`person` 均可，详见下方「兼容的人在传感器」）。
5. 参与接力的音箱在 TrackFerry 里处于 `takeover` 模式（配置流程会自动标出「接管中 / 未接管」）。

---

## 兼容的人在传感器

集成不要求特定品牌，只要 HA 里能拿到「有人 / 无人」状态即可。判断使用**精确白名单**（不会把 `unoccupied` 误判成 `occupied`），常见类型开箱即用：

| 传感器类型 | 典型设备 / 接入方式 | 「有人」时的状态 |
| --- | --- | --- |
| `binary_sensor` | 绿米 FP2 / FP1、ESPHome 毫米波、Frigate、PIR、模板或分组 `binary_sensor` | `on` |
| 中文枚举 `sensor` | 米家 / 小米 Home 的领普、子擎、小米人在传感器 | `有人`（同时识别 `有人存在` `检测到有人` `检测到人` `有人活动` `有人在` `存在` `有目标` `有人员` `人员存在` `活动` `静止` `在位` `在家`） |
| 英文枚举 `sensor` | 涂鸦 / LocalTuya / 模板传感器 | `occupied` `occupancy` `presence` `present` `detected` `detection` `motion` `moving` `move` `static` `still` `active` `inside` `home` `person` `someone` `true` `yes` `1`（不区分大小写，首尾空格自动忽略） |
| `input_boolean` | 辅助开关 / 自动化虚拟有人 | `on` |
| `device_tracker` / `person` | 手机、手表、Wi-Fi 追踪 | `home` |

规则：

- 每个房间可绑定**多个**传感器实体（例如公卫干区 + 湿区），任一为有人即算房间有人；都无人则算无人。
- 以下状态一律算无人：`off`、`0`、`false`、`no`、`无人`、`空闲`、`unoccupied`、`no_presence`、`absent`、`clear`、`not_home`、`available`、`none` 等其它未列出的取值。
- 传感器报 `unknown` / `unavailable` / `未知` / `不可用` / `离线` 或实体暂时不存在时：**忽略该实体并保持原判定**；房间内全部实体都不可用时不会翻转有人/无人状态，避免传感器掉线触发假接力。有任一正常实体报无人、且没有实体报有人时，仍算无人。
- 配置时实体选择器不限 domain，HA 里能选到的实体都可绑定；若你的传感器输出特殊枚举或人数数值（> 0 表示有人），加一个 HA 模板 `binary_sensor` 转成 `on` / `off` 即可，无需改代码。

---

## 安装

### 方式一：HACS 自定义仓库（推荐）

1. HACS → 右上角「⋮」→ **自定义仓库**
2. 仓库地址填写：`https://github.com/michaelggr/ha-music-follow`
3. 类别选择 **集成（Integration）** → 添加
4. 在 HACS 集成页搜索 **Music Follow 音乐跟人走** → 下载
5. 重启 Home Assistant
6. 设置 → 设备与服务 → 添加集成 → 搜索 **Music Follow**

### 方式二：手动安装

把 `custom_components/music_follow/` 整个目录复制到 HA 配置目录下的 `custom_components/`，重启 HA，然后按上面的步骤添加集成。

### 关于 Home Assistant 官方集成商店

HA 官方集成商店只包含并入 Home Assistant Core 并经过官方审核的集成，第三方无法直接上架。
本集成提供 **HACS 自定义仓库** 安装渠道；若要进入 HACS 默认仓库，需另行向 HACS 提交申请并满足其质量与维护要求。

---

## 配置（全部在 HA 界面完成）

### 第 1 步：连接 TrackFerry

- **TrackFerry 地址**：例如 `http://192.168.1.10:18561`
- **TrackFerry 管理密码**：用于登录并自动扫描音箱

提交后会自动登录并扫描全部音箱，列出名称、硬件型号和接管状态。

### 第 2 步：选择音箱

- 勾选要参与接力的音箱（多选下拉）
- 若列表里没有某台音箱，可在「手动添加音箱 ID」里逗号分隔填入其 `device_id`

### 第 3 步：逐台绑定房间

对每台音箱设置：

| 字段 | 说明 |
| --- | --- |
| 房间标识 | 供服务调用，如 `主卧`、`zhu_wo` |
| 房间名称 | 日志里显示的名字 |
| 人在传感器实体 | 可多选，兼容多种传感器（见「兼容的人在传感器」）；任一为有人即算有人 |
| 有人稳定时长（秒） | 默认卧室/客厅 25、厨房 40、卫浴 60；防止路过误触发 |
| 传感器无人上报延迟（秒） | **关键**：某些米家人在传感器人走后 3~4 分钟才报无人，填实测延迟可回推实际离开时间；无延迟填 0 |
| 慢确认房间 | 厨房/卫生间勾选，快路径下用更长的稳定时长 |

### 第 4 步：全局节奏参数

默认参数已针对「1 分钟内接力 + 单流独占」调优，一般无需改动。安装后可在集成的 **配置** 里重新扫描音箱、增删房间、调整全部参数，保存后自动重载生效。

| 参数 | 默认值 | 作用 |
| --- | --- | --- |
| `enabled` | `true` | 启用自动接力 |
| `dry_run` | `false` | 试运行：只记日志不真切换 |
| `interval` | `1.0` | 主循环轮询间隔（秒） |
| `fast_enabled` | `true` | 快路径：由「目标房间新有人」驱动，不等源房间报无人 |
| `fast_dwell_default` | `12.0` | 快路径：目标有人稳定多久才接力（秒） |
| `fast_dwell_slow` | `15.0` | 快路径：慢确认房间的稳定时长（秒） |
| `fast_min_src_stay` | `20.0` | 快路径：源房间至少已有人多久（秒） |
| `fast_min_gap` | `5.0` | 快路径：目标有人时间须晚于源有人至少多久（秒） |
| `fast_max_target_age` | `90.0` | 快路径：目标有人超过多久不算「刚走过去」（秒） |
| `cooldown` | `12.0` | 接力后冷却，防抖/防来回抢（秒） |
| `multi_play_grace` | `4.0` | 多路同时播放持续多久后收敛为一路（秒） |
| `src_min_empty` | `5.0` | 稳妥路径：源房间报无人至少多久（秒） |
| `target_window` | `90.0` | 稳妥路径：目标有人时间的容忍窗口（秒） |
| `max_target_age` | `150.0` | 稳妥路径：目标有人超过多久不算刚走过去（秒） |

> 管理密码保存在 HA 的 config entry 中（`.storage/core.config_entries`），请妥善保护 HA 配置目录权限。

---

## 服务

在「开发者工具 → 操作」中调用：

| 服务 | 说明 |
| --- | --- |
| `music_follow.status` | 返回版本、配置来源、各房间有人状态/时长、冷却、最近事件 |
| `music_follow.scan_speakers` | 重新扫描 TrackFerry 音箱，返回 ID / 名称 / 接管状态 |
| `music_follow.handoff` | 手动接力：`source`、`target` 填房间标识，可选 `dry_run` |
| `music_follow.outages` | 查看音箱掉线档案汇总与最近明细 |
| `music_follow.enable` / `disable` | 启停自动接力 |
| `music_follow.set_dry_run` | 切换试运行模式 |
| `music_follow.reset` | 清空冷却与待补发的暂停 |

---

## 音箱掉线档案

`OutageMonitor` 每 30 秒旁路读取 TrackFerry `/api/logs`，把「读不到状态 / 小米没有送达 / 没有送达 / 连不上小米服务器 / play status unreadable」按音箱合并成 `start` / `end` 事件，追加写入：

```
/config/music_follow/outages.jsonl
```

- 只追加、不覆盖，重启 HA 会回放已有记录避免重复
- 断线时长按**首末失败跨度**计算，不把检测延迟算进去
- 距最后一次失败超过 90 秒无新失败即判恢复，恢复时间标记为「推断」
- 调用 `music_follow.outages` 查看每个音箱的断线次数、累计秒数、失败次数与最近明细

---

## 常见问题

**Q：走了好几秒还没接力？**
先看 `music_follow.status` 的最新事件。默认目标房间有人稳定 12 秒（厨卫 15 秒）后触发，加上读取队列和网络开销，通常在 20 秒内完成。把 `fast_dwell_default` 调小可更快，但路过误触发概率会上升。

**Q：为什么某个房间传感器一直报有人，音乐却不跟进？**
`fast_max_target_age` 默认 90 秒：目标房间「有人」超过 90 秒就不算「刚走过去」，避免本来就在里面的人把音乐抢走。

**Q：为什么小爱语音点播的歌不会跟着走？**
只接力 `source_kind == "trackferry"` 的播放。小爱直接点播或 TrackFerry 识别为 `unknown` 的播放按设计静默跳过。先用 TrackFerry 把歌推到音箱，再走动即可。

**Q：日志里写了「已接力」，但目标音箱没出声？**
查 `music_follow.outages` 与 `music_follow.status` 的 `last_error`。如果目标音箱离线或 TrackFerry 推送到小米失败（`小米没有送达`），集成会保留源音箱继续放、并把这次失败记入掉线档案，不会把音乐切断。

**Q：旧版 `configuration.yaml` 写法还能用吗？**
仅当 HA 中**没有** `music_follow` 的 UI 配置入口时兼容；一旦通过 UI 添加集成，YAML 段会被自动忽略，避免双实例。

---

## 版本

- `1.1.0`：UI 配置流程 / 选项流程、自动扫描音箱、手动填音箱 ID、全部参数可视化、独立 `scan_speakers` 服务、YAML 平滑迁移
- `1.0.0`：快路径（1 分钟内接力）、单流独占、多路收敛、掉线长期档案

## 许可

MIT © 2026 michaelggr
