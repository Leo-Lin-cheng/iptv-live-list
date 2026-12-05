#!/usr/bin/env python3
"""
IPTV 直播源构建脚本（唯一入口）

做四件事：
  1. 合并多个公开源池（CCSH / vbskycn / Guovin）
  2. 精确白名单过滤：央视主台 / 卫视 / 广东 / 指定体育 / 指定港澳台 / 足球
  3. 逐条验证（跟随 302 → 拉清单 → 验证分片首字节 0x47）
  4. 输出播放列表 + 元数据

输出：
  live_orig_single.m3u  每频道 1 条「原始地址」——给 Kodi（★主交付，永不过期）
  live_orig.m3u         每频道多条的原始地址——给能跟 302 的播放器
  live.m3u              每频道 1 条「解析后地址」——给不能跟 302 的播放器（约 2 小时寿命）
  channels.json         结构化元数据
  stats.json            本次构建统计
  permanent_pool.json   永久地址池（跨轮复用）

关键概念：
  「原始地址」= 源池里写的地址，每次请求时源站现场签发新签名 → 不会因时间失效
  「解析后地址」= 跟随 302 得到的最终地址，带时间戳签名 → 约 2 小时后 403
  所以能处理跨主机 302 的播放器（Kodi/VLC/ffmpeg）应订阅 live_orig*；
  不能的（ExoPlayer 内核）只能用 live.m3u，且必须靠频繁刷新维持。

环境变量：
  WORKERS         并发数（默认 56）
  MAX_TRY_PER_CH  每频道最多尝试线路数（默认 8）
  PRIORITY_TRIES  重点频道重试上限（默认 14）
  MAX_URIS        每频道最多保留线路数（默认 4）
  SEG_TIMEOUT     分片超时秒数（默认 8）
"""
import os
import re
import json
import time
import sys
import shutil
import socket
import subprocess
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict

CURL = shutil.which('curl') or ''

OUT_DIR = os.environ.get('OUT_DIR', '.')
WORKERS = int(os.environ.get('WORKERS', '48'))
SEG_TIMEOUT = int(os.environ.get('SEG_TIMEOUT', '8'))
MAX_TRY_PER_CH = int(os.environ.get('MAX_TRY_PER_CH', '8'))
# 重点频道（央视主台/指定港澳台/足球/指定体育）重试上限，尽量保下来
PRIORITY_TRIES = int(os.environ.get('PRIORITY_TRIES', '14'))
MAX_URIS = int(os.environ.get('MAX_URIS', '4'))
POOL_FILE = os.path.join(OUT_DIR, 'permanent_pool.json')
POOL_MAX_AGE = int(os.environ.get('POOL_MAX_AGE', str(7 * 24 * 3600)))   # 池子保留 7 天

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

POOLS = [
    ('CCSH',    'https://raw.githubusercontent.com/CCSH/IPTV/refs/heads/main/live.m3u'),
    ('vbskycn', 'https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv4.m3u'),
    ('Guovin',  'https://raw.githubusercontent.com/Guovin/iptv-api/gd/output/result.m3u'),
]

EPG_URL = 'https://epg.112114.xyz/pp.xml'

CCTV_ORDER = ['CCTV1', 'CCTV2', 'CCTV3', 'CCTV4', 'CCTV5', 'CCTV5+', 'CCTV6',
              'CCTV7', 'CCTV8', 'CCTV9', 'CCTV10', 'CCTV11', 'CCTV12',
              'CCTV13', 'CCTV14', 'CCTV15', 'CCTV16', 'CCTV17', 'CCTV4K', 'CCTV8K']

SAT_ORDER = ['湖南卫视', '浙江卫视', '江苏卫视', '东方卫视', '北京卫视',
             '广东卫视', '深圳卫视', '安徽卫视', '山东卫视', '天津卫视',
             '四川卫视', '湖北卫视', '河南卫视', '辽宁卫视', '黑龙江卫视',
             '陕西卫视', '福建卫视', '东南卫视', '江西卫视', '河北卫视',
             '山西卫视', '云南卫视', '贵州卫视', '广西卫视', '甘肃卫视',
             '青海卫视', '宁夏卫视', '新疆卫视', '西藏卫视', '内蒙古卫视',
             '吉林卫视', '海南卫视', '重庆卫视', '厦门卫视', '延边卫视']

