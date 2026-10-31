"""Renders README.md and docs/*.md into the documentation site.

    python site/build.py [--out site/_build]

Needs the `markdown` package. Links between pages become .html links,
links to other files in the repository point at GitHub, and the fonts
in site/fonts are copied in, so the site renders the same offline."""
from __future__ import annotations

import argparse
import html
import re
import shutil
from pathlib import Path

import markdown

ROOT = Path(__file__).resolve().parents[1]
REPO = "https://github.com/JetBrains-Research/acadus-exp"
SIBLING = ("Acadus plugin docs", "https://crispy-umbrella-o85wk21.pages.github.io/")
FONTS = ROOT / "site" / "fonts"

PAGES = [
    ("index", "README.md", "Overview"),
    ("getting-started", "docs/getting-started.md", "Getting started"),
    ("artifacts", "docs/artifacts.md", "Artifacts"),
    ("manifest", "docs/manifest.md", "Manifest"),
    ("configuration", "docs/configuration.md", "Compute configuration"),
    ("running", "docs/running.md", "Running a producer"),
    ("remote", "docs/remote.md", "Remote hosts"),
    ("support", "docs/support.md", "Support matrix"),
    ("experiments", "docs/experiments.md", "Experiments"),
    ("trackers", "docs/trackers.md", "Trackers"),
    ("cli", "docs/cli.md", "Commands"),
    ("mcp", "docs/mcp.md", "MCP server"),
    ("run-format", "docs/run-format.md", "Run format"),
    ("implementations", "docs/implementations.md", "Implementation records"),
    ("architecture", "docs/architecture.md", "Architecture"),
]

TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<link rel="stylesheet" href="fonts/fonts.css">
<link rel="stylesheet" href="site.css">
</head>
<body class="{body_class}">
<div class="page">
<nav class="rail" aria-label="Documentation">
  <a class="brand" href="index.html"><span class="word">Acadus<span>.</span></span><span class="sub">acadus-exp {version} docs</span></a>
  {nav}
  <div class="rail-foot"><a href="{sibling_url}">{sibling}</a><br><a href="{repo}">source on GitHub</a><br>MIT licensed</div>
</nav>
<main>
  <article class="doc">
    <div class="eyebrow"><b>{label}</b><span>{source}</span></div>
    {body}
  </article>
  {pager}
</main>
</div>
</body>
</html>
"""


def page_for(path: str) -> str | None:
    for slug, src, _ in PAGES:
        if path == src or path == Path(src).name:
            return slug
    return None


def rewrite_link(target: str, source: str) -> str:
    if re.match(r"^[a-z]+:|^#|^mailto:", target):
        return target
    path, _, anchor = target.partition("#")
    base = Path(source).parent
    resolved = (base / path).as_posix() if path else source
    resolved = re.sub(r"(^|/)\./", r"\1", resolved)
    while "/../" in f"/{resolved}":
        resolved = re.sub(r"[^/]+/\.\./", "", resolved, count=1)
    if resolved.startswith("docs/images/") or resolved.startswith("images/"):
        return "images/" + resolved.rsplit("images/", 1)[1]
    slug = page_for(resolved)
    if slug:
        return f"{slug}.html" + (f"#{anchor}" if anchor else "")
    kind = "tree" if not Path(resolved).suffix else "blob"
    return f"{REPO}/{kind}/main/{resolved}" + (f"#{anchor}" if anchor else "")


def render(src: str) -> tuple[str, str]:
    text = (ROOT / src).read_text(encoding="utf-8")
    text = re.sub(r"<!-- header.*?<!-- /header -->\n*", "", text, flags=re.S)
    md = markdown.Markdown(extensions=["tables", "fenced_code", "toc"],
                           extension_configs={"toc": {"permalink": "#", "permalink_class": "anchor"}})
    # GitHub renders an escaped pipe inside a table's code span as a pipe;
    # python-markdown keeps the backslash.
    body = md.convert(text).replace("\\|", "|")
    body = re.sub(r'(href|src)="([^"]+)"', lambda m: f'{m.group(1)}="{rewrite_link(html.unescape(m.group(2)), src)}"', body)
    title = re.search(r"<h1[^>]*>(.*?)</h1>", body, re.S)
    return body, re.sub(r"<[^>]+>", "", title.group(1)).strip() if title else src


def build(out: Path) -> None:
    import tomllib
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    if out.exists():
        shutil.rmtree(out)
    (out / "fonts").mkdir(parents=True)
    for f in FONTS.iterdir():
        shutil.copy(f, out / "fonts" / f.name)
    shutil.copy(ROOT / "site" / "site.css", out / "site.css")
    shutil.copytree(ROOT / "docs" / "images", out / "images")
    (out / ".nojekyll").write_text("")
    for i, (slug, src, label) in enumerate(PAGES):
        body, title = render(src)
        nav = "\n  ".join(
            f'<a class="nav" href="{s}.html"{" aria-current=\"page\"" if s == slug else ""}>'
            f'<span class="n">{j + 1:02d}</span><span class="w">{html.escape(lab)}</span></a>'
            for j, (s, _, lab) in enumerate(PAGES))
        prev_, next_ = (PAGES[i - 1] if i else None), (PAGES[i + 1] if i + 1 < len(PAGES) else None)
        pager = '<nav class="pager">' + (
            f'<a href="{prev_[0]}.html"><span>previous</span>{html.escape(prev_[2])}</a>' if prev_ else "<span></span>") + (
            f'<a href="{next_[0]}.html" style="text-align:right"><span>next</span>{html.escape(next_[2])}</a>' if next_ else "") + "</nav>"
        (out / f"{slug}.html").write_text(TEMPLATE.format(
            title=html.escape("acadus-exp" if slug == "index" else f"{title}: acadus-exp"), body_class="home" if slug == "index" else "",
            version=version, nav=nav, repo=REPO, sibling=html.escape(SIBLING[0]), sibling_url=SIBLING[1], label=html.escape(label), source=html.escape(src), body=body,
            pager=pager), encoding="utf-8")
    print(f"built {len(PAGES)} pages into {out}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--out", default=str(ROOT / "site" / "_build"))
    build(Path(ap.parse_args().out))
