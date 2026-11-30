#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
22-build-blog-anchor-links.py
=============================
博客文内锚文本打通 + 文章间互链：把博客正文里的零件关键词链接到对应产品页 / 分类页，
并在文末挂 "Related Articles" 模块，把文章互相关联起来。

做法：
  1) 行内锚：正文首次出现的零件词（oil cooler / brake pad / tie rod ...）→ 包成
     <a href="/parts/<slug>.html">，每篇最多 3 个，避免堆砌。
  2) 文末模块：每篇加一个 "Parts mentioned in this guide" 区块，
     列出 4-6 个最相关产品 + 1 个分类页入口，把博客流量导向产品页。
  3) Related Articles：每篇挂 4 篇同簇相关文章。**候选按 IDF 加权 + 全局配额分配**，
     避免热门文章被几十个页面反复指向（兄弟站点 kingmay 做到 28/28 篇每篇 4 条）。

安全约束：
  · 只在 <article> 正文里改，不动导航/页脚/已有链接
  · 已有 <a>...</a> 区间整体跳过（不会嵌套链接）
  · 注入后打哨兵注释，重复运行不重复注入（幂等）

用法：python 22-build-blog-anchor-links.py [--dry-run] [--limit N] [--rebuild-related]
"""
import argparse
import glob
import html
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding='utf-8')
BLOG_DIR = os.path.join(ROOT, 'blog')
CATALOG = os.path.join(ROOT, '.workbuddy', 'data', 'product-catalog.json')
POSTS = os.path.join(ROOT, '.workbuddy', 'data', 'blog-posts.json')
SITE = 'https://www.global-ucars.com'

SENTINEL = '<!--BLOG-PARTS:INJECTED-->'
REL_SENTINEL = '<!--BLOG-RELATED:INJECTED-->'
MAX_INLINE = 3
MAX_BLOCK = 6
MAX_RELATED = 4
MAX_RELATED_PER_CAT = 2
# 单篇文章最多被多少个页面指向 —— 防止「一个热门页被 50 个页面指向」
MAX_PAGES_PER_TARGET = 10

# 允许做行内锚的词（单词需有区分度；多词组合需完整出现）
SINGLE_OK = {'alternator', 'radiator', 'thermostat', 'condenser', 'evaporator',
             'clutch', 'bumper', 'mirror', 'wiper', 'flywheel'}
MULTI_ALIASES = [
    'oil cooler', 'brake pad', 'brake disc', 'brake kit', 'tie rod', 'tie rod end',
    'control arm', 'ball joint', 'shock absorber', 'strut mount', 'wheel hub bearing',
    'wheel bearing', 'starter motor', 'oxygen sensor', 'water pump', 'fuel injector',
    'spark plug', 'ignition coil', 'throttle body', 'stabilizer link', 'steering knuckle',
    'drive shaft', 'cv joint', 'door lock', 'expansion tank', 'heater core', 'wiper blade',
    'headlight', 'tail light', 'fog light', 'cabin air filter', 'oil filter', 'air filter',
    'fuel filter', 'fuel pump', 'engine mount', 'cylinder head gasket', 'piston ring',
    'timing belt', 'timing chain', 'crank shaft', 'crankshaft', 'alternator and starter',
    'windshield wiper', 'rear shock absorber', 'front shock absorber',
]

STOP_PREFIX = ('front ', 'rear ', 'left ', 'right ', 'upper ', 'lower ', 'complete ', 'assembled ')


def esc(s):
    return html.escape(str(s if s is not None else ''), quote=True)


def load_catalog():
    cat = json.load(open(CATALOG, encoding='utf-8'))
    if isinstance(cat, dict):
        return cat['products'], cat.get('type_pages', [])
    return cat, []


def build_keyword_map(products, type_pages):
    """关键词 → (slug, 显示名, 权重)；只用有区分度的完整词组，避免把 "Lower Control" 这种截断词做锚"""
    kw = {}

    def offer(term, slug, disp, weight):
        term = term.strip().lower()
        if len(term) < 5 or len(term.split()) > 3:
            return
        if ' ' not in term and term not in SINGLE_OK:
            return
        if term not in kw or weight > kw[term][2]:
            kw[term] = (slug, disp, weight)

    # 1) 产品的 sub_category（完整词组）
    for p in products:
        sub = (p.get('sub_category') or '').strip()
        if not sub:
            continue
        offer(sub, p['slug'], sub, 10 + len(sub) + (3 if p.get('source') == 'existing' else 0))
    # 2) 精选别名 → 最匹配的产品
    for alias in MULTI_ALIASES:
        best = None
        for p in products:
            sub = (p.get('sub_category') or '').lower()
            if alias in sub or sub in alias:
                cand = (10 + len(alias) + (3 if p.get('source') == 'existing' else 0), p)
                if not best or cand[0] > best[0]:
                    best = cand
        if best:
            offer(alias, best[1]['slug'], best[1].get('sub_category') or alias, best[0])
    # 3) 分类 hub 页（泛类型）作为兜底锚点
    for tp in type_pages:
        sub = (tp.get('sub_category') or '').strip()
        if sub:
            offer(sub, tp['slug'], sub, 8)
    return kw


# 受保护片段：完整 <a>…</a>（含内文，避免嵌套链接）、HTML 注释、以及任意标签内部。
# 只保护 <a> 会让注入落到 alt="" / title="" 等属性值里，把 HTML 塞进 alt 文本。
PROTECT_RE = re.compile(r'<a\b[^>]*>.*?</a>|<!--.*?-->|<[^>]*>', re.S | re.I)


def split_links(body):
    """把正文切成 [普通文本段, 受保护段, 普通文本段, ...]

    受保护段既不注入也不参与关键词命中统计。
    """
    parts = []
    last = 0
    for m in PROTECT_RE.finditer(body):
        if m.start() > last:
            parts.append((False, body[last:m.start()]))
        parts.append((True, m.group(0)))
        last = m.end()
    if last < len(body):
        parts.append((False, body[last:]))
    return parts


def inject_inline(body, kw, used_slugs):
    """在正文首次出现的零件词上加链接；返回 (新正文, 命中数)"""
    hits = 0
    used_terms = set()
    new_parts = []
    for seg_is_link, seg in split_links(body):
        if seg_is_link or hits >= MAX_INLINE:
            new_parts.append(seg)
            continue
        out = seg
        for term, (slug, disp, _w) in sorted(kw.items(), key=lambda x: -len(x[0])):
            if hits >= MAX_INLINE:
                break
            if term in used_terms or slug in used_slugs:
                continue
            pat = re.compile(r'(?<![\w-])(' + re.escape(term) + r')(?![\w-])', re.I)
            m = pat.search(out)
            if not m:
                continue
            txt = m.group(1)
            if len(txt) < 5 or len(txt) > 50:
                continue
            out = out[:m.start()] + '<a href="/parts/%s.html">%s</a>' % (slug, txt) + out[m.end():]
            used_terms.add(term)
            used_slugs.add(slug)
            hits += 1
        new_parts.append(out)
    return ''.join(new_parts), hits


def pick_related(body_lower, kw, products_by_slug):
    """按正文命中的关键词挑选相关产品"""
    score = defaultdict(float)
    for term, (slug, disp, w) in kw.items():
        if len(term) < 5:
            continue
        if re.search(r'(?<![\w-])' + re.escape(term) + r'(?![\w-])', body_lower):
            score[slug] += w
    ranked = sorted(score.items(), key=lambda x: -x[1])
    out = []
    for slug, sc in ranked:
        p = products_by_slug.get(slug)
        if not p:
            continue
        out.append(p)
        if len(out) >= MAX_BLOCK:
            break
    return out


def build_block(related):
    if not related:
        return ''
    items = ''.join(
        '<li><a href="/parts/%s.html">%s</a></li>' % (esc(p['slug']), esc(p.get('name', '')[:90]))
        for p in related)
    return ("""
    <section class="bp-parts-block" style="margin:28px 0 8px;padding:18px 20px;border:1px solid #e2e8f0;border-radius:12px;background:#f8fafc;">
      <h2 style="font-size:1.15rem;margin:0 0 10px;color:#0d1f3c;">Parts mentioned in this guide</h2>
      <ul style="margin:0 0 10px 18px;font-size:.95rem;line-height:1.7;">
        %s
      </ul>
      <p style="margin:0;font-size:.88rem;color:#64748b;">Every SKU above is quoted FOB Guangzhou with MOQ 10 pieces and a 12-month warranty.
        Full catalogue: <a href="/parts/index.html" style="color:#c8102e;font-weight:600;">all parts</a>.</p>
    </section>""" % items)


# --------------------------------------------------------------------------
# Related Articles
# --------------------------------------------------------------------------
# 文章间互链用的停用词（与评分卡/改写脚本同一份口径）
STOP = set(
    'a an the of for to in on and or with from by at as is are be it its your you yours '
    'how what why when can do does vs about into that this these those their them they '
    'his her'.split())

# 全站通用词：出现得太多，不能用来判断「相关」
GENERIC = {'china', 'chinese', 'wholesale', 'guide', 'sourcing', 'source', 'parts',
           'part', 'auto', 'oem', 'aftermarket', 'system', 'kit', 'complete', 'quality',
           'price', 'pricing', 'supplier', 'suppliers', 'export', 'import', 'market'}


def _tok(x):
    """把 title / keywords / tags 压成内容词集合。"""
    if isinstance(x, (list, tuple)):
        x = ' '.join(str(i) for i in x)
    s = re.sub(r'<[^>]+>', ' ', str(x or '')).lower()
    return set(w for w in re.findall(r'[a-z0-9]+', s) if w not in STOP and len(w) > 2)


def load_posts():
    try:
        posts = json.load(open(POSTS, encoding='utf-8'))
    except Exception:
        return []
    if isinstance(posts, dict):
        posts = posts.get('posts') or []
    out = []
    for p in posts:
        if not isinstance(p, dict):
            continue
        sl = (p.get('slug') or '').strip()
        if not sl:
            continue
        out.append({
            'slug': sl,
            'title': (p.get('title') or '').strip(),
            'category': (p.get('category') or '').strip(),
            'tokens': _tok(p.get('title')) | _tok(p.get('keywords')) | _tok(p.get('tags')),
        })
    return out


def build_idf(posts):
    """IDF：越是全站都有的词，越没有区分度。

    没有这一层时，"hyundai kia parts wholesale china" 这类泛词会把
    几乎所有页面的相似度都拉高，最后 50 多个页面全指向同一篇热门文。
    """
    df = Counter()
    for p in posts:
        for t in p['tokens']:
            df[t] += 1
    n = max(2, len(posts))

    def idf(t):
        return math.log(n / float(df.get(t, 1)))

    return df, idf


def assign_related(pages, posts, df, idf):
    """全局分配：每个页面 4 篇目标，且任何一篇被指向的页面数不超过 MAX_PAGES_PER_TARGET。

    返回 {slug: [目标 slug, ...]}
    """
    # 候选打分：IDF 加权的词重叠 + 少量同分类加成
    cand = {}
    for page in pages:
        me = page['tokens']
        scored = []
        for p in posts:
            if p['slug'] == page['slug']:
                continue
            if not os.path.isfile(os.path.join(BLOG_DIR, p['slug'] + '.html')):
                continue
            shared = me & p['tokens']
            if not shared:
                continue
            s = sum(idf(t) for t in shared)
            s -= 0.9 * sum(1 for t in shared if t in GENERIC)
            if p['category'] and p['category'] == page['category']:
                s += 0.6
            if s <= 0:
                continue
            scored.append((s, p))
        scored.sort(key=lambda x: (-x[0], x[1]['slug']))
        cand[page['slug']] = scored

    # 贪心分配：高分优先，兼顾每个目标的曝光配额与分类多样性
    used_pages = Counter()
    per_cat = defaultdict(lambda: defaultdict(int))
    chosen = defaultdict(list)
    triples = []
    for slug, lst in cand.items():
        for i, (s, p) in enumerate(lst):
            triples.append((s, -i, slug, p))
    triples.sort(key=lambda x: (-x[0], -x[1], x[2]))
    for _s, _i, slug, p in triples:
        if len(chosen[slug]) >= MAX_RELATED:
            continue
        if used_pages[p['slug']] >= MAX_PAGES_PER_TARGET:
            continue
        if per_cat[slug][p['category']] >= MAX_RELATED_PER_CAT:
            continue
        if p['slug'] in chosen[slug]:
            continue
        chosen[slug].append(p['slug'])
        used_pages[p['slug']] += 1
        per_cat[slug][p['category']] += 1

    # 第二轮：放宽配额补齐没拿够的页面（宁可多指向几篇，也不留空页）
    for slug, lst in cand.items():
        for _s, p in lst:
            if len(chosen[slug]) >= MAX_RELATED:
                break
            if p['slug'] in chosen[slug]:
                continue
            if used_pages[p['slug']] >= MAX_PAGES_PER_TARGET * 3:
                continue
            if per_cat[slug][p['category']] >= MAX_RELATED_PER_CAT + 2:
                continue
            chosen[slug].append(p['slug'])
            used_pages[p['slug']] += 1
            per_cat[slug][p['category']] += 1

    # 第三轮：兜底——一个候选都没有的页面，用「哪怕只共享一个泛词」也给它挂上，
    # 保证每页都有互链（兄弟站点 kingmay 是 28/28 全覆盖）
    for slug, lst in cand.items():
        if chosen[slug]:
            continue
        for p in posts:
            if p['slug'] == slug:
                continue
            if not os.path.isfile(os.path.join(BLOG_DIR, p['slug'] + '.html')):
                continue
            if used_pages[p['slug']] >= MAX_PAGES_PER_TARGET * 4:
                continue
            chosen[slug].append(p['slug'])
            used_pages[p['slug']] += 1
            break
    return chosen


def build_related_block(related_slugs, post_by_slug):
    if not related_slugs:
        return ''
    items = ''.join(
        '<li><a href="/blog/%s.html">%s</a></li>'
        % (esc(s), esc((post_by_slug.get(s) or {}).get('title', s)[:110]))
        for s in related_slugs)
    return ("""
    <section class="blog-related" style="margin:28px 0 8px;padding:18px 20px;border:1px solid #e2e8f0;border-radius:12px;background:#f8fafc;">
      %s
      <h2 style="font-size:1.15rem;margin:0 0 10px;color:#0d1f3c;">Related Articles</h2>
      <ul style="margin:0 0 0 18px;font-size:.95rem;line-height:1.7;">
        %s
      </ul>
    </section>""" % (REL_SENTINEL, items))


REL_SECTION_RE = re.compile(r'\s*<section class="blog-related".*?</section>', re.S)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--limit', type=int, default=0)
    ap.add_argument('--no-related', action='store_true', help='skip the Related Articles block')
    ap.add_argument('--rebuild-related', action='store_true',
                    help='strip existing Related Articles blocks and re-inject with fresh scoring')
    args = ap.parse_args()

    products, type_pages = load_catalog()
    kw = build_keyword_map(products, type_pages)
    products_by_slug = {p['slug']: p for p in products}
    for tp in type_pages:
        products_by_slug.setdefault(tp['slug'], tp)
    print('关键词表：%d 个（可做行内锚）' % len(kw))

    posts = load_posts()
    post_by_slug = {p['slug']: p for p in posts}
    df, idf = build_idf(posts)
    print('文章库：%d 篇（Related Articles 互链用）' % len(posts))

    files = sorted(glob.glob(os.path.join(BLOG_DIR, '*.html')))
    if args.limit:
        files = files[:args.limit]

    # --- 读全部页面 ---
    docs = []
    for f in files:
        s = open(f, encoding='utf-8', errors='ignore').read()
        m = re.search(r'(<article[^>]*>)(.*?)(</article>)', s, re.S)
        if not m:
            continue
        slug = os.path.splitext(os.path.basename(f))[0]
        page_title = ''
        mh = re.search(r'<h1[^>]*>(.*?)</h1>', s, re.S | re.I)
        if mh:
            page_title = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', mh.group(1))).strip()
        known = post_by_slug.get(slug)
        tokens = known['tokens'] if known else _tok(page_title)
        docs.append({'file': f, 'slug': slug, 'src': s, 'm': m, 'body': m.group(2),
                      'tokens': tokens, 'known': known is not None,
                      'category': known['category'] if known else ''})
    print('页面：%d 篇（可注入 %d 篇）' % (len(files), len(docs)))

    # --- Related Articles 全局分配 ---
    chosen = {}
    if not args.no_related:
        chosen = assign_related(docs, posts, df, idf)
        if chosen:
            tg = Counter()
            for lst in chosen.values():
                tg.update(lst)
            print('Related Articles：%d 个不同目标，最多的一篇被 %d 个页面指向'
                  % (len(tg), tg.most_common(1)[0][1] if tg else 0))

    n_inj = n_skip = n_inline = n_block = n_rel = n_strip = 0
    for d in docs:
        s = d['src']
        body = d['body']
        new_body = body
        hits = 0
        block = ''
        changed = False

        # --- 0) 需要重建时，先剥掉旧的 Related Articles 块 ---
        if args.rebuild_related and REL_SENTINEL in s:
            new_body = REL_SECTION_RE.sub('', new_body)
            n_strip += 1
            changed = True

        # --- 1) 行内锚 + 文末零件模块（老逻辑，哨兵保护，幂等） ---
        if SENTINEL not in s:
            low = body.lower()
            related = pick_related(low, kw, products_by_slug)
            used = set()
            # 注意：输入必须是 new_body 而不是 body —— 否则会把上面剥掉的旧互链块又带回来
            new_body, hits = inject_inline(new_body, kw, used)
            block = build_block(related)
            if block:
                new_body = new_body + block
            changed = True

        # --- 2) Related Articles 互链模块 ---
        if not args.no_related and REL_SENTINEL not in new_body:
            targets = chosen.get(d['slug']) or []
            if not targets:
                print("  [warn] 无互链目标: %s" % d['slug'])
            rblock = build_related_block(targets, post_by_slug)
            if rblock:
                pb = re.search(r'<section class="bp-parts-block".*?</section>', new_body, re.S)
                if pb:
                    new_body = new_body[:pb.start()] + rblock + new_body[pb.start():]
                else:
                    new_body = new_body + rblock
                changed = True
                n_rel += 1

        if not changed:
            n_skip += 1
            continue
        m = d['m']
        s = s[:m.start()] + m.group(1) + new_body + m.group(3) + s[m.end():]
        if block and SENTINEL not in s:
            s = s.replace('<article>', '<article>\n' + SENTINEL, 1)
        if not args.dry_run:
            open(d['file'], 'w', encoding='utf-8').write(s)
        n_inj += 1
        n_inline += hits
        n_block += 1 if block else 0
    print('处理：注入 %d 篇 / 跳过 %d 篇；行内锚 %d 个；文末模块 %d 个；Related Articles %d 个；剥除旧块 %d 个'
          % (n_inj, n_skip, n_inline, n_block, n_rel, n_strip))
    if args.dry_run:
        print('[dry-run] 未写盘')


if __name__ == '__main__':
    main()