# —— 模糊匹配映射（上游经常改名，精确匹配会漏）——
# 格式：显示名 -> (所属分组, 关键词列表)
FUZZY_MAP = [
    ('TVB翡翠台', '港澳台', ('翡翠台',)),
    ('凤凰资讯', '港澳台', ('凤凰资讯', '鳳凰資訊')),
    ('中天新闻', '港澳台', ('中天新闻', '中天新聞')),   # 源池里常叫「中天新闻台」
    ('东森新闻', '港澳台', ('东森新闻', '東森新聞')),
    ('风云足球', '足球',   ('风云足球', '風雲足球')),
    ('劲爆体育', '足球',   ('劲爆体育',)),
    ('广东体育', '足球',   ('广东体育',)),
    ('辽宁体育', '足球',   ('辽宁体育',)),
    ('CCTV5+',   '足球',   ('CCTV5+', 'CCTV-5+', 'CCTV5P')),
    ('天元围棋', '体育',   ('天元围棋',)),
    ('天津体育', '体育',   ('天津体育',)),
]


def fuzzy_select(name):
    """按关键词模糊匹配，返回 (显示名, 分组) 或 (None, None)"""
    if not name:
        return None, None
    for disp, grp, kws in FUZZY_MAP:
        if any(k in name for k in kws):
            return disp, grp
    return None, None
# 央视只留主台（排除 CETV/CGTN/付费专题/4K8K）
CCTV_MAIN = {f'CCTV{i}' for i in range(1, 18)} | {'CCTV5+'}
# 体育只留实测可播的 4 个
SPORTS_KEEP = {'劲爆体育', '天元围棋', '广东体育', '天津体育'}
# 港澳台只留 4 个
HKMOTW_KEEP = {'TVB翡翠台', '凤凰资讯', '东森新闻', '中天新闻'}
# 足球频道（由 football_extra.json 注入）
FOOTBALL_KEEP = set()


def canon(name):
    """统一 CCTV 命名：CCTV-1 → CCTV1，避免同名重复"""
    n = (name or '').strip()
    if n.upper().startswith('CCTV-'):
        n = 'CCTV' + n[5:]
    return n


# 分组级白名单（只剩这两类按分组收）
GROUP_WHITELIST = [
    ('卫视',   ('卫视',)),
    ('广东',   ('广东',)),
]


def match_group(raw):
    """分组级白名单，返回标签或 None"""
    for label, kws in GROUP_WHITELIST:
        if any(k in raw for k in kws):
            return label
    return None


def select(name, raw_group):
    """总选择逻辑：返回 (标签, 规范名) 或 (None, None)"""
    n = canon(name)
    if not n:
        return None, None

    # 1) 模糊映射优先（解决上游改名：中天新闻↔中天新闻台 等）
    disp, grp = fuzzy_select(n)
    if disp:
        return grp, disp

    # 2) 央视主台
    if n in CCTV_MAIN:
        return '央视', n

    # 3) 分组级白名单（卫视 / 广东）
    lbl = match_group(raw_group)
    if lbl:
        return lbl, n
    return None, None

# 判定「临时型」地址的特征：带时间戳或一次性签名
TEMP_PATTERNS = [
    r'[?&]jsbt=\d+',
    r'[?&]jsbk=[0-9a-f]{8,}',
    r'[?&]t=\d{10}',
    r'[?&]u=\d+\.\d+\.\d+\.\d+',
    r'[?&]_upt=\d+',
    r'[?&]timestamp=\d+',
    r'[?&]expire[sd]?=\d+',
    r'[?&]token=[0-9a-zA-Z]{16,}',
    r'[?&]sign=[0-9a-f]{16,}',
]


def is_permanent(url):
    """True = 不带时效参数的地址，理论上永不失效"""
    low = url.lower()
    for p in TEMP_PATTERNS:
        if re.search(p, low):
            return False
    return True


def log(m):
    print(m, flush=True)


