#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
GUC blog.html 列表自动回写（幂等 / CRLF 保留 / 最小 diff）

背景（2026-12-09 分叉事故复盘）：
  generate_blog_static_pages.py 只负责生成 /blog/<slug>.html、改站内旧链接、
  更新 sitemap，从不回写 blog.html 的 #posts-grid 卡片列表。
  结果 12-07~09 三篇文章线上 200、进了 sitemap，但列表页看不到 ——
  浪费了新内容的抓取与内链价值（SEO 视角的结构性缺陷）。

本脚本作为发布管线的一步：对每篇"静态页已生成"的文章，若列表缺卡片，
按现有卡片格式补入 #posts-grid 头部。已存在的卡片一律不动（幂等、最小 diff）。

用法：
  python sync_blog_listing.py --dry-run              # 只预览，不写文件
  python sync_blog_listing.py                        # 实际回写（写前自动备份）
  python sync_blog_listing.py --only-slug a,b        # 只同步指定 slug
  python sync_blog_listing.py --verbose              # 打印逐条决策

安全约束：
  - 只写 ROOT/blog.html 一个文件；写前备份到 DATA/blog.html.bak-sync-<timestamp>
  - 保留原文件 CRLF（读/写均 newline=''），只做头部 insert，不重排既有卡片
  - 以 /blog/<slug>.html 链接存在与否作为去重键，重复运行不会产生重复卡片
  - 静态页不存在的文章不进列表（避免列表出现 404）
