#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 rooms.json + 户型平面图算出每个空间的结构事实，产出「结构卡」。

为什么要有这个脚本：
    模型不知道你家的客厅是 4.2x3.1 还是 3.6x3.6。提示词里只写「客厅」，
    它会按"平均房间"出图——于是细长客厅被画成方正、横厅被画成竖厅，
    家具尺度跟着一起错。把开间:进深算出来写进提示词，是成本最低的纠偏手段。

用法：
    # 只知道相对比例（不填总宽，最常用）
    python structure_brief.py --rooms 05_全景/rooms.json --plan 00_原图/plan.png \
        --out 01_拆解/03_结构卡.md

    # 知道户型总宽（米），能一并算出实际开间/进深/面积与家具占比
    python structure_brief.py --rooms rooms.json --plan plan.png \
        --out 01_拆解/03_结构卡.md --total-width 10.8 --ceiling 2.85

    # 直接吐出可粘进清单的 struct 字段
    python structure_brief.py ... --json 01_拆解/03_结构卡.json

输出：
    *.md    给人和 agent 看的结构卡（表格 + 逐间锚句 + 待填槽位）
    *.json  {"rooms":[{"name","ratio","struct",...}]}，struct 即结构锚句
"""

import argparse
import json
import math
import sys
from pathlib import Path

# 主家具的标准宽度（米），用来算「占该墙多少」——模型对相对占比比绝对米数敏感
FURNITURE = [
    (("客厅", "起居"), "三人沙发", 2.20, "开间"),
    (("客厅", "起居"), "电视柜", 1.80, "开间"),
    (("餐厅",), "六人餐桌", 1.60, "开间"),
    (("主卧", "卧室"), "双人床", 1.80, "开间"),
    (("次卧", "书房"), "单人床", 1.20, "开间"),
    (("厨房",), "橱柜", 0.0, "长边"),
    (("卫生间", "卫浴"), "台盆柜", 1.00, "开间"),
    (("阳台",), "洗烘机并排", 1.20, "开间"),
]

SHAPES = [
    (1.35, "横向长条"),
    (1.12, "略偏横"),
    (0.89, "近方正"),
    (0.74, "略偏纵"),
    (0.00, "纵向长条"),
]


def die(msg, code=1):
    print(f"错误：{msg}", file=sys.stderr)
    sys.exit(code)


def warn(msg):
    print(f"⚠ {msg}")


def load_rooms(path):
    p = Path(path)
    if not p.exists():
        die(f"房间清单不存在：{p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        die(f"房间清单不是合法 JSON：{e}")
    if isinstance(data, dict):
        data = data.get("rooms") or []
    rooms = []
    for i, r in enumerate(data):
        name = (r.get("name") or "").strip() or f"空间{i + 1}"
        try:
            x, y = float(r["x"]), float(r["y"])
            w, h = float(r["w"]), float(r["h"])
        except (KeyError, TypeError, ValueError):
            die(f"「{name}」缺 x/y/w/h（本脚本要坐标才能算比例）")
        if w <= 0 or h <= 0:
            die(f"「{name}」的 w/h 必须大于 0")
        rooms.append({"name": name, "x": x, "y": y, "w": w, "h": h})
    if not rooms:
        die("清单里没有房间")
    return rooms


def plan_size(path):
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        warn(f"平面图不存在，跳过画幅校正：{p}")
        return None
    try:
        from PIL import Image
    except ImportError:
        warn("没装 Pillow，跳过画幅校正（比例会偏，建议 pip install pillow）")
        return None
    with Image.open(p) as im:
        return im.size


def shape_word(ratio):
    for th, word in SHAPES:
        if ratio >= th:
            return word
    return SHAPES[-1][1]


def bearing(cx, cy):
    hx = "左" if cx < 0.38 else ("右" if cx > 0.62 else "中")
    vy = "上" if cy < 0.38 else ("下" if cy > 0.62 else "中")
    if hx == "中" and vy == "中":
        return "中央"
    if hx == "中":
        return f"{vy}部居中"
    if vy == "中":
        return f"{hx}侧居中"
    return f"{hx}{vy}角"


def gap(a, b):
    """两框之间的水平/垂直间隙（负数表示重叠）。"""
    ax2, ay2 = a["x"] + a["w"], a["y"] + a["h"]
    bx2, by2 = b["x"] + b["w"], b["y"] + b["h"]
    ox = min(ax2, bx2) - max(a["x"], b["x"])
    oy = min(ay2, by2) - max(a["y"], b["y"])
    return ox, oy


def neighbours(rooms, idx, tol=0.035, min_overlap=0.10):
    me = rooms[idx]
    out = []
    for j, o in enumerate(rooms):
        if j == idx:
            continue
        ox, oy = gap(me, o)
        # 竖着挨着：水平有重叠、垂直几乎贴合
        if ox >= min_overlap and abs(oy) <= tol:
            out.append((o["name"], "上下"))
        # 横着挨着：垂直有重叠、水平几乎贴合
        elif oy >= min_overlap and abs(ox) <= tol:
            out.append((o["name"], "左右"))
    return out


def fmt(v, nd=2):
    return f"{v:.{nd}f}".rstrip("0").rstrip(".")


def build(rooms, psize, total_width, ceiling, dims=False):
    W, H = psize if psize else (1.0, 1.0)
    scale = (total_width / W) if (psize and total_width) else None
    items = []
    for i, r in enumerate(rooms):
        px_w = r["w"] * W
        px_h = r["h"] * H
        ratio = px_w / px_h          # 开间 / 进深
        deep_per_wide = 1.0 / ratio  # 进深 / 开间 → 写成 1:X
        shape = shape_word(ratio)
        area_share = r["w"] * r["h"]
        item = {
            "name": r["name"],
            "ratio": round(ratio, 3),
            "deep_per_wide": round(deep_per_wide, 2),
            "shape": shape,
            "area_share": round(area_share, 4),
            "bearing": bearing(r["x"] + r["w"] / 2, r["y"] + r["h"] / 2),
            "neighbours": [n for n, _ in neighbours(rooms, i)],
            "long_side": "横向" if ratio >= 1 else "纵向",
            "wide_m": None, "deep_m": None, "area_m2": None,
            "furniture": [],
        }
        if scale:
            item["wide_m"] = round(px_w * scale, 2)
            item["deep_m"] = round(px_h * scale, 2)
            item["area_m2"] = round(item["wide_m"] * item["deep_m"], 1)
            for keys, piece, fw, basis in FURNITURE:
                if not any(k in r["name"] for k in keys):
                    continue
                span = item["wide_m"] if basis == "开间" else max(item["wide_m"], item["deep_m"])
                if piece == "橱柜":
                    item["furniture"].append({"piece": piece, "m": span, "share": None})
                elif fw and span:
                    item["furniture"].append({
                        "piece": piece, "m": fw, "share": round(fw / span, 2)})
        items.append(item)

    for it in items:
        it["struct"] = anchor(it, dims)
    return items


def anchor(it, dims=False):
    """结构锚句：塞进提示词首句之后，32~36 字，只放可核对的事实。

    默认只给比例，不给米数——比例才是模型能用的信号。
    层高**不进锚句**：塞进来会顶到 40 字以上，把整段挤爆；
    改成第 4 段写「层高2.85m、门高2.1m」，有门做参照，效果一样且更省字。
    """
    s = f"{it['name']}开间:进深≈1:{fmt(it['deep_per_wide'])}"
    if dims and it["wide_m"]:
        s += f"（{fmt(it['wide_m'])}×{fmt(it['deep_m'])}m）"
    s += f"，{it['shape']}，门在⟨门位⟩，⟨窗位⟩墙⟨窗型⟩。"
    return s


def render_md(items, args, psize):
    L = []
    L.append("# 结构卡（写进提示词前的硬事实）\n")
    src = f"`{args.rooms}`"
    L.append(f"- 来源：{src}")
    if psize:
        L.append(f"- 平面图画幅：{psize[0]}×{psize[1]}px（比例已按画幅校正）")
    else:
        L.append("- 平面图画幅：**未知**，比例未校正，只可作粗参考")
    if args.total_width:
        L.append(f"- 户型总宽：{fmt(args.total_width)}m → 可换算实际开间/进深")
    else:
        L.append("- 户型总宽：**未提供** → 只给相对比例，不给米数")
    if args.ceiling:
        L.append(f"- 层高：{fmt(args.ceiling)}m")
    L.append("")

    L.append("## 一、逐间结构事实\n")
    L.append("| 空间 | 开间:进深 | 形态 | 长边 | 位置 | 相邻 | 面积占比 | 实际尺寸 |")
    L.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for it in items:
        size = f"{fmt(it['wide_m'])}×{fmt(it['deep_m'])}m / {it['area_m2']}㎡" if it["wide_m"] else "—"
        L.append("| {} | 1:{} | {} | {} | {} | {} | {:.1f}% | {} |".format(
            it["name"], fmt(it["deep_per_wide"]), it["shape"], it["long_side"],
            it["bearing"], "、".join(it["neighbours"]) or "—",
            it["area_share"] * 100, size))
    L.append("")

    L.append("## 二、结构锚句（填完槽位再粘进提示词）\n")
    L.append("槽位说明：`⟨门位⟩` 写「东墙偏北 / 南墙正中 / 西北角」这种；"
             "`⟨窗位⟩` 写「南 / 北 / 东 / 西 / 无窗」；"
             "`⟨窗型⟩` 写「整面落地窗 / 一扇平开窗 / 飘窗 / 无窗」。\n")
    for it in items:
        L.append(f"**{it['name']}**\n")
        L.append("```")
        L.append(it["struct"])
        L.append("```")
        L.append(f"- 字数 {len(it['struct'])}（目标 ≤40；超了先删「形态」二字）")
        L.append("- 脚本会把它插在**首句之后、机位句之前**（结构权重给最高），别拆开")
        if it["long_side"] == "横向":
            L.append(f"- 横向空间（开间 > 进深）：机位沿长边走，从一侧看另一侧，别站在短边往里拍")
        else:
            L.append(f"- 纵向空间（进深 > 开间）：机位在门口沿进深方向看，注意别把纵深拍扁")
        if it["ratio"] >= 1.35 or it["ratio"] <= 0.74:
            L.append(f"- ⚠ 长宽比 {fmt(it['ratio'])} 偏极端，**必须**在提示词写明比例，"
                     f"否则模型会出成方正房间")
        if it["neighbours"]:
            L.append(f"- 相邻：{'、'.join(it['neighbours'])}（别在相邻墙上开不该有的门洞）")
        if it["furniture"]:
            parts = []
            for f in it["furniture"]:
                if f["share"]:
                    parts.append(f"{f['piece']}{fmt(f['m'])}m≈占{basis_word(f['share'])}")
                else:
                    parts.append(f"{f['piece']}沿长边通排{fmt(f['m'])}m")
            L.append("- 尺度参照：" + "；".join(parts))
        if args.ceiling:
            L.append(f"- 层高 {fmt(args.ceiling)}m：**别塞进锚句**，写到第 4 段"
                     f"「层高{fmt(args.ceiling)}m、门高2.1m」——有门做参照，层高就不会飘")
        L.append("")

    L.append("## 三、怎么用\n")
    L.append("1. 把每间的锚句填好槽位，**原样**放进提示词第 1 段机位句之后。")
    L.append("2. 清单里可以写 `\"struct\": \"<锚句>\"`，脚本会自动插到首句之后，不用手贴。")
    L.append("3. 出图后按 `references/structure-lock.md` 的验收问法逐张核："
             "垂直线直不直、比例像不像、门洞在不在该在的墙。")
    L.append("")
    return "\n".join(L)


def basis_word(share):
    if share >= 0.66:
        return "整墙（2/3 以上）"
    if share >= 0.45:
        return "约一半墙"
    if share >= 0.3:
        return "约三分之一墙"
    return "墙的一小段"


def main():
    ap = argparse.ArgumentParser(
        description="从 rooms.json + 平面图算出结构事实，产出结构卡",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="例：python structure_brief.py --rooms rooms.json --plan plan.png "
               "--out 01_拆解/03_结构卡.md --total-width 10.8")
    ap.add_argument("--rooms", required=True, help="房间清单 JSON（带 x/y/w/h）")
    ap.add_argument("--plan", help="户型平面图（用来校正画幅比例，强烈建议给）")
    ap.add_argument("--out", help="输出 Markdown 路径")
    ap.add_argument("--json", dest="json_out", help="输出 JSON 路径（含 struct 字段）")
    ap.add_argument("--total-width", type=float, help="户型总宽（米），给了才能换算实际尺寸")
    ap.add_argument("--ceiling", type=float, help="层高（米），可选")
    ap.add_argument("--dims", action="store_true",
                    help="锚句里带上实际米数（默认只给比例，省字数）")
    a = ap.parse_args()

    rooms = load_rooms(a.rooms)
    psize = plan_size(a.plan)
    items = build(rooms, psize, a.total_width, a.ceiling, a.dims)

    if not a.out and not a.json_out:
        a.out = str(Path(a.rooms).with_name("03_结构卡.md"))

    if a.out:
        out = Path(a.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(render_md(items, a, psize), encoding="utf-8")
        print(f"✓ 结构卡 {out}")

    if a.json_out:
        jp = Path(a.json_out)
        jp.parent.mkdir(parents=True, exist_ok=True)
        payload = {"rooms": items, "total_width": a.total_width,
                   "ceiling": a.ceiling, "plan": a.plan}
        jp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"✓ JSON {jp}")

    print()
    for it in items:
        flag = "  ⚠ 细长" if (it["ratio"] >= 1.35 or it["ratio"] <= 0.74) else ""
        print(f"  {it['name']:<6} 开间:进深 1:{fmt(it['deep_per_wide']):<5} "
              f"{it['shape']:<6} {it['bearing']}{flag}")
    print("\n下一步：把锚句里的 ⟨门位⟩⟨窗位⟩⟨窗型⟩ 填掉，再粘进提示词。")


if __name__ == "__main__":
    main()
