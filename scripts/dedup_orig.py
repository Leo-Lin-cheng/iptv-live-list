#!/usr/bin/env python3
"""
从 live_orig.m3u 去重生成每频道一条的版本（给 Kodi 用）

注意：不要硬编码路径。在 GitHub Actions 里工作目录就是仓库根目录，
本地跑时也要能从仓库根目录执行。
"""
import re
import os

# 用脚本自身位置推导仓库根目录，兼容本地和 CI
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)          # scripts/ 的上一级
os.chdir(ROOT)

SRC = 'live_orig.m3u'
DST = 'live_orig_single.m3u'

if not os.path.exists(SRC):
    print(f'[dedup] 跳过：{SRC} 不存在（上一步可能失败）')
    raise SystemExit(0)

lines = open(SRC, encoding='utf-8', errors='replace').read().splitlines()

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
        if name and name not in seen and url.startswith('http'):
            seen.add(name)
            out.append(ln)
            out.append(url)
            n_out += 1
        i += 2
    else:
        i += 1

if n_out == 0:
    print(f'[dedup] 警告：输入 {n_in} 条但输出 0 条，保留原有文件不动')
    raise SystemExit(0)

with open(DST, 'w', encoding='utf-8', newline='\n') as f:
    f.write('\n'.join(out) + '\n')

print(f'[dedup] 输入 {n_in} 条 → 去重后 {n_out} 个频道')