"""
import os
import re
import sys
import json
import shutil
from datetime import datetime
from html import escape as esc

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, ".workbuddy", "data")
BLOG_DIR = os.path.join(ROOT, "blog")
LISTING = os.path.join(ROOT, "blog.html")

POSTS_PATH = os.path.join(DATA, "blog-posts.json")
IMAGES_PATH = os.path.join(DATA, "blog-post-images.json")

MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]
GRID_RE = re.compile(r'(<div class="posts-grid posts-grid-inner" id="posts-grid">)')
CARD_RE = re.compile(r'<article class="post-card[^"]*"[^>]*data-release="(\d{8})"')


def iso_date(p):
    """与 generate_blog_static_pages.py 的 iso_date 同语义（够用即可）。"""
    raw = str((p.get("date") or "").strip())
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", raw)
    if m:
        return raw
    m = re.match(r"^(\d{4})-(\d{2})$", raw)
    if m:
        return "%s-%s-01" % (m.group(1), m.group(2))
    mon_map = {name.lower(): i + 1 for i, name in enumerate(MONTHS)}
    for k, v in list(mon_map.items()):
        mon_map[k[:3]] = v
    m = re.match(r"^([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s*(\d{4})?$", raw)
    if m and m.group(1).lower() in mon_map:
        return "%s-%02d-%02d" % (m.group(3) or "2026",
                                mon_map[m.group(1).lower()],
                                max(1, min(28, int(m.group(2)))))
    return "2026-03-24"


def human_date(iso_d):
    y, m, d = iso_d.split("-")[:3]
    return "%s %d, %s" % (MONTHS[int(m) - 1], int(d), y)


def feat_image(p, images):
    img = p.get("image") or images.get(str(p.get("id"))) or images.get(p.get("id")) \
        or "assets/parts/part_044_engine_piston.jpg"
    img = str(img)
    if img.startswith("http"):
        return img
    return "/" + img.lstrip("/")


def data_cat(p):
    """article category -> 列表筛选桶（沿用现有 data-cat 取值）。"""
    cat = str(p.get("category") or "")
    if "Trade Show" in cat or "Automechanika" in cat or "Canton Fair" in cat or "AMS" in cat:
        return "trade-shows"
    if "Vehicle" in cat:
        return "vehicles"
    return "parts"


def readtime_text(p):
    rt = p.get("readtime") or p.get("readTime") or "6"
    rt = str(rt)
    return rt if "min" in rt.lower() else rt + " min read"


def render_card(p, slug, images):
    """按 blog.html 现有卡片模板渲染单行 <article>，不引入新 class。"""
    url = "/blog/%s.html" % slug
    title = esc(p.get("title") or "Untitled")
    desc = esc(p.get("description") or p.get("excerpt") or "")
    img = esc(feat_image(p, images))
    alt = esc(str(p.get("title") or "")[:160])
    label = esc(p.get("category") or "Auto Parts Sourcing")
    d = human_date(iso_date(p))
    rt = esc(readtime_text(p))
    release = iso_date(p).replace("-", "")
    return (
        '<article class="post-card featured" data-cat="%s" data-release="%s">'
        '<div class="post-card-img"><img src="%s" alt="%s" loading="lazy">'
        '<span class="post-cat-label">%s</span></div>'
        '<div class="post-card-body"><p class="post-meta">%s &nbsp;·&nbsp; %s</p>'
        '<h2 class="post-title"><a href="%s">%s</a></h2>'
        '<p class="post-excerpt">%s</p>'
        '<a class="post-read-more" href="%s">Read Full Article →</a></div></article>'
        % (data_cat(p), release, img, alt, label, d, rt, url, title, desc, url)
    )


def sync_listing(dry_run=False, only_slug=None, verbose=False):
    """返回 (inserted_slugs, backup_path_or_None)。"""
    posts = json.load(open(POSTS_PATH, encoding="utf-8"))
    images = json.load(open(IMAGES_PATH, encoding="utf-8"))
    html = open(LISTING, encoding="utf-8", newline="").read()

    if not GRID_RE.search(html):
        raise RuntimeError("posts-grid anchor not found in blog.html — abort, no write")

    wanted = set(x.strip() for x in only_slug.split(",") if x.strip()) if only_slug else None
    missing = []
    for p in posts:
        slug = str(p.get("slug") or "").strip()
        if not slug or (wanted is not None and slug not in wanted):
            continue
        page = os.path.join(BLOG_DIR, slug + ".html")
        if not os.path.exists(page):
            if verbose:
                print("  skip(no static page): %s" % slug)
            continue
        if ("/blog/%s.html" % slug) in html:
            if verbose:
                print("  skip(already listed): %s" % slug)
            continue
        missing.append((slug, p))

    if not missing:
        print("blog listing: already up to date (0 card inserted)")
        return [], None

    # 按发布日期升序补入（旧文先插）：每篇插到"首个比它更早的既有卡片"之前；
    # 若比全列表都旧则追加到 grid 末尾。只做局部 insert，不重排既有卡片 DOM。
    missing.sort(key=lambda pair: iso_date(pair[1]))
    grid_end = GRID_RE.search(html).end()
    for slug, p in missing:
        card = render_card(p, slug, images)
        rel = int(iso_date(p).replace("-", ""))
        pos = None
        for m in CARD_RE.finditer(html, grid_end):
            if int(m.group(1)) < rel:
                pos = m.start()          # 插到该 <article> 前（html[:pos] 已含缩进）
                break
        if pos is not None:
            html = html[:pos] + card + "\r\n    " + html[pos:]
        else:
            cards = list(CARD_RE.finditer(html, grid_end))
            if cards:
                end = html.find("</article>", cards[-1].start())
                pos = end + len("</article>") if end >= 0 else grid_end
            else:
                pos = grid_end
            html = html[:pos] + "\r\n    " + card + html[pos:]

    slugs = [s for s, _ in missing]
    if dry_run:
        print("blog listing DRY-RUN: %d card(s) would be inserted: %s"
              % (len(slugs), ", ".join(slugs)))
        return slugs, None

    bak = os.path.join(DATA, "blog.html.bak-sync-" + datetime.now().strftime("%Y%m%d%H%M%S"))
    shutil.copy2(LISTING, bak)
    with open(LISTING, "w", encoding="utf-8", newline="") as fh:
        fh.write(html)

    # 写后自检：每张新卡片恰好出现一次，CRLF 未退化
    check = open(LISTING, encoding="utf-8", newline="").read()
    for slug in slugs:
        n = check.count('/blog/%s.html' % slug)
        if n < 2:  # 卡片里有两个链接（标题 + Read Full Article）
            raise RuntimeError("post-write check failed for %s (links=%d)" % (slug, n))
    if check.count("\n") != check.count("\r\n"):
        raise RuntimeError("CRLF degraded after write — abort")
    print("blog listing synced: %d card(s) inserted: %s" % (len(slugs), ", ".join(slugs)))
    print("  backup: %s" % bak)
    return slugs, bak


if __name__ == "__main__":
    sync_listing(
        dry_run="--dry-run" in sys.argv,
        verbose="--verbose" in sys.argv,
        only_slug=sys.argv[sys.argv.index("--only-slug") + 1]
        if "--only-slug" in sys.argv and sys.argv.index("--only-slug") + 1 < len(sys.argv)
        else None,
    )
