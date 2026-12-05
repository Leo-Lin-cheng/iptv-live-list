# 国内电视直播源（云端构建 · 电视端自持更新）

自动合并多个公开 IPTV 源池，逐条验证可用性，输出精简的播放列表。
**不依赖任何电脑常开，也不需要外部定时服务** —— 更新由电视自己触发。

当前产出：**83 个频道**，面向「给家里老人看直播」这一场景做了大幅精简。

---

## 订阅地址

全部经由 `gh-proxy.com` 镜像（`raw.githubusercontent.com` 在移动宽带下不稳定）。

### ★ 推荐：Kodi / VLC / 任何 ffmpeg 内核播放器

```
https://gh-proxy.com/https://raw.githubusercontent.com/Leo-Lin-cheng/iptv-live-list/main/live_orig_single.m3u
```

每频道 1 条**原始地址**。播放器自己去跟 302 换签名，所以**地址永不过期**，
即使云端几天没更新也能继续播。

### 多线路版（同一频道多条备用线路）

```
https://gh-proxy.com/https://raw.githubusercontent.com/Leo-Lin-cheng/iptv-live-list/main/live_orig.m3u
```

注意：Kodi 不会自动合并同名频道，用这个版本会出现重复频道。它适合能自动切换线路的播放器。

### 兼容版：ExoPlayer 内核播放器（Tiviate / mytv-android 等）

```
https://gh-proxy.com/https://raw.githubusercontent.com/Leo-Lin-cheng/iptv-live-list/main/live.m3u
```

每频道 1 条**已展开的地址**。因为播放器不会跟 302，只能由云端预先展开。
代价：地址带约 2 小时寿命的签名，**必须靠频繁刷新维持**。

---

## 频道范围

| 分组 | 数量 | 内容 |
|---|---|---|
| 央视 | 17 | CCTV1–CCTV17 |
| 卫视 | 44 | 全部省级卫视 + 凤凰/香港卫视等 |
| 广东 | 12 | 佛山、广州、深圳、汕头、汕尾等地方台 |
| 港澳台 | 4 | TVB翡翠台、凤凰资讯、东森新闻、中天新闻 |
| 足球 | 4 | CCTV5+、风云足球、广东体育、劲爆体育 |
| 体育 | 2 | 天元围棋、天津体育 |
| **合计** | **83** | |

筛选规则是**精确白名单**，不是按分组粗筛 —— 上游的 `CCTV-1` 会归一化成 `CCTV1` 去重，
`中天新闻台` 会按关键词匹配到指定的 `中天新闻`。

---

## 架构

```
┌─ 电视（Kodi 21，Android TV） ────────────────────────┐
│  service.iptv.refresh 插件                            │
│    每 30 分钟检查一次                                 │
│    距上次触发 < 25 分钟 → 跳过（风控）                │
│         ↓ POST .../actions/workflows/refresh.yml/…    │
│  PVR IPTV Simple 客户端                               │
│    订阅 live_orig_single.m3u，每小时拉一次             │
└───────────────────────────────────────────────────────┘
                    ↓
┌─ 云端（GitHub Actions，public 仓库免费） ────────────┐
│  build.py                                             │
│    1. 合并 3 个公开源池（CCSH / vbskycn / Guovin）     │
│    2. 精确白名单过滤                                  │
│    3. 逐条验证：跟随 302 → 拉清单 → 验证分片 0x47     │
│    4. 输出 3 份播放列表 + 元数据                      │
│  单次约 3 分钟，提交回本仓库                          │
└───────────────────────────────────────────────────────┘
```

### 为什么不用 GitHub 自带的 `on.schedule`

实测本账号的 GitHub 定时触发**整体失效**：

| 证据 | 数据 |
|---|---|
| 生产仓库 12 小时 | `schedule` 仅触发 1 次 |
| 换 `*/10`、`*/30`、换文件名 | 均 0 次 |
| 排查 BOM / CRLF / 权限 / 分支 / 可见性 | 全部正常 |
| **对照实验**：新建最简仓库、8 行 ASCII workflow、`*/5` | 26 分钟内应 5 次，**实际 0 次** |

结论：这是账号级问题，不是仓库配置问题。所以改为**由电视主动调用 `workflow_dispatch`**。
好处是顺带满足「只在电视开着时才刷新」，也完全不依赖任何第三方 cron 服务。

---

## 文件说明

| 文件 | 说明 |
|---|---|
| `build.py` | 唯一构建入口，本地可直接 `python build.py` |
| `football_extra.json` | 足球频道白名单（额外纳入的频道名 → 备注） |
| `live_orig_single.m3u` | ★ 主交付：每频道 1 条原始地址 |
| `live_orig.m3u` | 每频道多条的原始地址 |
| `live.m3u` | 每频道 1 条解析后地址（有寿命） |
| `channels.json` | 结构化元数据（分组 / 编号 / 线路数组） |
| `stats.json` | 最近一次构建的统计 |
| `permanent_pool.json` | 永久地址池，跨轮复用，源池抖动时兜底 |
| `.github/workflows/refresh.yml` | 只含 `workflow_dispatch`，由电视触发 |

### 环境变量

| 变量 | 默认 | 作用 |
|---|---|---|
| `WORKERS` | 56 | 并发数 |
| `MAX_TRY_PER_CH` | 8 | 每频道最多尝试线路数 |
| `PRIORITY_TRIES` | 14 | 重点频道（央视主台/指定频道）重试上限 |
| `MAX_URIS` | 4 | 每频道最多保留线路数 |
| `SEG_TIMEOUT` | 8 | 分片验证超时（秒） |

---

## Kodi 配置要点

1. 装 `pvr.iptvsimple` 插件（Kodi 不自带，需单独装）
2. 配置项要用 **`instance-settings-1.xml` + `version="2"` + `m3uUrl`**（Kodi 21 的格式）
3. 订阅源填上面的 ★ 地址
4. **不要配 EPG 地址** —— 常见公开 EPG 在移动宽带下连不通，Kodi 会重试 3 次 × 32 秒，
   把启动时间从 13 秒拖到 108 秒

详细踩坑记录见仓库外文档 `最终部署说明.md`。

---

## 已知限制

1. **央视/卫视的免费源几乎全在海外服务器**。移动宽带访问丢包 20–40%，偶发卡顿无法根治
   （地方台好很多，75% 有国内源）。
2. **体育类几乎全灭**。可用的只剩 4 个足球相关台 + 2 个其他体育台。
3. **电视关机期间不刷新**。列表会随源站波动逐渐失效，开机后首轮刷新会逐步恢复。
4. **校准依赖上游**。上游改频道名、删频道，本仓库只能被动跟随。

---

## 免责声明

本项目只做**地址整理、验证与去重**，不托管、不转码、不分发任何音视频内容。
所有流地址均来自第三方公开项目（[CCSH/IPTV](https://github.com/CCSH/IPTV)、
[vbskycn/iptv](https://github.com/vbskycn/iptv)、[Guovin/iptv-api](https://github.com/Guovin/iptv-api)）。

**开源免费 ≠ 内容授权免费。** 请勿用于商业用途或公开传播，由此产生的版权问题与本项目无关。