def http_get(url, timeout=10, headers=None, rng=None):
    hdrs = {'User-Agent': UA}
    if headers:
        hdrs.update(headers)
    if rng:
        hdrs['Range'] = rng
    if CURL:
        cmd = [CURL, '-sL', '--max-time', str(timeout)]
        for k, v in hdrs.items():
            cmd += ['-H', f'{k}: {v}']
        cmd += ['-w', '\n__F__%{url_effective}\n__S__%{http_code}', url]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout + 6)
            out = r.stdout
            if b'\n__F__' not in out:
                return b'', url, 0
            body, rest = out.rsplit(b'\n__F__', 1)
            m = re.search(rb'__S__(\d+)', rest)
            status = int(m.group(1)) if m else 0
            final = rest.split(b'\n__S__')[0].decode('utf-8', 'replace').strip()
            return body, final, status
        except Exception:
            return b'', url, 0
    import urllib.request
    import urllib.error
    try:
        req = urllib.request.Request(url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(), r.geturl(), r.status
    except urllib.error.HTTPError as e:
        return b'', url, e.code
    except Exception:
        return b'', url, 0


# 源池镜像前缀（raw.githubusercontent 在 GitHub Actions / 本机高频请求下会瞬时返回 0 字节）
POOL_MIRROR_PREFIXES = ['', 'https://gh-proxy.com/', 'https://ghproxy.net/']


def fetch_pool_robust(url, tries=3):
    """
    抓源池：3 个镜像 × 每个 3 次重试。
    返回解码后的文本；全部失败返回空串。

    为什么必须这样：raw.githubusercontent 会间歇性返回 0 字节（限流），
    一旦 CCSH 抓空，只在它里面有的频道（如东森新闻/中天新闻/辽宁体育）会整批消失。
    """
    import time as _t
    for prefix in POOL_MIRROR_PREFIXES:
        for attempt in range(tries):
            body, _, st = http_get(prefix + url, 60)
            if body and len(body) > 5000 and b'#EXTM3U' in body[:400]:
                return body.decode('utf-8', 'replace')
            _t.sleep(1 + attempt)
    return ''


def verify(url):
    """返回 (ok, final_url, permanent, reason)"""
    body, final, st = http_get(url, 10)
    if not body or b'#EXTM3U' not in body[:400]:
        body, final, st = http_get(url, 10, {'Referer': 'http://www.baidu.com/'})
    if not body or b'#EXTM3U' not in body[:400]:
        return False, None, False, f'no_manifest({st})'

    text = body.decode('utf-8', 'replace')
    segs = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith('#')]
    if not segs:
        return False, None, False, 'no_segment'

    seg = urllib.parse.urljoin(final, segs[-1])
    data, _, s2 = http_get(seg, SEG_TIMEOUT,
                           {'Referer': 'http://www.baidu.com/'}, 'bytes=0-300')
    if not data:
        data, _, s2 = http_get(seg, SEG_TIMEOUT, rng='bytes=0-300')
    if len(data) > 80 and data[:1] == b'\x47':
        # 注意：permanent 判定基于「原始地址」，而非 302 后的地址。
        # 原始地址不带时效参数 → 播放器每次请求时都会拿到新签名，永不过期。
        perm = is_permanent(url) or (final == url)
        return True, final, perm, 'ok'
    if data[:1] == b'<':
        return False, None, False, 'html'
    return False, None, False, f'seg({s2},{len(data)}B)'


def parse_pool_text(text):
    out = {}
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        if not ln.startswith('#EXTINF') or i + 1 >= len(lines):
            continue
        u = lines[i + 1].strip()
        if not u.startswith('http'):
            continue
        nm = re.search(r'tvg-name="([^"]*)"', ln)
        if nm:
            name = nm.group(1).strip()
        else:
            m2 = re.search(r',([^,]+)$', ln)
            if not m2:
                continue
            name = m2.group(1).strip()
        grp = re.search(r'group-title="([^"]*)"', ln)
        group = grp.group(1).strip() if grp else ''
        # 精确白名单：央视主台 / 指定体育 / 指定港澳台 / 卫视 / 广东 / 足球
        lbl, cname = select(name, group)
        if not lbl or not cname:
            continue
        logo = re.search(r'tvg-logo="([^"]*)"', ln)
        rec = out.setdefault(cname, {'group': lbl, 'logo': '', 'urls': set()})
        if not rec['logo'] and logo:
            rec['logo'] = logo.group(1).strip()
        rec['urls'].add(u)
    return out


