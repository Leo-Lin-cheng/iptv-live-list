#!/usr/bin/env python3
"""
IPTV 直播源云端处理 v2

相比 v1 的三项改进：
  1. 【合并多个源池】单一源池里央视/卫视 20 条线路中 19 条在美加服务器，
     从移动宽带访问丢包 20-40% → 卡顿。合并多池后主流频道能凑到国内线路。
  2. 【国内线路优先】按 IP 归属排序，国内源（延迟低、不丢包）排前面。
  3. 【一频道多线路】输出 my-tv 原生 JSON（uris 数组），
     播放失败时自动切下一条，不需要用户手动换台。

输出：
  live.m3u        每频道 1 条（给 Tiviate 等普通播放器）
  channels.json   每频道最多 4 条线路（给 my-tv，自动切换）
  stats.json      统计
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
WORKERS = int(os.environ.get('WORKERS', '28'))
SEG_TIMEOUT = int(os.environ.get('SEG_TIMEOUT', '9'))
MAX_TRY_PER_CH = int(os.environ.get('MAX_TRY_PER_CH', '6'))   # 每频道最多测几条
MAX_URIS = int(os.environ.get('MAX_URIS', '4'))               # JSON 里每频道最多几条

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

POOLS = [
    ('CCSH',      'https://raw.githubusercontent.com/CCSH/IPTV/refs/heads/main/live.m3u'),
    ('vbskycn',   'https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv4.m3u'),
    ('Guovin',    'https://raw.githubusercontent.com/Guovin/iptv-api/gd/output/result.m3u'),
    ('ssili126',  'https://raw.githubusercontent.com/ssili126/tv/main/itvlist.m3u'),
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

SKIP_GROUPS = {'更新时间', '港澳台', '游戏频道', 'MTV'}

# 分组归一化（my-tv 的 group 字段）
GROUP_MAP = [
    (('央视',), '央视'),
    (('卫视',), '卫视'),
    (('电影',), '电影'),
    (('电视剧',), '电视剧'),
    (('体育',), '体育'),
    (('儿童', '少儿'), '少儿'),
]


def log(m):
    print(m, flush=True)


def http_get(url, timeout=10, headers=None, rng=None):
    """返回 (body, final_url, status)。优先 curl。"""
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


def verify(url):
    """返回 (ok, final_url, reason)"""
    body, final, st = http_get(url, 10)
    if not body or b'#EXTM3U' not in body[:400]:
        body, final, st = http_get(url, 10, {'Referer': 'http://www.baidu.com/'})
    if not body or b'#EXTM3U' not in body[:400]:
        return False, None, f'no_manifest({st})'

    text = body.decode('utf-8', 'replace')
    segs = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith('#')]
    if not segs:
        return False, None, 'no_segment'

    seg = urllib.parse.urljoin(final, segs[-1])
    data, _, s2 = http_get(seg, SEG_TIMEOUT,
                           {'Referer': 'http://www.baidu.com/'}, 'bytes=0-300')
    if not data:
        data, _, s2 = http_get(seg, SEG_TIMEOUT, rng='bytes=0-300')
    if len(data) > 80 and data[:1] == b'\x47':
        return True, final, 'ok'
    if data[:1] == b'<':
        return False, None, 'html'
    return False, None, f'seg({s2},{len(data)}B)'


def parse_pool(text):
    """→ {channel_name: {'group': str, 'logo': str, 'urls': set()}}"""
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
        if group in SKIP_GROUPS or not name:
            continue
        logo = re.search(r'tvg-logo="([^"]*)"', ln)
        rec = out.setdefault(name, {'group': group, 'logo': '', 'urls': set()})
        if not rec['logo'] and logo:
            rec['logo'] = logo.group(1).strip()
        if not rec['group'] and group:
            rec['group'] = group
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
    """批量 IP → 国家代码（ip-api 免费批量接口）"""
    g = {}
    ips = list(dict.fromkeys([i for i in ips if i]))
    for i in range(0, len(ips), 100):
        batch = ips[i:i + 100]
        payload = json.dumps([{'query': x, 'fields': 'query,countryCode'} for x in batch])
        ok = False
        for attempt in range(2):
            try:
                r = subprocess.run([CURL, '-s', '--max-time', '25', '-X', 'POST',
                                    '-H', 'Content-Type: application/json',
                                    '--data-binary', payload, 'http://ip-api.com/batch'],
                                   capture_output=True, timeout=35)
                arr = json.loads(r.stdout.decode('utf-8', 'replace') or '[]')
                for it in arr:
                    if it.get('query'):
                        g[it['query']] = it.get('countryCode') or '?'
                ok = True
                break
            except Exception:
                time.sleep(3)
        if not ok:
            log(f'  ⚠️ 地理查询批次失败（{len(batch)} 个 IP）')
        time.sleep(4.2)      # 免费接口限流
    return g


def norm_group(g, name):
    if name in CCTV_ORDER:
        return '央视'
    if name in SAT_ORDER or name.endswith('卫视'):
        return '卫视'
    for keys, label in GROUP_MAP:
        if any(k in g for k in keys):
            return label
    return g or '其他'


def sort_key(name, group):
    if name in CCTV_ORDER:
        return (0, CCTV_ORDER.index(name), name)
    if name in SAT_ORDER:
        return (1, SAT_ORDER.index(name), name)
    if '央视' in group:
        return (2, 999, name)
    if '卫视' in group:
        return (3, 999, name)
    return (4, 999, name)


def channel_worker(item):
    """单个频道：按 CN 优先后逐条验证，拿到 MAX_URIS 条即停"""
    name, rec, geo, cn_set = item
    host_of = {}
    cand = []
    for u in rec['urls']:
        m = re.match(r'https?://([^/:]+)', u)
        if not m:
            continue
        h = m.group(1)
        ip = ip_of(h)
        cc = geo.get(ip, '?') if ip else '?'
        host_of[u] = (h, cc)
        cand.append((0 if cc == 'CN' else 1, u))

    # 国内线路优先；同优先级内保持稳定顺序
    cand.sort(key=lambda x: (x[0], x[1]))

    good = []
    tried = 0
    seen_final = set()      # 不同原始源可能 302 到同一个最终地址，必须去重
    for prio, u in cand:
        if tried >= MAX_TRY_PER_CH or len(good) >= MAX_URIS:
            break
        tried += 1
        ok, final, why = verify(u)
        if ok and final not in seen_final:
            seen_final.add(final)
            h, cc = host_of[u]
            good.append({'url': final, 'country': cc, 'host': h})

    return name, rec, good, tried


def main():
    t0 = time.time()
    log(f'[1/6] 拉取 {len(POOLS)} 个源池')
    merged = {}
    for label, url in POOLS:
        body, _, st = http_get(url, 60)
        txt = body.decode('utf-8', 'replace') if body else ''
        if '#EXTM3U' not in txt[:400]:
            log(f'  ✗ {label:10s} 失败 (status={st})')
            continue
        ch = parse_pool(txt)
        for name, rec in ch.items():
            if name not in merged:
                merged[name] = {'group': rec['group'], 'logo': rec['logo'],
                                'urls': set(rec['urls'])}
            else:
                merged[name]['urls'] |= rec['urls']
                if not merged[name]['logo'] and rec['logo']:
                    merged[name]['logo'] = rec['logo']
        log(f'  ✓ {label:10s} {len(ch):>4} 频道')
    log(f'  合并后 {len(merged)} 个频道')

    log('[2/6] 解析主机归属')
    hosts = set()
    for rec in merged.values():
        for u in rec['urls']:
            m = re.match(r'https?://([^/:]+)', u)
            if m:
                hosts.add(m.group(1))
    ips = [ip_of(h) for h in hosts]
    geo = geo_lookup(ips)
    cn_ips = {ip for ip, cc in geo.items() if cc == 'CN'}
    cn_hosts = {h for h in hosts if ip_of(h) in cn_ips}
    log(f'  主机 {len(hosts)} 个，其中中国大陆 {len(cn_hosts)} 个')

    # 只保留有价值的分组，减少无用验证
    keep = {}
    for name, rec in merged.items():
        if rec['group'] in SKIP_GROUPS:
            continue
        keep[name] = rec

    # 调试开关：只处理主流频道，用于快速验证质量
    if os.environ.get('ONLY_KEY') == '1':
        keynames = set(CCTV_ORDER) | set(SAT_ORDER)
        keep = {n: r for n, r in keep.items() if n in keynames}
        log(f'  [ONLY_KEY] 只处理主流频道')

    log(f'  待处理频道 {len(keep)}')

    log(f'[3/6] 逐频道验证（{WORKERS} 并发，每频道最多试 {MAX_TRY_PER_CH} 条）')
    items = [(n, r, geo, cn_hosts) for n, r in keep.items()]
    results = {}

    batch = 120
    for i in range(0, len(items), batch):
        chunk = items[i:i + batch]
        try:
            with ThreadPoolExecutor(max_workers=WORKERS) as ex:
                for name, rec, good, tried in ex.map(channel_worker, chunk):
                    results[name] = (rec, good, tried)
        except Exception as e:
            log(f'  批次异常: {e}')
        ok = sum(1 for v in results.values() if v[1])
        log(f'  {len(results)}/{len(items)}  有可用线路 {ok}  {time.time()-t0:.0f}s')

    log(f'[4/6] 生成输出')

    # 排序
    ordered = sorted(results.items(),
                     key=lambda kv: sort_key(kv[0], kv[1][0]['group']))

    # live.m3u：每频道 1 条
    m3u = [f'#EXTM3U x-tvg-url="{EPG_URL}"']
    # channels.json：my-tv 格式
    js = []
    chno = 1
    total_uris = 0
    cn_line_channels = 0
    no_line = []

    for name, (rec, good, tried) in ordered:
        if not good:
            no_line.append(name)
            continue
        group = norm_group(rec['group'], name)
        logo = rec['logo']
        best = good[0]

        m3u.append(f'#EXTINF:-1 tvg-chno="{chno}" tvg-name="{name}" '
                   f'tvg-logo="{logo}" group-title="{group}",{name}')
        m3u.append(best['url'])

        uris = [g['url'] for g in good]
        total_uris += len(uris)
        if any(g['country'] == 'CN' for g in good):
            cn_line_channels += 1
        js.append({
            'group': group,
            'name': name,
            'title': name,
            'logo': logo,
            'number': f'{chno:03d}',
            'uris': uris,
        })
        chno += 1

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, 'live.m3u'), 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(m3u) + '\n')
    with open(os.path.join(OUT_DIR, 'channels.json'), 'w', encoding='utf-8') as f:
        json.dump(js, f, ensure_ascii=False, indent=1)

    dist = defaultdict(int)
    for e in js:
        dist[len(e['uris'])] += 1

    key = CCTV_ORDER[:18] + ['湖南卫视', '浙江卫视', '江苏卫视', '东方卫视',
                             '北京卫视', '广东卫视']
    present = {e['name'] for e in js}
    cn_of_key = {}
    for name, (rec, good, tried) in results.items():
        if name in present and any(g['country'] == 'CN' for g in good):
            cn_of_key[name] = True

    stats = {
        'generated_at': time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime()),
        'pools': [p[0] for p in POOLS],
        'channels_in_pool': len(merged),
        'channels_output': len(js),
        'channels_no_line': len(no_line),
        'cn_hosts': len(cn_hosts),
        'channels_with_cn_line': cn_line_channels,
        'uris_distribution': dict(sorted(dist.items())),
        'total_uris': total_uris,
        'key_channels_present': [k for k in key if k in present],
        'key_channels_missing': [k for k in key if k not in present],
        'key_channels_with_cn': [k for k in key if cn_of_key.get(k)],
        'runtime_seconds': round(time.time() - t0, 1),
    }
    with open(os.path.join(OUT_DIR, 'stats.json'), 'w', encoding='utf-8') as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)

    log(f'[5/6] 输出完成')
    log(f'  频道数            : {len(js)}')
    log(f'  线路分布          : {dict(sorted(dist.items()))}')
    log(f'  总线路数          : {total_uris}')
    log(f'  含国内线路的频道  : {cn_line_channels}')
    log(f'  主流频道          : {len(stats["key_channels_present"])}/{len(key)}')
    log(f'  主流频道含国内源  : {len(stats["key_channels_with_cn"])}/{len(key)}')
    if stats['key_channels_with_cn']:
        log(f'    → {stats["key_channels_with_cn"][:12]}')
    log(f'[6/6] 耗时 {stats["runtime_seconds"]}s')


if __name__ == '__main__':
    main()
