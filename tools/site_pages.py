"""Static pages for search engines and link previews, written by tools/build_site.py.

The site itself is one page whose views live after a "#", which search engines treat as a single
page. These plain HTML pages give each model its own address, title and description:

  site/models/index.html          every model, with links
  site/models/<model-slug>/       one page per model: both thinking modes, accuracy per track
  site/sitemap.xml                the site, the model list and every model page

They are generated from the same site.json data as the interactive pages, so the numbers match the
README, and they are gitignored like site/data/. Each links to its interactive view. See docs/SITE.md.
"""
import html
import json
import re
import shutil
from pathlib import Path

import publish

SITE_URL = "https://monaj07.github.io/pebble-probe/"
REPO_URL = "https://github.com/monaj07/pebble-probe"
PREVIEW_IMAGE = "social-preview.png"  # 1280 x 640, drawn by tools/social_preview.py
DATASET_URL = "https://huggingface.co/datasets/monaj07/pebble-probe-pi5"  # tools/export_dataset.py
GOATCOUNTER = "https://lighteval.goatcounter.com/count"

esc = html.escape


def whole(value):
    """A percentage rounded half up, as the README and the site round it (42.5 -> 43)."""
    return int(value + 0.5)


def pct(value):
    return "—" if value is None else f"{whole(value)}%"


def duration(seconds):
    if seconds is None:
        return "—"
    return f"{seconds:.1f} s" if seconds < 60 else f"{seconds / 60:.1f} min"


def gigabytes(value, exact=True):
    return "—" if value is None else f"{value:.1f} GB{'' if exact else '≈'}"


def limit(seconds):
    """A case time limit as an adjective: 600 -> "10-minute"."""
    return f"{seconds // 60:g}-minute" if seconds % 60 == 0 else f"{seconds:g}-second"


def ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def family(model, meta):
    return next((f for f in meta["families"] if re.search(f["match"], model, re.I)), meta.get("default") or {})


def logo(model, meta, root, size="lg"):
    f = family(model, meta)
    if f.get("logo"):
        return (f'<span class="logo img {size}" title="{esc(f.get("maker") or f.get("family", ""))}" aria-hidden="true">'
                f'<img src="{root}{esc(f["logo"])}" alt=""></span>')
    return (f'<span class="logo {size}" style="background:{esc(f.get("color", "#888"))}" aria-hidden="true">'
            f'{esc(f.get("mark", "?"))}</span>')


def rank(entry, entries):
    """The site's rank: 1 + the main results in the same mode with a higher whole-percent accuracy."""
    rivals = [e for e in entries if e["primary"] and e["thinking"] == entry["thinking"]]
    return 1 + sum(whole(e["accuracy"]) > whole(entry["accuracy"]) for e in rivals), len(rivals)


def page_slug(model):
    """A model page's folder: its display name as a slug (lfm3, qwen3-5-2b-q4-k-m), shorter than the
    interactive site's model_slug, which keeps Ollama's full tag (lfm3-latest)."""
    return publish.slug(publish.display_name(model))


def by_model(data):
    """Each model's results, thinking off first, main thread count first; models by best accuracy."""
    models = {}
    for entry in data["entries"]:
        models.setdefault(entry["model_slug"], []).append(entry)
    for entries in models.values():
        entries.sort(key=lambda e: (e["thinking"] != "off", not e["primary"], -e["threads"]))
    return sorted(models.values(), key=lambda entries: -max(e["accuracy"] for e in entries))


def site_header(index_html):
    """The interactive site's header; page() points its links back at the site from a subfolder."""
    return re.search(r'<header class="top">.*?</header>', index_html, re.S).group(0)


def page(*, title, description, path, root, body, header, data, extra_head=""):
    url = SITE_URL + path
    head_links = header.replace('href="#/', f'href="{root}#/')
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{esc(title)}</title>
  <meta name="description" content="{esc(description)}">
  <link rel="canonical" href="{url}">
  <meta property="og:type" content="website">
  <meta property="og:site_name" content="PebbleProbe">
  <meta property="og:title" content="{esc(title)}">
  <meta property="og:description" content="{esc(description)}">
  <meta property="og:url" content="{url}">
  <meta property="og:image" content="{SITE_URL}{PREVIEW_IMAGE}">
  <meta property="og:image:width" content="1280">
  <meta property="og:image:height" content="640">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="color-scheme" content="light dark">
  <link rel="icon" type="image/svg+xml" href="{root}logo.svg">
  <link rel="stylesheet" href="{root}style.css">
  <script>try {{ const t = localStorage.getItem("theme"); if (t) document.documentElement.dataset.theme = t; }} catch {{}}</script>{extra_head}
