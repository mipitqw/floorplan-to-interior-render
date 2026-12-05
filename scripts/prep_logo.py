#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把品牌 VI 里的 logo 图（通常是白底 PNG/JPG）处理成技能内置的两份资产：
  assets/logo-mindscope.png        深色原色版（亮背景用，也是默认水印）
  assets/logo-mindscope-light.png  浅色版（暗背景/深色界面用，青色点缀保留）

只跑一次，产物随仓库提交；换 VI 时重跑即可。

    python prep_logo.py --src "path/to/your-logo.png"
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import branding as B


def trim(im, pad_ratio=0.02):
    bbox = im.split()[-1].getbbox()
    if not bbox:
        return im
    im = im.crop(bbox)
    pad = max(2, int(round(im.size[1] * pad_ratio)))
    out = B._pillow().new("RGBA", (im.size[0] + pad * 2, im.size[1] + pad * 2), (0, 0, 0, 0))
    out.paste(im, (pad, pad), im)
    return out


def main():
    ap = argparse.ArgumentParser(description="生成内置 logo 资产（深色 + 浅色）")
    ap.add_argument("--src", required=True, help="VI 里的 logo 原图（白底或透明底）")
    ap.add_argument("--name", default="logo-mindscope", help="输出文件名（不含扩展名）")
    a = ap.parse_args()

    Image = B._pillow()
    if Image is None:
        sys.exit("需要 Pillow：pip install pillow")

    src = Path(a.src)
    if not src.exists():
        sys.exit(f"✗ 源文件不存在：{src}")

    im = Image.open(src)
    im.load()
    dark = im.convert("RGBA") if im.mode in ("RGBA", "LA") else B.key_white_bg(im)
    dark = trim(dark)

    # 缩到 1200 宽以内，够网页和水印用，文件小
    if dark.size[0] > 1200:
        dark = dark.resize((1200, max(1, round(dark.size[1] * 1200 / dark.size[0]))), Image.LANCZOS)

    B.ASSETS.mkdir(parents=True, exist_ok=True)
    p1 = B.ASSETS / f"{a.name}.png"
    p2 = B.ASSETS / f"{a.name}-light.png"
    dark.save(p1, "PNG", optimize=True)
    B.light_variant(dark).save(p2, "PNG", optimize=True)

    for p in (p1, p2):
        print(f"✓ {p}  {p.stat().st_size/1024:.0f}KB  {Image.open(p).size[0]}x{Image.open(p).size[1]}")


if __name__ == "__main__":
    main()
