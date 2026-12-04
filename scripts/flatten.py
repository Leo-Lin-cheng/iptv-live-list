#!/usr/bin/env python3
"""
IPTV 直播源云端展开器

解决的问题：
  CCSH 的 live.m3u 里绝大多数 URL 会 302 跳到另一个「主机:端口」，
  并附带鉴权参数；而清单里的分片是相对路径。
  ExoPlayer 解析相对分片时用「最初请求的 URL」做基址 → 拼出 404 → 播不了。

做法：
  1. 跟随 302，拿到最终鉴权 URL
  2. 拉清单，按最终 URL 的基址取最后一个分片，验证真能拉到 TS 数据（0x47）
  3. 把【最终 URL】写进播放列表 —— 播放器不再遇到 302，相对分片自然解析正确
  4. 每个频道只保留 1 条最优线路（遥控器友好，老人不迷路）

输出：
  live.m3u   每频道 1 条，可直接订阅
  lines.json 每频道全部可用线路（备用，供支持多线路的播放器使用）
  stats.json 本次运行的统计
"""
import os
import re
import json
import time
import sys
import shutil
import subprocess
import urllib.request
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict

CURL = shutil.which('curl') or ''

SRC_URL = os.environ.get(
    'IPTV_SOURCE',
    'https://raw.githubusercontent.com/CCSH/IPTV/refs/heads/main/live.m3u'
)
OUT_DIR = os.environ.get('OUT_DIR', '.')
WORKERS = int(os.environ.get('WORKERS', '24'))
SEG_TIMEOUT = int(os.environ.get('SEG_TIMEOUT', '8'))
MIN_LINES = 1          # 每频道最少保留几条（不足则跳过该频道）
MAX_LINES = 2          # 每频道最多保留几条（写进 lines.json）

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

# 央视优先顺序（老人最常看 1-13）
CCTV_ORDER = ['CCTV1', 'CCTV2', 'CCTV3', 'CCTV4', 'CCTV5', 'CCTV5+', 'CCTV6',
              'CCTV7', 'CCTV8', 'CCTV9', 'CCTV10', 'CCTV11', 'CCTV12',
              'CCTV13', 'CCTV14', 'CCTV15', 'CCTV16', 'CCTV17', 'CCTV4K', 'CCTV8K']

# 卫视优先顺序
SAT_ORDER = ['湖南卫视', '浙江卫视', '江苏卫视', '东方卫视', '北京卫视',
             '广东卫视', '深圳卫视', '安徽卫视', '山东卫视', '天津卫视',
             '四川卫视', '湖北卫视', '河南卫视', '辽宁卫视', '黑龙江卫视',
             '陕西卫视', '福建卫视', '东南卫视', '江西卫视', '河北卫视',
             '山西卫视', '云南卫视', '贵州卫视', '广西卫视', '甘肃卫视',
             '青海卫视', '宁夏卫视', '新疆卫视', '西藏卫视', '内蒙古卫视',
             '吉林卫视', '海南卫视', '重庆卫视', '厦门卫视', '延边卫视']

# 这些分组不收录：更新时间是元信息；港澳台多为地域限制且老人不看；
# 游戏频道/MTV 与电视直播无关。
# 保留：央视、卫视、各省频道、电影/电视剧（轮播频道，老人常看）、体育、儿童
SKIP_GROUPS = {'更新时间', '港澳台', '游戏频道', 'MTV'}


def log(msg):
    print(msg, flush=True)