_ip_cache = {}


def ip_of(host):
    if re.fullmatch(r'[\d.]+', host):
        return host
    if host in _ip_cache:
        return _ip_cache[host]
    ip = None
    try:
        old = socket.getdefaulttimeout()
        socket.setdefaulttimeout(3.5)
        ip = socket.gethostbyname(host)
        socket.setdefaulttimeout(old)
    except Exception:
        ip = None
    _ip_cache[host] = ip
    return ip


def geo_lookup(ips):
    g = {}
    ips = list(dict.fromkeys([i for i in ips if i]))
    for i in range(0, len(ips), 100):
        batch = ips[i:i + 100]
        payload = json.dumps([{'query': x, 'fields': 'query,countryCode'} for x in batch])
        for _ in range(2):
            try:
                r = subprocess.run([CURL, '-s', '--max-time', '25', '-X', 'POST',
                                    '-H', 'Content-Type: application/json',
                                    '--data-binary', payload, 'http://ip-api.com/batch'],
                                   capture_output=True, timeout=35)
                for it in json.loads(r.stdout.decode('utf-8', 'replace') or '[]'):
                    if it.get('query'):
                        g[it['query']] = it.get('countryCode') or '?'
                break
            except Exception:
                time.sleep(3)
        time.sleep(4.2)
    return g


def norm_group(g, name):
    """归一化分组名——select() 已分配好的白名单标签直接沿用"""
    if g in GROUP_ORDER:
        return g
    disp, grp = fuzzy_select(name)
    if disp:
        return grp
    lbl = match_group(g)
    if lbl:
        return lbl
    if name in CCTV_ORDER:
        return '央视'
    if name in SAT_ORDER or name.endswith('卫视'):
        return '卫视'
    return g or '其他'


GROUP_ORDER = ['央视', '卫视', '广东', '体育', '足球', '港澳台']


def sort_key(name, group):
    if name in CCTV_ORDER:
        return (0, CCTV_ORDER.index(name), name)
    if name in SAT_ORDER:
        return (1, SAT_ORDER.index(name), name)
    gi = GROUP_ORDER.index(group) if group in GROUP_ORDER else 99
    # 央视在 CCTV_ORDER 之外的也排前
    return (2, gi * 1000 + (999 if gi != 0 else 500), name)


