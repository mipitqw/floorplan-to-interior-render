#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把一组全景图打包成一个离线可用的「全景看房」网页。

做三件事：
  1. 接缝自检：算每张图左边缘与右边缘的像素差，判断它能不能首尾衔接；
  2. 压图：等距柱状全景缩到指定宽度、转 JPEG，避免网页过大；
  3. 注入：把房间清单写成 embedded-tour JSON，塞进 pano-viewer.html 模板，
     产出一个双击即开、可拖动环视的独立 HTML（不依赖网络、不依赖任何库）。

用法：
    # 最简：目录里所有图按文件名顺序成为一个空间
    python build_pano_tour.py --dir 05_全景 --out 05_全景/全景看房.html \
        --title "示例项目 · 原木奶油风"

    # 带底图与房间坐标（坐标 0~1，相对底图）
    # 推荐用鸟瞰效果图做导航底图；出过多版鸟瞰就都传进来，第一张默认选中
    # （多版仅编辑页可切换；打包成品固定用选定的那版）
    python build_pano_tour.py --dir 05_全景 --out 05_全景/全景看房.html \
        --title "示例项目 · 全景" \
        --bird 02_鸟瞰/01_鸟瞰_A.png --bird 02_鸟瞰/02_鸟瞰_B.png \
        --plan 00_原图/plan.png --rooms rooms.json \
        --design 04_设计概念.md

    # 只做接缝自检，不生成网页
    python build_pano_tour.py --dir 05_全景 --check-only

rooms.json 两种写法都行：
    [{"name":"客厅","x":0.28,"y":0.30,"w":0.30,"h":0.26}, ...]     # 左上角 + 宽高
    [{"name":"客厅","x":0.28,"y":0.30}, ...]                        # 视为中心点，自动给 0.2 见方
    [{"name":"客厅","file":"01_客厅.png"}, ...]                      # 显式指定文件名

不写 --rooms 时，用文件名（去掉序号）当空间名，不给底图。
坐标是按「你选定的那张底图」量的：--bird 与 --plan 共用同一套坐标，
所以换底图后位置对不上是正常的，挑与房间划分最贴合的那张鸟瞰图即可。

