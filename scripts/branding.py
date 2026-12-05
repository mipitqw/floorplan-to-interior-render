#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
品牌资产 + 本地配置（被 seedream.py / build_pano_tour.py 共用）

管两件事：
  1. 本地配置 ~/.floorplan-render/config.json —— api_key、logo 状态（合并写入，不互相覆盖）
  2. Logo 水印 —— 模型返图后在本地左下角烙标；全景游览页左上角叠加同一份 logo

设计要点：
  · 水印是**本地后处理**，不发给模型，不占提示词，也不受模型能力影响；
  · logo 走「深/浅两版自动选」：烙标前先看该角落的明暗，暗背景用浅色版，亮背景用深色版；
  · 首次使用未确认时仍然按默认（显示内置 MIND SCOPE）处理，只打提示，不阻断出图。

单独运行可以看状态：
    python branding.py --status
"""

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

CONFIG_DIR = Path.home() / ".floorplan-render"
CONFIG_FILE = CONFIG_DIR / "config.json"

SKILL_DIR = Path(__file__).resolve().parent.parent
ASSETS = SKILL_DIR / "assets"
DEFAULT_LOGO = ASSETS / "logo-mindscope.png"
DEFAULT_LOGO_LIGHT = ASSETS / "logo-mindscope-light.png"
CUSTOM_LOGO = CONFIG_DIR / "logo.png"

# logo 配置默认值（写进 config.json 的 logo 字段）
LOGO_DEFAULTS = {
    "enabled": True,      # 是否显示
    "path": None,         # None = 用内置默认；否则是本地图片绝对路径
    "scale": 0.09,        # 水印宽度占图片宽度（0.09 ≈ 九分之一，小而不碍事）
    "margin": 0.028,      # 距左/下边距，占图片宽度
    "opacity": 0.92,
    "shadow": True,       # 轻微投影，保证亮背景上也看得清
    "pano": False,        # 全景图是否也烙（默认不烙：等距柱状投影会把标拉歪，改由游览页叠加）
    "confirmed": False,   # 用户是否确认过（首次使用为 False）
    "confirmed_at": None,
    "updated_at": None,
}


# ---------------------------------------------------------------- 配置读写

def load_config():
    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def save_config(cfg):
    """整份写回。调用方负责先合并，别只传一个字段。"""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    try:
        os.chmod(CONFIG_FILE, 0o600)   # 仅 POSIX 生效
    except Exception:
        pass


def update_config(**kv):
    """浅合并写入，保住 api_key 等其它字段。"""
    cfg = load_config()
    cfg.update(kv)
    save_config(cfg)
    return cfg


def get_logo():
    """返回归一化后的 logo 配置（含 is_default / first_run）。"""
    raw = load_config().get("logo")
    lg = dict(LOGO_DEFAULTS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in lg or k == "path":
                lg[k] = v
    lg["is_default"] = not lg.get("path")
    lg["first_run"] = not bool(lg.get("confirmed"))
    return lg


def set_logo(**kv):
    """更新 logo 字段（保留其它字段）。"""
    cfg = load_config()
    cur = dict(LOGO_DEFAULTS)
    if isinstance(cfg.get("logo"), dict):
        cur.update(cfg["logo"])
    cur.update(kv)
    cur["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    cfg["logo"] = cur
    save_config(cfg)
    return cur


def confirm_logo():
    return set_logo(confirmed=True,
                    confirmed_at=time.strftime("%Y-%m-%d %H:%M:%S"))


# ---------------------------------------------------------------- logo 文件

def logo_files(lg=None):
    """返回 (主文件, 浅色版或 None, 是否内置)。"""
    lg = lg or get_logo()
    p = lg.get("path")
    if not p:
        light = DEFAULT_LOGO_LIGHT if DEFAULT_LOGO_LIGHT.exists() else None
        return DEFAULT_LOGO, light, True
    pp = Path(p).expanduser()
    light = pp.with_name(pp.stem + "-light" + pp.suffix)
    return pp, (light if light.exists() else None), False


def _pillow():
    try:
        from PIL import Image
        return Image
    except ImportError:
        return None


def key_white_bg(im, t=12):
    """白底图 → 透明底。已经是透明图就原样返回。

    做法：alpha = 255 - min(r,g,b)（扣掉一个阈值消掉背景噪点），
    再按「观测色 = a·原色 + (1-a)·白」反解出原色，边缘不发灰。
    """
    Image = _pillow()
    if im.mode in ("RGBA", "LA"):
        return im.convert("RGBA")
    im = im.convert("RGB")
    w, h = im.size
    px = im.load()

    # 先看四边是不是白底，不是就别乱抠
    step = max(1, w // 40)
    edge = [px[x, 0] for x in range(0, w, step)]
    edge += [px[x, h - 1] for x in range(0, w, step)]
    edge += [px[0, y] for y in range(0, h, max(1, h // 40))]
    edge += [px[w - 1, y] for y in range(0, h, max(1, h // 40))]
    whiteish = sum(1 for p in edge if min(p) >= 235) / max(1, len(edge))
    if whiteish < 0.6:
        return im.convert("RGBA")

    # 归一化基准：取非背景像素里 min 通道的第 5 百分位，让实心色块落到 alpha=255，
    # 否则深色实心区只有 96% 不透明，烙上去会发灰
    hist = [0] * 256
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            m = min(px[x, y])
            if m < 200:
                hist[m] += 1
    total = sum(hist)
    lo, acc = 0, 0
    for v in range(256):
        acc += hist[v]
        if total and acc >= total * 0.05:
            lo = v
            break
    denom = max(1.0, float(255 - t - lo))

    out = Image.new("RGBA", (w, h))
    op = out.load()
    for y in range(h):
        for x in range(w):
            r, g, b = px[x, y]
            a = (255.0 - min(r, g, b) - t) / denom
            if a <= 0.004:
                continue
            a = min(1.0, a)
            k = 255.0 * (1.0 - a)
            op[x, y] = (
                max(0, min(255, int(round((r - k) / a)))),
                max(0, min(255, int(round((g - k) / a)))),
                max(0, min(255, int(round((b - k) / a)))),
                int(round(a * 255)),
            )
    return out


def light_variant(im):
    """深色字 → 白字，青色点缀保留（用于深色背景/深色界面）。"""
    Image = _pillow()
    im = im.convert("RGBA")
    w, h = im.size
    px = im.load()
    out = Image.new("RGBA", (w, h))
    op = out.load()
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if a == 0:
                continue
            cyan = b > 140 and g > 140 and r < 130
            op[x, y] = (r, g, b, a) if cyan else (255, 255, 255, a)
    return out


def luminance(im):
    """不透明像素的平均亮度 0~1。"""
    im = im.convert("RGBA")
    w, h = im.size
    px = im.load()
    step = max(1, min(w, h) // 120)
    tot = n = 0
    for y in range(0, h, step):
        for x in range(0, w, step):
            r, g, b, a = px[x, y]
            if a < 40:
                continue
            tot += 0.299 * r + 0.587 * g + 0.114 * b
            n += 1
    return (tot / n / 255.0) if n else 0.5


def load_logo(lg=None, max_w=1000, light=False):
    """读 logo → RGBA（必要时抠白底、必要时转浅色版）。"""
    Image = _pillow()
    main, lightp, is_def = logo_files(lg)
    p = (lightp if (light and lightp) else main)
    if not p or not Path(p).exists():
        p = DEFAULT_LOGO
    im = Image.open(p)
    im.load()
    im = im.convert("RGBA") if im.mode in ("RGBA", "LA") else key_white_bg(im)
    if im.size[0] > max_w:
        im = im.resize((max_w, max(1, round(im.size[1] * max_w / im.size[0]))), Image.LANCZOS)
    return im


# ---------------------------------------------------------------- 烙标

def _region_lum(img, x, y, w, h):
    """取一小块算平均亮度（只看要放 logo 的那块，不是整图）。"""
    crop = img.crop((max(0, x), max(0, y), min(img.width, x + w), min(img.height, y + h)))
    crop = crop.convert("L").resize((24, 24))
    px = list(crop.getdata())
    return sum(px) / len(px) / 255.0


def stamp(img_path, lg=None, scale=None, opacity=None, margin=None):
    """在图片左下角烙 logo（原地覆盖）。返回一句说明；跳过则返回 None。"""
    Image = _pillow()
    if Image is None:
        print("  ! 没装 Pillow，跳过 logo 水印（pip install pillow）", file=sys.stderr)
        return None
    from PIL import ImageFilter

    lg = lg or get_logo()
    if not lg.get("enabled", True):
        return None
    p = Path(img_path)
    if not p.exists():
        return None

    sc = float(scale if scale is not None else lg.get("scale", 0.09))
    op = float(opacity if opacity is not None else lg.get("opacity", 0.92))
    mg = float(margin if margin is not None else lg.get("margin", 0.028))

    base = Image.open(p)
    base.load()
    base = base.convert("RGB")
    W, H = base.size

    tw = max(48, int(round(W * sc)))
    # 先按目标宽度试读深色版，判断该角落明暗后再决定用哪版
    dark = load_logo(lg, max_w=tw * 2, light=False)
    ratio = dark.size[1] / dark.size[0]
    th = max(12, int(round(tw * ratio)))
    mx = max(6, int(round(W * mg)))
    my = max(6, int(round(H * mg)))
    box = (mx, H - my - th, tw, th)
    lum = _region_lum(base, box[0] - mx // 2, box[1] - th // 2,
                      tw + mx, th * 2)

    main, lightp, is_def = logo_files(lg)
    if lum < 0.42 and lightp:
        logo = load_logo(lg, max_w=tw * 2, light=True)
        note_v = "浅色版"
    else:
        logo = dark
        note_v = "深色版"
        if lum < 0.40 and luminance(logo) < 0.45:   # 深色 logo 压深色背景：转白色剪影
            a = logo.split()[-1]
            logo = Image.new("RGBA", logo.size, (255, 255, 255, 0))
            logo.putalpha(a)
            note_v = "白色剪影"

    logo = logo.resize((tw, max(1, round(tw * logo.size[1] / logo.size[0]))), Image.LANCZOS)
    th = logo.size[1]
    if op < 1.0:
        alpha = logo.split()[-1].point(lambda v: int(v * op))
        logo.putalpha(alpha)

    x, y = mx, H - my - th
    if lg.get("shadow", True):
        a = logo.split()[-1]
        sh = Image.new("RGBA", logo.size, (0, 0, 0, 0))
        sh.putalpha(a.point(lambda v: int(v * 0.34)))
        rad = max(1.0, th * 0.10)
        sh = sh.filter(ImageFilter.GaussianBlur(rad))
        base.paste(sh, (x, y + max(1, int(round(th * 0.06)))), sh)
    base.paste(logo, (x, y), logo)

    fmt = "JPEG" if p.suffix.lower() in (".jpg", ".jpeg") else "PNG"
    if fmt == "JPEG":
        base.save(p, "JPEG", quality=95, optimize=True, subsampling=0)
    else:
        base.save(p, "PNG", optimize=True)
    return f"左下角 {tw}px 宽（{note_v}）"


# ---------------------------------------------------------------- 文字输出

def source_label(lg=None):
    lg = lg or get_logo()
    if lg.get("is_default"):
        return "内置 MIND SCOPE"
    return Path(lg["path"]).name


def status_line(lg=None):
    """一行状态，给命令行用。"""
    lg = lg or get_logo()
    if not lg.get("enabled", True):
        return "logo：不显示"
    s = f"logo：显示（{source_label(lg)}，左下角约 {lg.get('scale', 0.09) * 100:.0f}% 宽"
    s += "，全景图不烙" if not lg.get("pano") else "，全景图也烙"
    return s + "）"


def status_text(lg=None):
    """多行状态 + 首次提示，给人看。"""
    lg = lg or get_logo()
    main, lightp, is_def = logo_files(lg)
    lines = [status_line(lg)]
    lines.append(f"  文件：{main}" + ("（浅色版已备）" if lightp else ""))
    lines.append(f"  首次确认：{'否 —— 还没问过用户' if lg.get('first_run') else '是 · ' + str(lg.get('confirmed_at') or '')}")
    lines.append("  改法：--logo-off 关闭 / --logo-on 打开 / --set-logo 图片路径 换自己的 / "
                 "--logo-default 恢复内置 / --logo-scale 0.09 调大小")
    return "\n".join(lines)


def first_run_hint(lg=None):
    """首次出图后给用户看的一段话（Agent 转述，不要照抄命令给客户）。"""
    lg = lg or get_logo()
    if not lg.get("first_run"):
        return None
    return (
        "──── Logo 水印 ────\n"
        f"当前：{status_line(lg)}\n"
        "这一套图已经按默认加好水印了。首次使用需要你确认一次：\n"
        "  · 就用现在这个（内置 MIND SCOPE）→ 回一句「就这样」即可\n"
        "  · 换成你们自己的 logo → 把图片给我，或跑 --set-logo 图片路径\n"
        "  · 不要水印 → 跑 --logo-off\n"
        "  · 只想调大小/透明度 → --logo-scale 0.09 / --logo-opacity 0.9\n"
        "确认一次之后，后面所有项目都按这次的选择走，不再问。"
    )


# ---------------------------------------------------------------- 命令行

def set_custom(src):
    """换成自己的 logo：抠白底 → 存到配置目录 → 生成浅色版 → 标记已确认。"""
    Image = _pillow()
    if Image is None:
        return "✗ 需要 Pillow：pip install pillow"
    src = Path(src).expanduser()
    if not src.exists():
        return f"✗ 图片不存在：{src}"
    im = Image.open(src)
    im.load()
    im = im.convert("RGBA") if im.mode in ("RGBA", "LA") else key_white_bg(im)
    if im.size[0] > 1200:
        im = im.resize((1200, max(1, round(im.size[1] * 1200 / im.size[0]))), Image.LANCZOS)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    im.save(CUSTOM_LOGO, "PNG", optimize=True)
    light_variant(im).save(CUSTOM_LOGO.with_name("logo-light.png"), "PNG", optimize=True)
    confirm_logo()
    set_logo(enabled=True, path=str(CUSTOM_LOGO))
    return (f"✓ 已换成自定义 logo：{CUSTOM_LOGO}（{im.size[0]}x{im.size[1]}，白底已抠成透明）\n"
            + status_text())


def reset_default():
    confirm_logo()
    set_logo(enabled=True, path=None)
    return "✓ 已恢复内置 MIND SCOPE logo\n" + status_text()


def enable(on):
    set_logo(enabled=bool(on))
    confirm_logo()
    return status_text()


def main():
    ap = argparse.ArgumentParser(description="logo 水印状态与设置")
    ap.add_argument("--status", action="store_true", help="显示当前状态")
    ap.add_argument("--on", action="store_true", help="打开 logo")
    ap.add_argument("--off", action="store_true", help="关闭 logo")
    ap.add_argument("--set", metavar="IMG", help="换成自己的 logo 图片")
    ap.add_argument("--default", action="store_true", help="恢复内置默认 logo")
    ap.add_argument("--scale", type=float, help="水印宽度占图宽，默认 0.09")
    ap.add_argument("--opacity", type=float, help="不透明度，默认 0.92")
    a = ap.parse_args()

    if a.set:
        print(set_custom(a.set))
        return
    if a.default:
        print(reset_default())
        return
    if a.on or a.off:
        print(enable(a.on))
        return
    if a.scale is not None:
        set_logo(scale=max(0.02, min(0.30, a.scale)))
    if a.opacity is not None:
        set_logo(opacity=max(0.15, min(1.0, a.opacity)))

    print(status_text())


if __name__ == "__main__":
    main()