</head>
<body>
  <a class="skip" href="#app">Skip to results</a>
  {head_links}
  <main id="app" tabindex="-1">
{body}
  </main>
  <footer class="foot">
    <span>Suite {esc(data["suite"])} · protocol {esc(str(data["protocol"]))} · updated {esc(data["updated"])}</span>
    <span><a href="{DATASET_URL}">Dataset on Hugging Face</a> · <a href="{REPO_URL}">Source and raw results on GitHub</a></span>
  </footer>
  <script>
    document.getElementById("theme")?.addEventListener("click", () => {{
      const root = document.documentElement;
      const dark = root.dataset.theme ? root.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
      root.dataset.theme = dark ? "light" : "dark";
      try {{ localStorage.setItem("theme", root.dataset.theme); }} catch {{}}
    }});
  </script>
  <script data-goatcounter="{GOATCOUNTER}" async src="https://gc.zgo.at/count.js"></script>
</body>
</html>
"""


def summary_sentence(name, entries, data):
    """One sentence: each mode's accuracy, rank, time per case and memory."""
    total = data["totals"]["cases"]
    parts, scope = [], ""
    for e in entries:
        if not e["primary"]:
            continue
        place, of = rank(e, data["entries"])
        tied = any(o is not e and o["primary"] and o["thinking"] == e["thinking"] and whole(o["accuracy"]) == whole(e["accuracy"])
                   for o in data["entries"])
        if e["supported_cases"] != total:
            scope = " it can attempt (no vision)"
        parts.append(f"{pct(e['accuracy'])} with thinking {e['thinking']} ({'tied ' if tied else ''}{ordinal(place)} of {of}, "
                     f"{duration(e['median_s'])} per case, {gigabytes(e['peak_mem_gb'], e['mem_exact'])})")
    if not parts:
        return ""
    cases = next(e["supported_cases"] for e in entries if e["primary"])
    return (f"On a Raspberry Pi 5 with 8 GB, {name} passed " + " and ".join(parts)
            + f" of the {cases} cases{scope} in suite {data['suite']}.")


def model_card(e, data):
    place, of = rank(e, data["entries"])
    lo, hi = e["interval"] if e.get("interval") else (None, None)
    cells = [("Accuracy", pct(e["accuracy"])),
             ("95% interval", f"{whole(lo)}–{whole(hi)}%" if lo is not None else "—"),
             ("Rank", f"{place} of {of}" if e["primary"] else "—"),
             ("Hard cases", pct(e.get("hard_accuracy"))),
             ("Time per case", duration(e["median_s"])),
             ("Peak memory", gigabytes(e["peak_mem_gb"], e["mem_exact"])),
             ("Peak CPU", "—" if e.get("temp_peak") is None else f"{e['temp_peak']:.0f} °C"),
             ("Generation", "—" if e.get("decode_tok_s") is None else f"{e['decode_tok_s']:.1f} tok/s"),
             (f"{limit(e['timeout_s'])} timeouts" if e.get("timeout_s") else "Timeouts", f"{e['timeouts']:g}")]
    tags = "".join(f'<span class="tag warn">{esc(text)}</span>' for text in (e.get("flag"), e.get("threads_note")) if text)
    kv = "".join(f"<div><small>{esc(label)}</small><b>{esc(value)}</b></div>" for label, value in cells)
    return f"""      <div class="card pad">
        <h2 style="font-size:1rem;margin-bottom:8px"><span class="mode {e['thinking']}">Thinking {e['thinking']}</span>{'' if e['primary'] else f' · {e["threads"]} threads'}</h2>
        <div class="kv">{kv}</div>{f'<div style="margin-top:8px">{tags}</div>' if tags else ''}
      </div>"""