def load_pool():
    try:
        with open(POOL_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def main():
    t0 = time.time()

    # 注入足球频道白名单（由 football_extra.json 提供：{频道名: 地址}）
    global FOOTBALL_KEEP
    try:
        fe = json.load(open('football_extra.json', encoding='utf-8'))
        if isinstance(fe, dict):
            FOOTBALL_KEEP = set(fe.keys())
        elif isinstance(fe, list):
            FOOTBALL_KEEP = {x['name'] for x in fe if x.get('name')}
        log(f'[0/7] 足球频道白名单: {len(FOOTBALL_KEEP)} 个')
    except Exception:
        FOOTBALL_KEEP = set()

    pool = load_pool()
    now = int(time.time())
    log(f'[1/7] 加载永久地址池: {len(pool)} 个频道有历史地址')

    log(f'[2/7] 拉取 {len(POOLS)} 个源池')
    merged = {}
    for label, url in POOLS:
        txt = fetch_pool_robust(url)
        if not txt:
            log(f'  ✗ {label:10s} 失败（3 次重试 + 3 个镜像均无效）')
            continue
        ch = parse_pool_text(txt)
        for name, rec in ch.items():
            if name not in merged:
                merged[name] = {'group': rec['group'], 'logo': rec['logo'],
                                'urls': set(rec['urls'])}
            else:
                merged[name]['urls'] |= rec['urls']
                if not merged[name]['logo'] and rec['logo']:
                    merged[name]['logo'] = rec['logo']
        log(f'  ✓ {label:10s} {len(ch):>4} 频道')

    # 把池子里的历史地址也当候选
    pool_added = 0
    for name, items in pool.items():
        if name in merged:
            for it in items:
                if now - it.get('ts', 0) < POOL_MAX_AGE:
                    before = len(merged[name]['urls'])
                    merged[name]['urls'].add(it['url'])
                    if len(merged[name]['urls']) > before:
                        pool_added += 1
    log(f'  合并后 {len(merged)} 频道，从池子补充 {pool_added} 条历史地址')

    log('[3/7] 解析主机归属')
    hosts = set()
    for rec in merged.values():
        for u in rec['urls']:
            m = re.match(r'https?://([^/:]+)', u)
            if m:
                hosts.add(m.group(1))
    geo = geo_lookup([ip_of(h) for h in hosts])
    cn_hosts = {h for h in hosts if geo.get(ip_of(h)) == 'CN'}
    log(f'  主机 {len(hosts)}，中国大陆 {len(cn_hosts)}')

    log(f'[4/7] 逐频道验证（{WORKERS} 并发）')

    def worker(item):
        name, rec = item
        cand = []
        for u in rec['urls']:
            m = re.match(r'https?://([^/:]+)', u)
            if not m:
                continue
            h = m.group(1)
            cc = geo.get(ip_of(h), '?')
            # 排序：永久型优先(0) → 临时型(1)；同级内国内优先
            prio = 0 if is_permanent(u) else 1
            cand.append((prio, 0 if cc == 'CN' else 1, u, h, cc))
        cand.sort(key=lambda x: (x[0], x[1], x[2]))

        good, tried, seen = [], 0, set()
        # 重点频道（央视主台/指定港澳台/足球/指定体育）加大重试，尽量保下来
        tries_cap = PRIORITY_TRIES if (name in CCTV_MAIN or name in HKMOTW_KEEP
                                       or name in FOOTBALL_KEEP or name in SPORTS_KEEP) \
            else MAX_TRY_PER_CH
        for prio, _, u, h, cc in cand:
            if tried >= tries_cap or len(good) >= MAX_URIS:
                break
            tried += 1
            ok, final, perm, why = verify(u)
            if ok and final not in seen:
                seen.add(final)
                good.append({'url': final, 'orig': u, 'permanent': perm,
                             'country': cc, 'host': h})
        # 永久型排前面
        good.sort(key=lambda g: (0 if g['permanent'] else 1))
        return name, rec, good, tried

    results = {}
    items = list(merged.items())
    batch = 120
    for i in range(0, len(items), batch):
        chunk = items[i:i + batch]
        try:
            with ThreadPoolExecutor(max_workers=WORKERS) as ex:
                for name, rec, good, tried in ex.map(worker, chunk):
                    results[name] = (rec, good, tried)
        except Exception as e:
            log(f'  批次异常: {e}')
        ok = sum(1 for v in results.values() if v[1])
        log(f'  {len(results)}/{len(items)}  有线路 {ok}  {time.time()-t0:.0f}s')

    log('[5/7] 生成输出')
    ordered = sorted(results.items(), key=lambda kv: sort_key(kv[0], kv[1][0]['group']))

    # 注意：不要在 m3u 头里写 x-tvg-url。
    # 该 EPG 地址在移动宽带电视上连不通，Kodi 会重试 3 次 × 32 秒，
    # 把启动时间从 13 秒拖到 108 秒。节目单由 Kodi 内置源提供即可。
    m3u = ['#EXTM3U']
    orig_m3u = ['#EXTM3U']
    orig_single = ['#EXTM3U']
    js, new_pool = [], {}
    chno = 1
    n_perm_ch = 0
    total_uris = 0

    for name, (rec, good, tried) in ordered:
        if not good:
            continue
        group = norm_group(rec['group'], name)
        best = good[0]
        if best['permanent']:
            n_perm_ch += 1

        m3u.append(f'#EXTINF:-1 tvg-chno="{chno}" tvg-name="{name}" '
                   f'tvg-logo="{rec["logo"]}" group-title="{group}",{name}')
        m3u.append(best['url'])

        # 单条原始地址版：Kodi / PVR IPTV Simple 用（每频道一个条目，避免同名重复）
        orig_single.append(f'#EXTINF:-1 tvg-chno="{chno}" tvg-name="{name}" '
                           f'tvg-logo="{rec["logo"]}" group-title="{group}",{name}')
        orig_single.append(best['orig'])

        # 原始地址版：不经 302 展开，每次请求时由源站现场签发新签名 → 永不过期
        # 供能正确处理跨主机跳转的播放器（VLC / ffmpeg 内核）使用
        for g in good:
            orig_m3u.append(f'#EXTINF:-1 tvg-chno="{chno}" tvg-name="{name}" '
                            f'tvg-logo="{rec["logo"]}" group-title="{group}",{name}')
            orig_m3u.append(g['orig'])

        uris = [g['url'] for g in good]
        total_uris += len(uris)
        js.append({'group': group, 'name': name, 'title': name,
                   'logo': rec['logo'], 'number': f'{chno:03d}', 'uris': uris})

        # 池子：存原始地址（永久型），下次可直接复用
        perms = [{'url': g['orig'], 'ts': now} for g in good if g['permanent']]
        if perms:
            old = [it for it in pool.get(name, [])
                   if now - it.get('ts', 0) < POOL_MAX_AGE
                   and it['url'] not in {p['url'] for p in perms}]
            new_pool[name] = (perms + old)[:6]
        elif name in pool:
            old = [it for it in pool[name] if now - it.get('ts', 0) < POOL_MAX_AGE]
            if old:
                new_pool[name] = old[:6]

        chno += 1

    os.makedirs(OUT_DIR, exist_ok=True)
    for fn, content in (('live.m3u', m3u),
                        ('live_orig.m3u', orig_m3u),
                        ('live_orig_single.m3u', orig_single)):
        with open(os.path.join(OUT_DIR, fn), 'w', encoding='utf-8', newline='\n') as f:
            f.write('\n'.join(content) + '\n')
    with open(os.path.join(OUT_DIR, 'channels.json'), 'w', encoding='utf-8') as f:
        json.dump(js, f, ensure_ascii=False, indent=1)
    with open(POOL_FILE, 'w', encoding='utf-8') as f:
        json.dump(new_pool, f, ensure_ascii=False, indent=1)

    dist = defaultdict(int)
    for e in js:
        dist[len(e['uris'])] += 1

    key = CCTV_ORDER[:18] + ['湖南卫视', '浙江卫视', '江苏卫视', '东方卫视',
                             '北京卫视', '广东卫视']
    present = {e['name'] for e in js}
    perm_of_key = []
    for name, (rec, good, tried) in results.items():
        if name in present and any(g['permanent'] for g in good):
            perm_of_key.append(name)

    stats = {
        'generated_at': time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime()),
        'pools': [p[0] for p in POOLS],
        'channels_in_pool': len(merged),
        'channels_output': len(js),
        'channels_with_permanent': n_perm_ch,
        'permanent_pool_size': sum(len(v) for v in new_pool.values()),
        'uris_distribution': dict(sorted(dist.items())),
        'total_uris': total_uris,
        'key_channels_present': [k for k in key if k in present],
        'key_channels_missing': [k for k in key if k not in present],
        'key_channels_with_permanent': [k for k in key if k in perm_of_key],
        'runtime_seconds': round(time.time() - t0, 1),
    }
    with open(os.path.join(OUT_DIR, 'stats.json'), 'w', encoding='utf-8') as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)

    log(f'[6/7] 频道 {len(js)} | 线路分布 {dict(sorted(dist.items()))} | 总线路 {total_uris}')
    log(f'      首选为永久型地址的频道: {n_perm_ch}')
    log(f'      永久地址池: {stats["permanent_pool_size"]} 条')
    log(f'      主流频道 {len(stats["key_channels_present"])}/{len(key)}，'
        f'其中有永久型 {len(stats["key_channels_with_permanent"])}')
    log(f'[7/7] 耗时 {stats["runtime_seconds"]}s')


if __name__ == '__main__':
    main()