def http_get(url, timeout=10, headers=None, rng=None, follow=True):
    """
    返回 (body_bytes, final_url, status)
    优先用 curl（对所有源兼容性最好，本项目的所有验证都是用 curl 做的），
    没有 curl 时回退到 urllib。
    """
    hdrs = {'User-Agent': UA}
    if headers:
        hdrs.update(headers)
    if rng:
        hdrs['Range'] = rng

    if CURL:
        cmd = [CURL, '-s']
        if follow:
            cmd.append('-L')
        cmd += ['--max-time', str(timeout)]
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

    # urllib 回退
    req = urllib.request.Request(url, headers=hdrs)
    opener = urllib.request.build_opener()
    if not follow:
        class _NoRedir(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(_NoRedir)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.read(), r.geturl(), r.status
    except urllib.error.HTTPError as e:
        return b'', url, e.code
    except Exception:
        return b'', url, 0


def resolve_and_verify(url):
    """
    返回 (ok, final_url, reason)
    ok=True 表示：能拿到清单，且清单里最后一个分片真的返回 TS 数据
    """
    body, final, status = http_get(url, timeout=10)
    if not body or b'#EXTM3U' not in body[:400]:
        # 有些源需要 Referer
        body, final, status = http_get(url, timeout=10,
                                       headers={'Referer': 'http://www.baidu.com/'})
    if not body or b'#EXTM3U' not in body[:400]:
        return False, None, f'no_manifest({status})'

    text = body.decode('utf-8', 'replace')
    segs = [ln.strip() for ln in text.splitlines()
            if ln.strip() and not ln.startswith('#')]
    if not segs:
        return False, None, 'no_segment'

    # 关键：用 urljoin 正确解析相对路径（含 ../../ 这类）
    seg = urllib.parse.urljoin(final, segs[-1])

    data, _, st = http_get(seg, timeout=SEG_TIMEOUT,
                           headers={'Referer': 'http://www.baidu.com/'},
                           rng='bytes=0-300')
    if not data:
        data, _, st = http_get(seg, timeout=SEG_TIMEOUT, rng='bytes=0-300')

    if len(data) > 80 and data[:1] == b'\x47':
        return True, final, 'ok'
    if data[:1] == b'<':
        return False, None, 'html_error'
    return False, None, f'seg_bad({st},{len(data)}B)'


def parse_m3u(text):
    """解析 m3u → [{name, group, logo, url}]"""
    out = []
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        if not ln.startswith('#EXTINF'):
            continue
        if i + 1 >= len(lines):
            break
        url = lines[i + 1].strip()
        if not url.startswith('http'):
            continue
        dn = re.search(r'tvg-name="([^"]*)"', ln)
        nm = re.search(r',([^,]+)$', ln)
        grp = re.search(r'group-title="([^"]*)"', ln)
        logo = re.search(r'tvg-logo="([^"]*)"', ln)
        name = (dn.group(1) if dn else (nm.group(1).strip() if nm else '')).strip()
        group = (grp.group(1).strip() if grp else '')
        if not name or group in SKIP_GROUPS:
            continue
        out.append({
            'name': name,
            'group': group,
            'logo': (logo.group(1).strip() if logo else ''),
            'url': url,
        })
    return out


def sort_key(ch):
    name = ch['name']
    group = ch['group']
    if name in CCTV_ORDER:
        return (0, CCTV_ORDER.index(name), name)
    if name in SAT_ORDER:
        return (1, SAT_ORDER.index(name), name)
    if '央视' in group:
        return (2, 999, name)
    if '卫视' in group:
        return (3, 999, name)
    return (4, 999, name)


def main():
    t0 = time.time()
    log(f'[1/6] 拉取源: {SRC_URL}')
    body, _, st = http_get(SRC_URL, timeout=60)
    if not body:
        log(f'  ✗ 源拉取失败 status={st}')
        sys.exit(1)
    text = body.decode('utf-8', 'replace')
    recs = parse_m3u(text)
    log(f'  ✓ 条目 {len(recs)}')

    urls = sorted({r['url'] for r in recs})
    log(f'[2/6] 唯一 URL {len(urls)}，开始展开 302 并验证分片（{WORKERS} 并发）')

    results = {}
    batch = 200
    for i in range(0, len(urls), batch):
        chunk = urls[i:i + batch]
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            for u, r in zip(chunk, ex.map(resolve_and_verify, chunk)):
                results[u] = r
        ok = sum(1 for v in results.values() if v[0])
        log(f'  {len(results)}/{len(urls)}  可播 {ok}  {time.time()-t0:.0f}s')

    good = {u: v[1] for u, v in results.items() if v[0] and v[1]}
    log(f'[3/6] 可播 {len(good)}/{len(urls)} ({len(good)/max(len(urls),1)*100:.1f}%)')

    # 失败原因分布（便于排查）
    reasons = defaultdict(int)
    for v in results.values():
        if not v[0]:
            reasons[re.sub(r'\(\d+.*', '', v[2])] += 1
    log('  失败原因: ' + '  '.join(f'{k}={c}' for k, c in
                                  sorted(reasons.items(), key=lambda x: -x[1])[:6]))

    # 按频道聚合（同名同组视为同一频道）
    by_ch = defaultdict(list)
    for r in recs:
        if r['url'] in good:
            key = (r['name'], r['group'])
            by_ch[key].append((r, good[r['url']]))

    log(f'[4/6] 聚合出 {len(by_ch)} 个频道')

    # 每频道挑最优线路：优先不同主机，避免全指向同一台服务器
    chosen = {}
    for key, items in by_ch.items():
        seen_host, picked = set(), []
        for r, final in items:
            host = urllib.parse.urlparse(final).netloc
            if host in seen_host:
                continue
            seen_host.add(host)
            picked.append((r, final))
            if len(picked) >= MAX_LINES:
                break
        if len(picked) >= MIN_LINES:
            chosen[key] = picked

    log(f'[5/6] 保留 {len(chosen)} 个频道（每频道 1 条写入 m3u）')

    # 输出 live.m3u：每频道 1 条
    ordered = sorted(chosen.items(), key=lambda kv: sort_key({'name': kv[0][0], 'group': kv[0][1]}))
    lines = ['#EXTM3U']
    lines_json = {}
    chno = 1
    for (name, group), picked in ordered:
        r, final = picked[0]
        logo = r['logo']
        lines.append(
            f'#EXTINF:-1 tvg-chno="{chno}" tvg-name="{name}" '
            f'tvg-logo="{logo}" group-title="{group}",{name}'
        )
        lines.append(final)
        lines_json[name] = [f for _, f in picked]
        chno += 1

    os.makedirs(OUT_DIR, exist_ok=True)
    m3u_path = os.path.join(OUT_DIR, 'live.m3u')
    with open(m3u_path, 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(lines) + '\n')

    with open(os.path.join(OUT_DIR, 'lines.json'), 'w', encoding='utf-8') as f:
        json.dump(lines_json, f, ensure_ascii=False, indent=1)

    # 统计
    dist = defaultdict(int)
    for v in lines_json.values():
        dist[len(v)] += 1
    key_channels = ['CCTV1', 'CCTV2', 'CCTV3', 'CCTV4', 'CCTV5', 'CCTV5+', 'CCTV6',
                    'CCTV7', 'CCTV8', 'CCTV9', 'CCTV10', 'CCTV11', 'CCTV12', 'CCTV13',
                    'CCTV14', 'CCTV15', 'CCTV16', 'CCTV17',
                    '湖南卫视', '浙江卫视', '江苏卫视', '东方卫视', '北京卫视', '广东卫视']
    have = [k for k in key_channels if k in lines_json]

    stats = {
        'generated_at': time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime()),
        'source': SRC_URL,
        'entries_in_source': len(recs),
        'unique_urls': len(urls),
        'playable': len(good),
        'playable_pct': round(len(good) / max(len(urls), 1) * 100, 1),
        'channels': len(lines_json),
        'channels_with_backup': sum(1 for v in lines_json.values() if len(v) >= 2),
        'line_count_distribution': dict(sorted(dist.items())),
        'key_channels_present': have,
        'key_channels_missing': [k for k in key_channels if k not in lines_json],
        'runtime_seconds': round(time.time() - t0, 1),
    }
    with open(os.path.join(OUT_DIR, 'stats.json'), 'w', encoding='utf-8') as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)

    log(f'[6/6] 完成')
    log(f'  频道数        : {stats["channels"]}')
    log(f'  每频道线路分布: {stats["line_count_distribution"]}')
    log(f'  主流频道      : {len(have)}/{len(key_channels)} 就绪')
    if stats['key_channels_missing']:
        log(f'  缺失          : {stats["key_channels_missing"]}')
    log(f'  耗时          : {stats["runtime_seconds"]}s')


if __name__ == '__main__':
    main()
