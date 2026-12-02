#!/usr/bin/env python3
"""Draw the social preview image, site/social-preview.png (1280 x 640).

  python3 tools/social_preview.py

The image appears when a link to the site or the repository is shared. Upload the same file to
GitHub under Settings > General > Social preview. It reuses the site's own logo and illustration
from site/index.html, and holds no results, so it needs redrawing only when the site's look changes.
Renders with headless Google Chrome (set CHROME to use another Chromium binary); the site build
never calls this. See docs/SITE.md.
"""
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "site" / "social-preview.png"
CHROME = os.environ.get("CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
WIDTH, HEIGHT = 1280, 640


def site_svgs():
    """The header logo, wordmark and overview illustration, exactly as the site draws them."""
    page = (ROOT / "site" / "index.html").read_text()
    logo = re.search(r'<span class="brand-mark">(<svg.*?</svg>)</span>', page, re.S).group(1)
    wordmark = re.search(r'(<svg class="wordmark".*?</svg>)', page, re.S).group(1)
    art = re.search(r'(<svg class="art scene".*?</svg>)', page, re.S).group(1)
    return logo, wordmark, art


def page():
    logo, wordmark, art = site_svgs()
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
* {{ box-sizing: border-box; margin: 0; }}
html, body {{ width: {WIDTH}px; height: {HEIGHT}px; overflow: hidden; }}
body {{ background: #fcfcfb; color: #0b0b0b; font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  display: grid; grid-template-columns: 1fr 470px; gap: 36px; align-items: center; padding: 0 64px 0 72px;
  border-top: 14px solid #0b4fbf; }}
.brand {{ display: flex; align-items: center; gap: 18px; margin-bottom: 34px; }}
.brand svg {{ width: 76px; height: 76px; }}
.brand .wordmark {{ width: auto; height: 60px; }}
.wm-ink {{ fill: #0b0b0b; }}
.wm-llm {{ fill: #0b4fbf; }}
.wm-sep {{ fill: #e8701a; }}
h1 {{ font-size: 56px; line-height: 1.08; letter-spacing: -.02em; margin-bottom: 26px; text-wrap: balance; }}
p {{ font-size: 26px; line-height: 1.35; color: #52514e; margin-bottom: 30px; }}
.pills {{ display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 30px; }}
.pills b {{ font-size: 20px; font-weight: 600; border: 2px solid #e1e0d9; border-radius: 999px; padding: 6px 16px; background: #fff; }}
.url {{ font-size: 22px; font-weight: 600; color: #0b4fbf; }}
.art svg {{ width: 470px; height: auto; display: block; }}
</style></head><body>
<div>
  <div class="brand">{logo}{wordmark}</div>
  <h1>Which local LLM should you run on a Raspberry&nbsp;Pi&nbsp;5?</h1>
  <p>Exact task scores, speed, memory and temperature, all measured on an 8 GB Pi.</p>
  <div class="pills"><b>No LLM judge</b><b>Thinking off and on</b><b>Open source</b></div>
  <div class="url">monaj07.github.io/pi-llm-eval</div>
</div>
<div class="art">{art}</div>
</body></html>"""


def main():
    if not Path(CHROME).exists():
        sys.exit(f"Chrome not found at {CHROME}; set CHROME to a Chromium binary")
    with tempfile.TemporaryDirectory() as tmp:
        html = Path(tmp) / "preview.html"
        html.write_text(page())
        subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1",
                        f"--window-size={WIDTH},{HEIGHT}", f"--screenshot={OUT}", html.as_uri()],
                       check=True, capture_output=True)
    print(f"Wrote {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
