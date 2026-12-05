"""从 live_orig.m3u 去重生成每频道一条的版本（给 Kodi 用）"""
import re, os

os.chdir("E:/20261204_智能电视免费直播项目/iptv-cloud")
src = 'live_orig.m3u'
lines = open(src, encoding='utf-8', errors='replace').read().splitlines()

out = ['#EXTM3U']
seen = set()
i = 0
n_in = n_out = 0
while i < len(lines):
    ln = lines[i]
    if ln.startswith('#EXTINF') and i + 1 < len(lines):
        n_in += 1
        url = lines[i + 1].strip()
        m = re.search(r'tvg-name="([^"]*)"', ln)
        name = m.group(1).strip() if m else ''
        if name not in seen and url.startswith('http'):
            seen.add(name)
            out.append(ln)
            out.append(url)
            n_out += 1
        i += 2
    else:
        i += 1

open('live_orig_single.m3u', 'w', encoding='utf-8', newline='\n').write('\n'.join(out) + '\n')
print(f"输入条目 {n_in} → 去重后 {n_out} 个频道")
print("前 6 行:")
for l in out[:6]:
    print("  ", l[:110])