--design 给一份 Markdown/纯文本，会在成品浏览页底部多一个「设计介绍」按钮，
点开是悬浮弹框。不支持表格和图片，标题/列表/粗体够用。
"""

import argparse
import base64
import io
import json
import pathlib
import re
import sys

try:
    from PIL import Image
except ImportError:
    sys.exit("需要 Pillow：pip install pillow")

IMG_EXT = {".png", ".jpg", ".jpeg", ".webp"}
PALETTE = ["#2563eb", "#059669", "#d97706", "#db2777", "#7c3aed",
           "#0891b2", "#65a30d", "#dc2626"]

# 接缝自检阈值：平均差（0~255）。经验值：<15 很顺，15~30 有轻微跳变，>30 基本接不上
SEAM_GOOD, SEAM_WARN = 15.0, 30.0


# ---------------------------------------------------------------- 工具

def collect(d):
    """收目录下的图，跳过 _ 开头的中间文件，按文件名排序。"""
    p = pathlib.Path(d)
    if not p.exists():
        sys.exit(f"目录不存在：{d}")
    files = [f for f in sorted(p.iterdir())
             if f.is_file() and f.suffix.lower() in IMG_EXT and not f.name.startswith("_")]
    if not files:
        sys.exit(f"目录里没有可用图片：{d}")
    return files


def seam_score(path):
    """左边缘条 vs 右边缘条的平均像素差 + 对照组，判断能否首尾衔接。"""
    with Image.open(path) as im:
        a = im.convert("RGB")
        w, h = a.size
        strip = max(4, w // 200)
        left = a.crop((0, 0, strip, h))
        right = a.crop((w - strip, 0, w, h))
        mid = a.crop((w // 2, 0, w // 2 + strip, h))
        mid2 = a.crop((w // 2 + strip * 2, 0, w // 2 + strip * 3, h))
    # 用 bytes 直接比，避免额外依赖 numpy
    lb, rb, mb, m2b = left.tobytes(), right.tobytes(), mid.tobytes(), mid2.tobytes()
    n = len(lb)

    def diff(x, y):
        return sum(abs(x[i] - y[i]) for i in range(0, n, 7)) / len(range(0, n, 7))

    return {
        "seam": diff(lb, rb),        # 首尾差
        "ctrl": diff(mb, m2b),       # 画面内部相邻两列（对照，正常纹理差）
        "ratio": w / h,
    }


def verdict(s):
    """先看比例再看接缝。等距柱状投影必须是 2:1，比例不对就不是全景图。"""
    if not (1.9 <= s["ratio"] <= 2.1):
        return "非2:1"
    if s["seam"] <= SEAM_GOOD:
        return "可衔接"
    if s["seam"] <= SEAM_WARN:
        return "轻微跳变"
    return "接不上"


def encode(path, max_w, quality, blend=False):
    """压到 max_w 宽、JPEG、base64 data URL。
    blend=True 时对首尾接缝做渐变融合（仅全景图用）。"""
    with Image.open(path) as im:
        im.load()
        ow, oh = im.size
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")

        # 全景必须精确 2:1，差一点点也拉正，否则极点会歪。
        # 目标宽取 min(max_w, 原宽)：绝不放大（放大只会更糊），也不再默认压到 2048 掉细节
        target = min(max_w, ow) if abs(ow / oh - 2.0) <= 0.06 else max_w
        if abs(ow / oh - 2.0) <= 0.06:
            bl = 0
            if blend:
                im, bl = blend_seam(im)        # 先在全分辨率上融，再缩放，接缝更干净
            im = im.resize((target, target // 2), Image.LANCZOS)
        elif ow > max_w:
            nh = max(1, round(oh * max_w / ow))
            im = im.resize((max_w, nh), Image.LANCZOS)
            bl = 0
        else:
            bl = 0
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=quality, optimize=True)
        data = buf.getvalue()
    return ("data:image/jpeg;base64," + base64.b64encode(data).decode()), len(data), im.size, bl


def blend_seam(im, ratio=0.015):
    """跨接缝做线性融合，让 360° 环视时看不出断口。

    做法：把「末尾 B 列」和「开头 B 列」按比例混成一条带子 C，
    用 C 顶替这两段，中间部分原样保留 —— 总宽变成 w-B。
    环视时最后一列与第一列本来就相邻（原本是 w-B-1 与 w-B），
    而 C 内部的过渡是渐变的，断口就消失了。
    代价：C 那条带上会有轻微重影，宽度只有 1.5%，肉眼基本看不出。
    """
    w, h = im.size
    B = max(4, int(w * ratio))
    if B * 3 >= w:
        return im, 0

    head = im.crop((0, 0, B, h))          # 接缝右侧
    tail = im.crop((w - B, 0, w, h))      # 接缝左侧
    hp, tp = head.load(), tail.load()
    band = Image.new("RGB", (B, h))
    bp = band.load()
    for y in range(h):
        for x in range(B):
            t = x / (B - 1) if B > 1 else 0.0
            a, b = tp[x, y], hp[x, y]
            bp[x, y] = (int(a[0] * (1 - t) + b[0] * t),
                        int(a[1] * (1 - t) + b[1] * t),
                        int(a[2] * (1 - t) + b[2] * t))

    mid = im.crop((B, 0, w - B, h))
    out = Image.new("RGB", (B + mid.size[0], h))
    out.paste(band, (0, 0))
    out.paste(mid, (B, 0))
    return out, B


def pretty_name(stem):
    """01_客厅 → 客厅"""
    s = re.sub(r"^\d+[\s_\-.]*", "", stem)
    return s.strip() or stem


def embed_logo(p, height=96, max_w=720):
    """把 logo 压成 PNG data URL，顺便判断它是深色还是浅色（决定左上角底片颜色）。"""
    with Image.open(p) as im:
        im.load()
        if im.mode in ("RGBA", "LA"):
            im = im.convert("RGBA")
        else:
            try:                       # 白底图先抠成透明，否则深色界面上会是一块白板
                sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
                import branding as B
                im = B.key_white_bg(im)
            except Exception:
                im = im.convert("RGBA")
        w, h = im.size
        nh = height
        nw = max(1, round(w * nh / h))
        if nw > max_w:
            nw, nh = max_w, max(1, round(h * max_w / w))
        im = im.resize((nw, nh), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "PNG", optimize=True)
        px = im.load()
        tot = n = 0
        for y in range(0, nh, max(1, nh // 40)):
            for x in range(0, nw, max(1, nw // 80)):
                r, g, b, a = px[x, y]
                if a < 40:
                    continue
                tot += 0.299 * r + 0.587 * g + 0.114 * b
                n += 1
    lum = (tot / n / 255.0) if n else 0.5
    data = buf.getvalue()
    return {"dataUrl": "data:image/png;base64," + base64.b64encode(data).decode(),
            "light": lum > 0.55, "w": nw, "h": nh, "bytes": len(data)}


def load_rooms(spec_path, files):
    """把 rooms.json 映射到实际文件。返回 [{name, file, x,y,w,h}]"""
    spec = json.loads(pathlib.Path(spec_path).read_text(encoding="utf-8"))
    if not isinstance(spec, list):
        sys.exit("rooms.json 顶层要是数组")
    out, used = [], set()
    for i, r in enumerate(spec):
        name = str(r.get("name") or f"空间{i+1}").strip()
        f = None
        if r.get("file"):
            cand = pathlib.Path(r["file"]).name
            f = next((x for x in files if x.name == cand), None)
        if f is None:                       # 按名字匹配文件名
            f = next((x for x in files if name and name in x.stem and x not in used), None)
        if f is None:                       # 退化为按顺序
            f = next((x for x in files if x not in used), None)
        if f is None:
            print(f"  ! {name} 没有匹配到图片，跳过")
            continue
        used.add(f)

        if "w" in r and "h" in r:
            x, y, w, h = float(r.get("x", 0)), float(r.get("y", 0)), float(r["w"]), float(r["h"])
        else:
            size = float(r.get("size", 0.2))
            x = float(r.get("x", 0.5)) - size / 2
            y = float(r.get("y", 0.5)) - size / 2
            w = h = size
        out.append({"name": name, "file": f, "x": x, "y": y, "w": w, "h": h})
    return out


def auto_links(rooms):
    """按房间中心距离连最近的两个邻居，供导航箭头用。"""
    if len(rooms) < 2:
        return []
    cents = [(r["x"] + r["w"] / 2, r["y"] + r["h"] / 2) for r in rooms]
    links, seen = [], set()

    def key(a, b):
        return tuple(sorted((a, b)))

    for i, (cx, cy) in enumerate(cents):
        ds = sorted(((cx - x) ** 2 + (cy - y) ** 2, j)
                    for j, (x, y) in enumerate(cents) if j != i)
        for _, j in ds[:2]:
            k = key(i, j)
            if k in seen:
                continue
            seen.add(k)
            links.append({"a": rooms[i]["id"], "b": rooms[j]["id"], "enabled": True, "manual": False})
    return links


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser(description="全景图打包成离线看房页")
    ap.add_argument("--dir", required=True, help="全景图目录")
    ap.add_argument("--out", help="输出 HTML 路径")
    ap.add_argument("--title", default="", help="页面标题，例如 项目名 · 风格")
    ap.add_argument("--plan", help="户型平面图（可选，作为导航底图候选）")
    ap.add_argument("--bird", action="append", default=[], metavar="IMG",
                    help="鸟瞰效果图（可重复传多张，出过多版时都传进来）。"
                         "第一张默认作导航底图；多版都在编辑页可切换，成品固定用选定的那版")
    ap.add_argument("--rooms", help="房间清单 JSON（可选）")
    ap.add_argument("--design", metavar="FILE",
                    help="设计介绍文案（.md / .txt）。给了浏览页底部才会出现「设计介绍」按钮")
    ap.add_argument("--logo", metavar="IMG",
                    help="游览页左上角的品牌 logo（默认读 ~/.floorplan-render 的 logo 设置）")
    ap.add_argument("--no-logo", action="store_true", help="游览页不显示 logo")
    ap.add_argument("--max-width", type=int, default=3200,
                    help="单张全景最长保留多宽（默认 3200，只缩不放；原图比它小就保持原样）")
    ap.add_argument("--quality", type=int, default=84, help="JPEG 质量（默认 84）")
    ap.add_argument("--no-blend", action="store_true",
                    help="不做接缝融合（默认会把首尾各约 1.5%% 的宽度渐变混合）")
    ap.add_argument("--check-only", action="store_true", help="只做接缝自检，不出网页")
    a = ap.parse_args()

    files = collect(a.dir)
    rooms = load_rooms(a.rooms, files) if a.rooms else [
        {"name": pretty_name(f.stem), "file": f, "x": 0, "y": 0, "w": 0, "h": 0} for f in files]

    print(f"共 {len(rooms)} 个空间\n")
    print(f"{'空间':<10}{'尺寸':>12}{'比例':>7}{'首尾差':>8}{'内部差':>8}  判定")
    bad = []
    for r in rooms:
        s = seam_score(r["file"])
        with Image.open(r["file"]) as im:
            wh = f"{im.size[0]}x{im.size[1]}"
        v = verdict(s)
        if v != "可衔接":
            bad.append((r["name"], v, s["seam"]))
        print(f"{r['name']:<10}{wh:>12}{s['ratio']:>7.2f}{s['seam']:>8.1f}{s['ctrl']:>8.1f}  {v}")

    if bad:
        print("\n! 以下全景图接缝可能不顺，环视时会在接缝处跳一下：")
        for n, v, sc in bad:
            print(f"    {n}：{v}（{sc:.1f}）")
        print("  处理办法：① 比例不是 2:1 → 没按等距柱状出，检查 --pano 是否漏了；")
        print("           ② 接缝跳变 → 提示词补「画面左右两端无缝衔接」重出；")
        print("           ③ 实在接不上 → 别硬当 360° 用，改平面单图展示（查看器里切「平面单图」）。")
        print("  注意：这是启发式判断，最终要人拖一圈看接缝。")

    if a.check_only:
        return
    if not a.out:
        sys.exit("需要 --out 指定输出 HTML")

    # ---- 组 state
    has_geo = all(r["w"] > 0 for r in rooms)
    st_rooms = []
    for i, r in enumerate(rooms):
        url, nbytes, size, bl = encode(r["file"], a.max_width, a.quality,
                                       blend=not a.no_blend)
        st_rooms.append({
            "id": f"r{i+1}", "name": r["name"], "pano": url,
            "x": r["x"], "y": r["y"], "w": r["w"], "h": r["h"],
            "color": PALETTE[i % len(PALETTE)],
        })
        note = f"  接缝已融合 {bl}px" if bl else ""
        print(f"  · {r['name']:<8} {size[0]}x{size[1]}  {nbytes/1024:.0f}KB{note}")

    state = {
        "title": a.title or "全景看房",
        "floorplan": None,
        "bases": [],
        "navBaseId": None,
        "rooms": st_rooms,
        "links": auto_links(st_rooms) if has_geo else [],
        "singleMode": False,
        "projection": "pano",
        "startRoomId": st_rooms[0]["id"] if st_rooms else None,
        "design": "",
        "logo": None,
    }

    # ---- 设计介绍（可选）
    if a.design:
        dp = pathlib.Path(a.design)
        if dp.exists():
            txt = dp.read_text(encoding="utf-8", errors="replace").strip()
            state["design"] = txt
            print(f"  · 设计介绍 {len(txt)} 字  {dp.name}")
        else:
            print(f"  ! 设计介绍文件不存在，跳过：{a.design}")

    # ---- 导航底图：鸟瞰优先，户型图兜底
    bases = []
    if a.plan and has_geo:
        url, nbytes, size, _ = encode(a.plan, 1400, 85)
        bases.append({"id": "b_plan", "name": "户型平面图", "kind": "plan",
                      "dataUrl": url, "w": size[0], "h": size[1]})
        state["floorplan"] = {"dataUrl": url, "w": size[0], "h": size[1]}
        print(f"  · 户型图   {size[0]}x{size[1]}  {nbytes/1024:.0f}KB")
    elif a.plan:
        print("  ! 房间没有坐标，跳过户型图（给了坐标才会显示）")

    if a.bird:
        if not has_geo:
            print("  ! 房间没有坐标，鸟瞰图只进候选池、不做导航定位")
        for i, bp in enumerate(a.bird, 1):
            p = pathlib.Path(bp)
            if not p.exists():
                print(f"  ! 鸟瞰图不存在，跳过：{bp}")
                continue
            url, nbytes, size, _ = encode(str(p), 1400, 85)
            bases.append({"id": f"b_bird{i}", "name": p.stem, "kind": "bird",
                          "dataUrl": url, "w": size[0], "h": size[1]})
            print(f"  · 鸟瞰图 {i}  {size[0]}x{size[1]}  {nbytes/1024:.0f}KB  {p.name}")

    state["bases"] = bases
    if bases:
        first_bird = next((b for b in bases if b["kind"] == "bird"), None)
        state["navBaseId"] = (first_bird or bases[0])["id"]
        print(f"  导航底图 → {next(b['name'] for b in bases if b['id'] == state['navBaseId'])}")

    # ---- 品牌 logo（游览页左上角，和图片水印同源）
    if not a.no_logo:
        lp = None
        if a.logo:
            cand = pathlib.Path(a.logo)
            if cand.exists():
                lp = cand
            else:
                print(f"  ! logo 不存在，跳过：{a.logo}")
        else:
            try:
                sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
                import branding as B
                lg = B.get_logo()
                if lg.get("enabled", True):
                    main, lightp, _ = B.logo_files(lg)
                    lp = lightp or main          # 深色界面优先用浅色版
            except Exception as e:
                print(f"  ! 读 logo 配置失败（{e}），游览页不加 logo")
        if lp and pathlib.Path(lp).exists():
            info = embed_logo(lp)
            state["logo"] = {"dataUrl": info["dataUrl"], "light": info["light"]}
            print(f"  · 左上角 logo  {info['w']}x{info['h']}  {info['bytes']/1024:.0f}KB  "
                  f"{'浅色' if info['light'] else '深色'}  {pathlib.Path(lp).name}")

    # ---- 注入模板
    tpl_path = pathlib.Path(__file__).resolve().parent.parent / "assets" / "pano-viewer.html"
    if not tpl_path.exists():
        sys.exit(f"找不到查看器模板：{tpl_path}")
    tpl = tpl_path.read_text(encoding="utf-8")
    if '<script id="app">' not in tpl:
        sys.exit("模板结构变了：找不到 <script id=\"app\">")

    payload = json.dumps(state, ensure_ascii=False).replace("</", "<\\/")
    tag = ('<script id="embedded-tour" type="application/json">'
           + payload + "</" + "script>\n")
    html = tpl.replace('<script id="app">', tag + '<script id="app">', 1)

    out = pathlib.Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    print(f"\n✓ {out}  ({out.stat().st_size/1048576:.1f}MB)")
    print("  这是本项目的专用游览页：只有环视/切空间，没有编辑入口。")
    print("  电脑双击打开；手机上直接发这个 html，微信里点开就能看（单指转、双指缩放）。")


if __name__ == "__main__":
    main()
