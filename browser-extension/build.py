#!/usr/bin/env python3
"""Build Chrome and Firefox (Zen) extension ZIP packages into app/static/extensions/."""
from pathlib import Path
import zipfile
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent
SRC = ROOT / 'src'
OUT = ROOT.parent / 'app' / 'static' / 'extensions'


def generate_icons():
    """Create crisp emerald KI AM icons (16, 48, 128px) using Pillow."""
    for size in (16, 48, 128):
        img = Image.new('RGBA', (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        pad = max(1, size // 12)
        radius = max(3, size // 5)
        d.rounded_rectangle([pad, pad, size - pad - 1, size - pad - 1], radius=radius, fill=(27, 139, 81, 255))
        # Crisp white checkmark / vote mark
        pts = [
            (size * 0.26, size * 0.54),
            (size * 0.43, size * 0.70),
            (size * 0.75, size * 0.32),
        ]
        d.line(pts, fill=(255, 255, 255, 255), width=max(2, size // 9), joint='curve')
        img.save(SRC / f'icon{size}.png', format='PNG')


def build_zip(browser: str):
    OUT.mkdir(parents=True, exist_ok=True)
    manifest = ROOT / f'manifest.{browser}.json'
    target = OUT / f'ki-am-meet-voter-{browser}.zip'
    with zipfile.ZipFile(target, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(manifest, arcname='manifest.json')
        for item in sorted(SRC.iterdir()):
            if item.is_file() and not item.name.startswith('.'):
                zf.write(item, arcname=item.name)
    print(f'Built {target} ({target.stat().st_size} bytes)')


if __name__ == '__main__':
    generate_icons()
    build_zip('chrome')
    build_zip('firefox')