def track_table(entries, data):
    # Two short header lines, so both modes fit beside the track names on a phone.
    def label(e):
        return f"Thinking<br>{e['thinking']}" + ("" if e["primary"] else f"<br>{e['threads']} threads")
    head = "".join(f'<th class="num">{label(e)}</th>' for e in entries)
    rows = []
    for track in data["tracks"]:
        cells = "".join(f'<td class="num">{"can’t attempt" if e["tracks"][track["id"]] is None else pct(e["tracks"][track["id"]])}</td>'
                        for e in entries)
        rows.append(f"<tr><td>{esc(track['name'])}</td>{cells}</tr>")
    return (f'<div class="table-wrap"><table class="lb compact"><thead><tr><th>Track</th>{head}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def model_page(entries, data, meta, header):
    e0 = entries[0]
    name, slug, root = e0["name"], page_slug(e0["model"]), "../../"
    f = family(e0["model"], meta)
    maker = f.get("maker") or "Unknown maker"
    summary = summary_sentence(name, entries, data)
    modes = " and ".join(sorted({f"thinking {e['thinking']}" for e in entries}, key=lambda m: m.endswith("on")))
    title = f"{name} on Raspberry Pi 5 (8 GB): accuracy, speed and memory · PebbleProbe"
    description = summary or f"{name} on a Raspberry Pi 5 with 8 GB: accuracy, speed, memory and temperature."
    capabilities = "".join(f'<span class="tag">{esc(c)}</span>' for c in e0["capabilities"])
    limits = {e["timeout_s"] for e in entries if e.get("timeout_s")}
    limit_text = f" Each case has a {limit(limits.pop())} limit." if len(limits) == 1 else ""
    body = f"""    <div class="model-head">{logo(e0["model"], meta, root)}<div><h1>{esc(name)} on a Raspberry&nbsp;Pi&nbsp;5 (8&nbsp;GB)</h1>
      <div class="note" style="margin:0">{esc(maker)}{f' · {esc(f["family"])} family' if f.get("family") else ''} · <code>ollama pull {esc(e0["model"])}</code>{f' · {esc(e0["quantization"])}' if e0.get("quantization") else ''} · digest <code>{esc(e0["digest"])}</code></div>
      <div style="margin-top:4px">{capabilities}</div></div></div>
    <section class="section-first"><p class="lede">{esc(summary)}</p>
      <p><a href="{root}#/model/{esc(e0["model_slug"])}"><b>Open the interactive page</b></a>, with every case, its answer and why it failed ·
        <a href="{root}#/compare/{esc(e0["id"])}">Compare with another model</a> · <a href="{root}#/leaderboard">Leaderboard</a> · <a href="../">All models</a></p></section>
    <section class="section grid grid-2">
{chr(10).join(model_card(e, data) for e in entries)}
    </section>
    <section class="section"><h2>Accuracy per track ({data["tracks"][0]["cases"]} cases each)</h2>
      <div class="card pad">{track_table(entries, data)}</div></section>
    <section class="section prose"><h2>How it was measured</h2>
      <p>PebbleProbe runs {data["totals"]["cases"]} fixed cases in {len(data["tracks"])} tracks on the Pi itself, through Ollama, with {modes}.
        Every answer is checked deterministically, with no LLM judge: typed JSON values are compared exactly, free text is checked rule by rule,
        code runs against hidden tests in a sandbox, and tool use is judged by the calls made and the final state.{limit_text}
        Time per case is the median; memory is the peak used while the model was loaded.
        Compare results only within one thinking mode.</p>
      <p><a href="{REPO_URL}/blob/main/docs/METHODOLOGY.md">Methodology</a> · <a href="{REPO_URL}/blob/main/docs/ANALYSIS.md">Failure analysis</a> ·
        <a href="{REPO_URL}#quick-start">Run it yourself</a></p></section>"""
    return f"models/{slug}/", page(title=title, description=description, path=f"models/{slug}/", root=root,
                                    body=body, header=header, data=data)


def mode_cell(e):
    if e is None:
        return '<td class="num">—</td>'
    return (f'<td class="num"><b>{pct(e["accuracy"])}</b><br><small>{duration(e["median_s"])}<br>'
            f'{gigabytes(e["peak_mem_gb"], e["mem_exact"])}</small></td>')


def index_page(models, data, meta, header):
    root = "../"
    rows = []
    for entries in models:
        main = {e["thinking"]: e for e in entries if e["primary"]}
        e0 = entries[0]
        rows.append(f'<tr><td><div class="model-cell">{logo(e0["model"], meta, root, size="")}<div><a href="{esc(page_slug(e0["model"]))}/">{esc(e0["name"])}</a>'
                    f'<div class="note" style="margin:0">{esc(family(e0["model"], meta).get("maker", ""))}</div></div></div></td>'
                    f'{mode_cell(main.get("off"))}{mode_cell(main.get("on"))}</tr>')
    title = "Every local LLM tested on a Raspberry Pi 5 (8 GB) · PebbleProbe"
    description = (f"{len(models)} local LLMs benchmarked on a Raspberry Pi 5 with 8 GB, with thinking off and on: accuracy on "
                   f"{data['totals']['cases']} deterministic cases, time per case and peak memory.")
    dataset = {
        "@context": "https://schema.org", "@type": "Dataset",
        "name": "PebbleProbe: local LLM results on a Raspberry Pi 5 (8 GB)",
        "description": (f"Accuracy, speed, memory and temperature of {len(models)} local LLMs run through Ollama on a Raspberry Pi 5 "
                        f"with 8 GB, on {data['totals']['cases']} cases in {len(data['tracks'])} tracks "
                        f"({', '.join(t['name'] for t in data['tracks'])}), with thinking off and on. Every answer is checked "
                        f"deterministically, with no LLM judge. Suite {data['suite']}."),
        "url": SITE_URL + "models/", "sameAs": [REPO_URL, DATASET_URL], "license": "https://opensource.org/licenses/MIT",
        "isAccessibleForFree": True, "creator": {"@type": "Person", "name": "Mohammad Najafi"},
        "keywords": ["LLM benchmark", "Raspberry Pi 5", "Ollama", "edge AI", "local LLM", "small language models"],
        "version": data["suite"], "dateModified": data["updated"],
        "distribution": [{"@type": "DataDownload", "encodingFormat": "application/json", "contentUrl": SITE_URL + "data/site.json"}],
    }
    # "<" escaped, so no string in the data can close the script element early.
    # Built outside the f-string: Python 3.10 allows no backslash inside an f-string expression.
    ld_json = json.dumps(dataset, ensure_ascii=False).replace("<", "\\u003c")
    extra = f'\n  <script type="application/ld+json">{ld_json}</script>'
    body = f"""    <h1>Every model tested on a Raspberry&nbsp;Pi&nbsp;5 (8&nbsp;GB)</h1>
    <p class="lede">{esc(description)} Accuracy is the share of the cases a model can attempt; a text-only model isn’t scored on vision.
      Compare results only within one thinking mode.</p>
    <p><a href="{root}#/leaderboard"><b>Open the interactive leaderboard</b></a> · <a href="{root}#/compare">Compare two models</a> · <a href="{root}#/cases">Every case</a></p>
    <section class="section"><div class="card pad"><div class="table-wrap"><table class="lb compact">
      <thead><tr><th>Model</th><th class="num">Thinking<br>off</th><th class="num">Thinking<br>on</th></tr></thead>
      <tbody>{"".join(rows)}</tbody></table></div>
      <p class="note">Each cell: accuracy, median time per case and peak memory. — means not run in that mode.</p></div></section>"""
    return page(title=title, description=description, path="models/", root=root, body=body, header=header,
                data=data, extra_head=extra)


def sitemap(paths):
    # No <lastmod>: the newest run's date would miss page changes made without a new run, and
    # search engines ignore lastmod values that turn out to be inaccurate.
    urls = "".join(f"  <url><loc>{SITE_URL}{path}</loc></url>\n" for path in paths)
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{urls}</urlset>\n'


def write(source, site, data):
    """Write the model pages and the sitemap for the shown suite's data into site/, reading the
    hand-written meta.json and index.html from source/ (the same folder, except in tests)."""
    source, site = Path(source), Path(site)
    meta = json.loads((source / "meta.json").read_text())
    header = site_header((source / "index.html").read_text())
    out = site / "models"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir()
    models = by_model(data)
    slugs = [page_slug(entries[0]["model"]) for entries in models]
    if len(set(slugs)) != len(slugs):
        raise ValueError(f"two models share a page: {sorted(slugs)}")
    paths = ["", "models/"]
    for entries in models:
        path, text = model_page(entries, data, meta, header)
        (site / path).mkdir(parents=True)
        (site / path / "index.html").write_text(text)
        paths.append(path)
    (out / "index.html").write_text(index_page(models, data, meta, header))
    (site / "sitemap.xml").write_text(sitemap(paths))
    return paths
