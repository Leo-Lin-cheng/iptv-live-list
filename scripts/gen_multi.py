"""从 channels.json 生成多线路 m3u（同名条目，依赖 my-tv 的自动合并）"""
import json, os

# 兼容本地与 CI：用脚本位置推导仓库根目录
HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(os.path.dirname(HERE))
d = json.load(open('channels.json', encoding='utf-8'))

lines = ['#EXTM3U']
n = 0
for e in d:
    for u in e['uris']:
        lines.append(f'#EXTINF:-1 tvg-chno="{e["number"]}" tvg-name="{e["name"]}" '
                     f'tvg-logo="{e["logo"]}" group-title="{e["group"]}",{e["name"]}')
        lines.append(u)
        n += 1

open('live_multi.m3u', 'w', encoding='utf-8', newline='\n').write('\n'.join(lines) + '\n')
print(f'频道 {len(d)} 个，条目 {n} 条')
print("前 8 行:")
for ln in lines[:8]:
    print("  ", ln[:120])
