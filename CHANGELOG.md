# 变更与调查记录

按时间倒序。重点记录**做过什么判断、依据是什么**，避免以后重复踩坑。

---

## 2026-12-05 · 仓库重构

### 结构调整

把 5 个历史脚本合并成单一入口 `build.py`，删除全部已废弃产物：

| 删除 | 原因 |
|---|---|
| `scripts/flatten.py` | v1，仅跟随 302 输出解析后地址 |
| `scripts/flatten2.py` | v2，被 v3 取代 |
| `scripts/flatten3.py` | 内容并入 `build.py` |
| `scripts/dedup_orig.py` | 去重逻辑并入 `build.py` |
| `scripts/gen_multi.py` | 为 mytv-android 生成多线路 m3u，该方案已废弃 |
| `live_multi.m3u` | 同上，仅 mytv-android 用 |
| `lines.json` | 内部调试产物，无对外价值 |
| `football_alive.json` | 被 `football_extra.json` 取代 |

### 修正

- **m3u 头不再写 `x-tvg-url`**。该 EPG 在移动宽带电视上连不通，Kodi 会重试 3 次 × 32 秒，
  把启动时间从 13 秒拖到 108 秒。节目单改用 Kodi 内置源。
- **workflow 移除 `on.schedule`**。已证伪（见下），保留会误导。
- 单次构建从 17 分钟降到约 3 分钟（频道从 410 精简到 83）。

### 频道白名单（用户指定）

央视只留主台 CCTV1–17 + CCTV5+；体育只留实测可播的 4 个；港澳台只留 4 个；
卫视、广东全留；新增足球组。

---

## 2026-12-05 · GitHub Actions `on.schedule` 账号级失效（重要）

### 现象

生产仓库 12 小时内 `schedule` 只触发 1 次，其余全部靠手动 `workflow_dispatch`。

### 排查过程（全部排除）

| 假设 | 检查 | 结果 |
|---|---|---|
| cron 表达式写错 | 十六进制查 cron 行 | `'*/10 * * * *'` + `\n`，干净 |
| 文件有 BOM | `head -c 3 \| xxd` | 无 BOM |
| CRLF 换行 | `cat -A` | 曾是 CRLF，已修；但修后仍不触发 |
| 频率太高被吞 | 试 `*/10`、`*/30`、`7 * * * *` | 均 0 次 |
| workflow 注册陈旧 | 查 `updated_at` | 自创建后从未更新 → 换文件名 `update.yml`→`refresh.yml` 强制重注册 |
| 仓库被停用 | 查 `archived` / `disabled` | 均 false |
| Actions 权限 | 查 `actions/permissions` | enabled / allowed_actions=all |
| 分支不对 | 查 `default_branch` | main，workflow 就在 main |
| 仓库私有 | 查 `visibility` | public |

### 决定性对照实验

新建全新仓库 `cron-probe`，8 行纯 ASCII workflow，`cron: '*/5 * * * *'`，
注册时间 17:13:35。

**26 分钟内应触发 5 次（17:15/17:20/17:25/17:30/17:35），实际 0 次。**

→ 结论：不是本仓库配置问题，是**该 GitHub 账号的定时触发整体不工作**。
无法从 API 侧修复（测试仓库事后已删除）。

### 采用方案

改为**电视主动触发**：Kodi service 插件 `service.iptv.refresh` 每 30 分钟调用一次
`workflow_dispatch`（距上次 < 25 分钟则跳过，避免风控）。

验证：17:44:08 与 18:07:23 两次运行均由电视（`192.168.1.103`）触发，`HTTP 204`，
管线 3 分 30 秒跑完全绿并成功提交。

---

## 2026-12-05 · 其他关键结论

| 问题 | 结论 |
|---|---|
| **鉴权地址寿命** | 约 2 小时，过期后返回 **403**（不是 404） |
| **鉴权是否绑 IP** | 不绑。改 `u=` 参数甚至删除都不影响 → 展开可放云端 |
| **「永久地址」≠ 永久可播** | 无时间戳只代表不会因时间失效；源站仍会下线/换策略 |
| **源站死法** | ①主机下线（0 字节）②主机活着但路径没了（返回 HTML 错误页）③鉴权过期 ④抖动（丢包 20–40%） |
| **为何不用「只筛无跳转源」** | 抽样 750 条可播里仅 73 条无跳转（36%），主流频道凑不齐 |
| **失败重试 403 也没用** | `107.150.60.122` 加任何 Referer 都返回 HTML → 是真没了 |
| **上游会改频道名** | `中天新闻` → `中天新闻台`，`东森新闻` → `東森新聞`；精确匹配会漏，必须模糊匹配 |
| **源池抓取会返回 0 字节** | `raw.githubusercontent` 高频请求下限流；改为 3 镜像 × 3 重试 |

---

## 2026-12-04 · 播放器选型

| 播放器 | 结论 |
|---|---|
| Tiviate | 纯 ExoPlayer（APK 内无 `libvlc`），不能跟跨主机 302 → 用原始地址必 404 |
| mytv-android | 闭源；能合并同名频道做多线路，但同为 ExoPlayer，不能跟 302 |
| 电视自带 `mivideoplayer` | VLC 内核，能跟 302，但**没有频道列表 UI** |
| **Kodi 21.3（armeabi-v7a）** | **选定**。ffmpeg 内核能跟 302 → 可吃原始地址 → 不依赖刷新 |

Kodi 侧踩坑（详见外部文档）：

- F-Droid 只发单架构包（VLC 是 x86_64、Kodi 是 arm64-v8a），装不上 armeabi-v7a 电视
- 首次启动卡死 → 是存储权限没授，`pm grant` 后正常
- `pvr.iptvsimple` 不随 APK 分发，需从 `mirrors.kodi.tv/addons/omega/pvr.iptvsimple+android-armv7/` 单独装
- 配置格式：Kodi 21 用 `instance-settings-1.xml` + `version="2"` + `m3uUrl`（写错两次才对）
- 中文字体：Estuary 默认字体 0 个汉字 → 全是方框；改用 Kodi 自带 `arial.ttf`（16,502 汉字）替换皮肤字体
- EPG 地址不通会把启动拖到 108 秒
