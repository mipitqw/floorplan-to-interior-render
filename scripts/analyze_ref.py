#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""参考图色彩量化：抽主色 → 按 631 分角色 → 出调色板图 + Markdown 表。

只做「能从像素里客观算出来」的部分：色彩构成、明度、饱和度、冷暖。
家具形制 / 墙面材料 / 地面材料 / 配饰类型 这些必须靠看图判断，交给 ViewImage。

用法：
    python analyze_ref.py --src 00_参考图/ref.png --out 00_参考图/_调色板.png
    python analyze_ref.py --src ref.jpg --md 00_参考图/_色彩.md --json ref.json

输出：
    - stdout 的 Markdown 表（直接贴进《参考图分析.md》）
    - --out 指定的调色板图（给人看，也是后续核对的锚）
    - --json 指定的机器可读结果
"""

import argparse
import json
import sys
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    sys.exit("需要 Pillow：pip install pillow")

FONT_CANDIDATES = [
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
]


def load_font(size):
    for p in FONT_CANDIDATES:
        if Path(p).exists():
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                continue
    return ImageFont.load_default()


# ---------- 颜色工具 ----------

def rgb_to_hsl(r, g, b):
    r, g, b = r / 255.0, g / 255.0, b / 255.0
    mx, mn = max(r, g, b), min(r, g, b)
    l = (mx + mn) / 2.0
    if mx == mn:
        return 0.0, l, 0.0
    d = mx - mn
    s = d / (2.0 - mx - mn) if l > 0.5 else d / (mx + mn)
    if mx == r:
        h = ((g - b) / d) % 6
    elif mx == g:
        h = (b - r) / d + 2
    else:
        h = (r - g) / d + 4
    return h * 60.0, l, s


def hue_name(h):
    if h < 15 or h >= 345:
        return "红"
    if h < 40:
        return "橙"
    if h < 65:
        return "黄"
    if h < 90:
        return "黄绿"
    if h < 150:
        return "绿"
    if h < 195:
        return "青"
    if h < 255:
        return "蓝"
    if h < 290:
        return "紫"
    return "洋红"


def describe(rgb):
    h, l, s = rgb_to_hsl(*rgb)
    if s < 0.08:
        tone = "中性灰"
    elif s < 0.20:
        tone = "淡"
    elif s < 0.42:
        tone = "中饱和"
    else:
        tone = "高饱和"
    if l < 0.22:
        light = "深"
    elif l < 0.38:
        light = "暗"
    elif l < 0.60:
        light = "中明"
    elif l < 0.80:
        light = "浅"
    else:
        light = "近白"
    if s < 0.08:
        return f"{light}{tone}"
    return f"{light}{tone}{hue_name(h)}"


def hexof(rgb):
    return "#%02X%02X%02X" % tuple(int(round(v)) for v in rgb)


# ---------- 聚类 ----------

def cluster_colors(im, sample=128, step=12, max_colors=8, merge_dist=26):
    """把图缩到 sample 边长，按 step 量化后聚类，返回 [(rgb, pct), ...] 降序。"""
    small = im.convert("RGB").resize((sample, sample), Image.BILINEAR)
    raw_bytes = small.tobytes()          # 稳定的字节序列，避免 getdata 弃用警告
    buckets = {}
    total = 0
    for i in range(0, len(raw_bytes), 3):
        r, g, b = raw_bytes[i], raw_bytes[i + 1], raw_bytes[i + 2]
        key = (r // step, g // step, b // step)
        acc = buckets.get(key)
        if acc is None:
            buckets[key] = [1, r, g, b]
        else:
            acc[0] += 1
            acc[1] += r
            acc[2] += g
            acc[3] += b
        total += 1

    raw = []
    for cnt, sr, sg, sb in buckets.values():
        raw.append([cnt, sr / cnt, sg / cnt, sb / cnt])
    raw.sort(key=lambda x: -x[0])

    # 贪心合并相近色
    merged = []
    for cnt, r, g, b in raw:
        placed = False
        for m in merged:
            d = ((m[1] - r) ** 2 + (m[2] - g) ** 2 + (m[3] - b) ** 2) ** 0.5
            if d <= merge_dist:
                nc = m[0] + cnt
                m[1] = (m[1] * m[0] + r * cnt) / nc
                m[2] = (m[2] * m[0] + g * cnt) / nc
                m[3] = (m[3] * m[0] + b * cnt) / nc
                m[0] = nc
                placed = True
                break
        if not placed:
            merged.append([cnt, r, g, b])

    merged.sort(key=lambda x: -x[0])
    merged = merged[:max_colors]
    return [((m[1], m[2], m[3]), m[0] / total) for m in merged]


def assign_roles(clusters):
    """按「明度定底色、饱和度定点缀」分角色。

    照片里面积最大的常常是地板和家具，不是墙面——纯按占比切 631 会把地板当底色。
    所以：
      底色 = 明度最高的那批（墙/顶/浅色大面），累计到约 55%
      点缀 = 占比小但饱和度高（或与底色色相差得远）的 1~2 个
      主色 = 其余（家具、地板、软包）
    """
    items = []
    for rgb, pct in clusters:
        h, l, s = rgb_to_hsl(*rgb)
        items.append({"rgb": rgb, "pct": pct, "h": h, "l": l, "s": s})

    n = len(items)
    role = [None] * n

    # 1) 底色：明度 >= 0.62 的按占比降序，累计到 55% 停
    light_idx = sorted([i for i in range(n) if items[i]["l"] >= 0.62],
                       key=lambda i: -items[i]["pct"])
    cum = 0.0
    for i in light_idx:
        role[i] = "底色"
        cum += items[i]["pct"]
        if cum >= 0.55:
            break
    # 一个浅色都没有（暗调参考图）→ 拿最亮的那个当底色
    if all(r is None for r in role):
        role[max(range(n), key=lambda i: items[i]["l"])] = "底色"

    # 2) 点缀：占比 <= 12%、饱和够高、且不是近乎全黑（照片里的电视/阴影不算跳色）
    accent_pool = [i for i in range(n)
                   if role[i] is None
                   and items[i]["pct"] <= 0.12
                   and items[i]["s"] >= 0.30
                   and 0.20 <= items[i]["l"] <= 0.82]
    accent_pool.sort(key=lambda i: -(items[i]["s"] * (items[i]["pct"] ** 0.5)))
    for i in accent_pool[:2]:
        role[i] = "点缀"

    # 3) 其余归主色
    for i in range(n):
        if role[i] is None:
            role[i] = "主色"

    out = []
    for i, it in enumerate(items):
        out.append({
            "hex": hexof(it["rgb"]),
            "rgb": [int(round(v)) for v in it["rgb"]],
            "pct": round(it["pct"] * 100, 1),
            "h": round(it["h"]), "l": round(it["l"] * 100), "s": round(it["s"] * 100),
            "desc": describe(it["rgb"]),
            "role": role[i],
        })
    return out


def overall_stats(im):
    small = im.convert("RGB").resize((64, 64), Image.BILINEAR)
    buf = small.tobytes()
    n = len(buf) // 3
    sr = sg = sb = 0
    for i in range(0, len(buf), 3):
        sr += buf[i]
        sg += buf[i + 1]
        sb += buf[i + 2]
    mr, mg, mb = sr / n, sg / n, sb / n
    _, l, s = rgb_to_hsl(mr, mg, mb)
    return {
        "mean_rgb": [round(mr), round(mg), round(mb)],
        "luma": round(l * 100),
        "sat": round(s * 100),
        "warm": round(mr - mb),
    }


def temperature_label(warm):
    if warm >= 12:
        return f"偏暖（R−B = +{warm}）"
    if warm <= -12:
        return f"偏冷（R−B = {warm}）"
    return f"中性（R−B = {warm:+d}）"


def brightness_label(l):
    if l >= 75:
        return f"高明度（{l}%）"
    if l >= 55:
        return f"中高明度（{l}%）"
    if l >= 35:
        return f"中低明度（{l}%）"
    return f"低明度（{l}%，偏暗）"


def saturation_label(s):
    if s <= 12:
        return f"极低饱和（{s}%）"
    if s <= 25:
        return f"低饱和（{s}%）"
    if s <= 45:
        return f"中饱和（{s}%）"
    return f"高饱和（{s}%）"


# ---------- 输出 ----------

def render_palette(roles, stats, out_path, title=""):
    W, H = 1200, 300
    pad = 28
    im = Image.new("RGB", (W, H), (250, 250, 248))
    d = ImageDraw.Draw(im)
    f_title = load_font(26)
    f_hex = load_font(20)
    f_small = load_font(17)

    if title:
        d.text((pad, 14), title, font=f_title, fill=(30, 30, 30))

    n = max(1, len(roles))
    gap = 10
    sw = (W - pad * 2 - gap * (n - 1)) / n
    top = 56
    sh = 130
    for i, c in enumerate(roles):
        x0 = pad + i * (sw + gap)
        x1 = x0 + sw
        d.rectangle([x0, top, x1, top + sh], fill=tuple(c["rgb"]),
                    outline=(210, 208, 204))
        # 文字用反色，保证可读
        r, g, b = c["rgb"]
        ink = (25, 25, 25) if (0.299 * r + 0.587 * g + 0.114 * b) > 150 else (245, 245, 245)
        d.text((x0 + 8, top + 8), c["role"], font=f_small, fill=ink)
        d.text((x0 + 8, top + sh - 30), f'{c["pct"]}%', font=f_small, fill=ink)
        d.text((x0 + 8, top + sh + 8), c["hex"], font=f_hex, fill=(40, 40, 40))
        d.text((x0 + 8, top + sh + 34), c["desc"], font=f_small, fill=(90, 90, 90))

    d.text((pad, H - 26),
           f'{temperature_label(stats["warm"])} · {brightness_label(stats["luma"])} · {saturation_label(stats["sat"])}',
           font=f_small, fill=(110, 110, 110))

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    im.save(out_path, "PNG")
    return out_path


def to_markdown(roles, stats, src_name=""):
    lines = []
    if src_name:
        lines.append(f"### 色彩构成（量化自 `{src_name}`）\n")
    else:
        lines.append("### 色彩构成（量化）\n")
    lines.append(f'整体：{temperature_label(stats["warm"])}、'
                 f'{brightness_label(stats["luma"])}、{saturation_label(stats["sat"])}。\n')
    lines.append("| 角色 | 色值 | 占比 | 明度 | 饱和 | 描述 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for c in roles:
        lines.append(f'| {c["role"]} | `{c["hex"]}` | {c["pct"]}% | {c["l"]}% | {c["s"]}% | {c["desc"]} |')
    lines.append("")

    base = [c["hex"] for c in roles if c["role"] == "底色"]
    main = [c["hex"] for c in roles if c["role"] == "主色"]
    accent = [c["hex"] for c in roles if c["role"] == "点缀"]
    lines.append("**631 落位建议**：")
    lines.append(f'- 底色 60%（墙/顶/浅色大面）：{" ".join(base) if base else "（未分离出，用近白或浅米补）"}')
    lines.append(f'- 主色 30%（家具/地板/软包）：{" ".join(main) if main else "（未分离出，从风格清单补）"}')
    lines.append(f'- 点缀 10%（抱枕/挂画/花器）：{" ".join(accent) if accent else "（无低占比跳色 → 从风格清单取 1 个）"}')
    if not accent:
        lines.append("\n> 参考图没有可辨识的跳色。**点缀色必须从 `style-list.md` 补 1 个**，否则画面会平。")
    lines.append("\n> 角色是按「明度定底色、饱和度定点缀」推出来的，不是看图分的。"
                 "照片里地板常占最大面积但不等于底色，**最终以你看图判断为准**，"
                 "拿不准就把这张调色板和参考图并排看一遍。")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="参考图色彩量化（抽主色 + 631 分角色）")
    ap.add_argument("--src", required=True, help="参考图路径")
    ap.add_argument("--out", help="调色板图输出路径（png）")
    ap.add_argument("--md", help="Markdown 表输出路径（可选，同时打到 stdout）")
    ap.add_argument("--json", dest="json_path", help="机器可读结果输出路径")
    ap.add_argument("--colors", type=int, default=6, help="最多保留几个主色（默认 6）")
    ap.add_argument("--title", default="", help="调色板图标题")
    a = ap.parse_args()

    src = Path(a.src)
    if not src.exists():
        sys.exit(f"找不到文件：{src}")

    try:
        im = Image.open(src)
        im.load()
    except Exception as e:
        sys.exit(f"读图失败：{e}")

    clusters = cluster_colors(im, max_colors=a.colors)
    roles = assign_roles(clusters)
    stats = overall_stats(im)

    md = to_markdown(roles, stats, src.name)
    print(md)

    if a.md:
        Path(a.md).parent.mkdir(parents=True, exist_ok=True)
        Path(a.md).write_text(md + "\n", encoding="utf-8")
        print(f"\n→ Markdown 已写入 {a.md}", file=sys.stderr)

    if a.out:
        title = a.title or src.name
        p = render_palette(roles, stats, a.out, title=title)
        print(f"→ 调色板图已写入 {p}", file=sys.stderr)

    if a.json_path:
        payload = {
            "source": str(src),
            "size": list(im.size),
            "overall": stats,
            "colors": roles,
        }
        Path(a.json_path).parent.mkdir(parents=True, exist_ok=True)
        Path(a.json_path).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"→ JSON 已写入 {a.json_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
