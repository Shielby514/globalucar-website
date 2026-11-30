# -*- coding: utf-8 -*-
"""
GSC 收录 / 流量 台账 + 单周报 / 双周报

背景：GSC API 未配置（无服务账号密钥），历史 4 次自动化都卡在登录上。
本脚本因此不依赖任何 Google API，改为「结构化台账 + 本地事实关联 + 决策框架判定」：
  - 人工从 GSC 后台抄一次数字（或导入 GSC 导出的 CSV），一条命令写进台账；
  - 脚本自动拉取本地权威事实（已发布页数 / sitemap URL 数 / 队列剩余 / 内链深度），
    与 GSC 的收录、展现、点击做关联，算出收录率和「提交→收录」滞后；
  - 按用户设定的判断框架给出「维持 / 加注 / 暂缓」的明确建议，避免凭感觉放量。

用法：
  # 1) 录入本周数据（GSC 后台抄数）
  python gsc_weekly_report.py --add --indexed 12 --discovered 4424 \
      --impressions 30 --clicks 0 --position 58.2

  # 2) 或导入 GSC「效果」报告导出的 CSV（按周聚合最后 7 天）
  python gsc_weekly_report.py --from-performance-csv ~/Downloads/Performance.csv

  # 3) 出报告
  python gsc_weekly_report.py --report            # 周报
  python gsc_weekly_report.py --report --biweekly # 双周报

  # 4) 直接从 GSC API 拉取并写一条快照（OAuth 跑过 gsc_oauth_setup.py 后才可用）
  python gsc_weekly_report.py --fetch-from-api --days 7
  python gsc_weekly_report.py --fetch-from-api --days 14

输出：
  .workbuddy/data/gsc-ledger.json
  .workbuddy/reports/gsc-weekly-YYYY-MM-DD.md
  .workbuddy/reports/gsc-biweekly-YYYY-MM-DD.md
"""
import argparse
import csv
import json
import os
import re
import statistics
import sys
from datetime import datetime, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(BASE, '.workbuddy', 'data')
REPORTS = os.path.join(BASE, '.workbuddy', 'reports')
LEDGER = os.path.join(DATA, 'gsc-ledger.json')
HEALTH_LEDGER = os.path.join(DATA, 'seo-health-ledger.json')
HUB_LEDGER = os.path.join(DATA, 'oe-hub-build.json')

# ── 决策框架（用户 2026-09-29 设定）──
STAGING_WINDOW_WEEKS = 8          # 观察窗口
FASTLANE_INDEX_RATE = 0.50        # 收录率 >50% 且有展现 → 可讨论加注
HOLD_INDEX_RATE = 0.20            # 收录率 <20% 且无展现 → 暂缓
RELEASE_PER_BATCH = 400           # 每批发布量（沙盒约束）
RELEASE_DAYS = 2                  # 发布间隔（天）

# 快照里保留的 query 条数（历史轨迹用；顶层 queries 存全量）
QUERY_TOP_N = 300

# 需求数据的回溯窗口（天）。90 天 ≈ 一个季度，覆盖足够长的季节性，
# 又不至于把早已失效的搜索词算进需求里。
QUERY_DEMAND_DAYS = 90


def load(p, default):
    if not os.path.exists(p):
        return default
    try:
        return json.load(open(p, encoding='utf-8'))
    except Exception:
        return default


def save(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def local_facts():
    """本地权威事实：已发布 / sitemap / 队列 / 内链深度。不依赖 GSC。"""
    h = load(HEALTH_LEDGER, {'snapshots': []})
    snaps = h.get('snapshots', [])
    last = snaps[-1] if snaps else {}
    hub = load(HUB_LEDGER, {})
    return {
        'date': last.get('date'),
        'oe_pages': last.get('oe_files'),
        'detail_pages': last.get('detail_pages'),
        'listing_pages': last.get('listing_pages'),
        'sitemap_urls': last.get('sitemap_urls'),
        'sitemap_oe_urls': last.get('sitemap_oe_urls'),
        'released': last.get('released'),
        'db_total': last.get('db_total'),
        'queue': last.get('queue'),
        'crawl_depth': last.get('crawl_depth') or {},
        'dead_links': last.get('dead_links'),
        'zero_inbound': last.get('zero_inbound'),
        'series_count': hub.get('series_count'),
        'hub_built_at': hub.get('built_at'),
    }


def parse_performance_csv(path):
    """解析 GSC「效果」导出的 CSV，聚合最后 7 天。"""
    rows = []
    with open(path, encoding='utf-8-sig', newline='') as f:
        # GSC 导出前几行是说明文字，定位真正的表头
        lines = [l for l in f if l.strip()]
    start = 0
    for i, l in enumerate(lines):
        low = l.lower()
        if 'date' in low and 'clicks' in low and 'impressions' in low:
            start = i
            break
    rdr = csv.DictReader(lines[start:])
    for r in rdr:
        k = {kk.lower().strip(): vv for kk, vv in r.items() if kk}
        try:
            rows.append({
                'date': (k.get('date') or '').strip(),
                'clicks': float(re.sub(r'[^\d.]', '', k.get('clicks') or 0) or 0),
                'impressions': float(re.sub(r'[^\d.]', '', k.get('impressions') or 0) or 0),
                'ctr': float(re.sub(r'[^\d.]', '', k.get('ctr') or 0) or 0),
                'position': float(re.sub(r'[^\d.]', '', k.get('position') or 0) or 0),
            })
        except Exception:
            continue
    rows = [r for r in rows if r['date']]
    rows.sort(key=lambda r: r['date'])
    tail = rows[-7:]
    if not tail:
        return None
    return {
        'date': tail[-1]['date'],
        'clicks': round(sum(r['clicks'] for r in tail)),
        'impressions': round(sum(r['impressions'] for r in tail)),
        'ctr': round(sum(r['clicks'] for r in tail) / max(1, sum(r['impressions'] for r in tail)) * 100, 2),
        'position': round(statistics.mean([r['position'] for r in tail if r['position']]), 1) if any(
            r['position'] for r in tail) else None,
        'window': f"{tail[0]['date']}~{tail[-1]['date']}",
        'source': 'performance-csv',
    }


def add_snapshot(snap, note=None):
    led = load(LEDGER, {'snapshots': []})
    led.setdefault('snapshots', [])
    snap['recorded_at'] = datetime.now().isoformat(timespec='seconds')
    facts = local_facts()
    snap['local'] = {k: facts.get(k) for k in
                     ('oe_pages', 'detail_pages', 'sitemap_oe_urls', 'released', 'db_total', 'queue')}
    if note:
        snap['note'] = note
    led['snapshots'].append(snap)
    save(LEDGER, led)
    return snap


def write_queries(rows, window, days):
    """把 query 级需求数据写进台账顶层。

    顶层 `queries` 是选题器 24-blog-topic-planner.py 的需求信号来源
    （load_demand() 读 d['queries']，取 query + impressions）。
    同时在**最新一条快照**里存 top-N，保留「每周用户在搜什么」的演进轨迹。
    """
    led = load(LEDGER, {'snapshots': []})
    led.setdefault('snapshots', [])
    total_imp = sum(r.get('impressions', 0) for r in rows)
    total_clk = sum(r.get('clicks', 0) for r in rows)
    led['queries'] = rows
    led['queries_meta'] = {
        'window': window,
        'days': days,
        'rows': len(rows),
        'total_impressions': total_imp,
        'total_clicks': total_clk,
        'source': 'gsc-api',
        'recorded_at': datetime.now().isoformat(timespec='seconds'),
    }
    # 历史轨迹：最新快照里留 top-N，便于对比「需求在往哪个方向走」
    if led['snapshots']:
        led['snapshots'][-1]['top_queries'] = rows[:QUERY_TOP_N]
        led['snapshots'][-1]['queries_window'] = window
    save(LEDGER, led)
    return led['queries_meta']


def fetch_queries_to_ledger(days=90, note=None):
    """拉 query 维度需求数据并写进台账（选题器的 demand 加分来源）。"""
    sp_path = r'C:\Users\123\.workbuddy\binaries\python\envs\gsc-api\Lib\site-packages'
    if sp_path not in sys.path:
        sys.path.insert(0, sp_path)
    try:
        import gsc_api_client as gsc
    except ImportError as e:
        print(f'ERROR: 无法导入 gsc_api_client: {e}', file=sys.stderr)
        sys.exit(2)
    if not gsc.is_configured():
        print('GSC API 未配置，请先跑 gsc_oauth_setup.py', file=sys.stderr)
        sys.exit(2)

    site = gsc.get_site_url()
    # GSC 数据有 2~3 天延迟，end 取 3 天前，避免拉到空窗口
    end = (datetime.now() - timedelta(days=3)).strftime('%Y-%m-%d')
    start = (datetime.now() - timedelta(days=days + 3)).strftime('%Y-%m-%d')
    window = f'{start}~{end}'
    print(f'拉 query 维度 {site}  {window}', file=sys.stderr)
    try:
        rows = gsc.fetch_queries(site, start, end, row_limit=5000)
    except Exception as e:
        print(f'query 维度 API 调用失败: {e}', file=sys.stderr)
        sys.exit(3)
    if not rows:
        print('query 维度返回 0 行（窗口内无展现），保留台账原有需求数据', file=sys.stderr)
        return None
    meta = write_queries(rows, window, days)
    print(f'已写入需求数据：{meta["rows"]} 条 query / {meta["total_impressions"]} 次展现 '
          f'（窗口 {window}）')
    return meta


def pct(a, b):
    return f'{a / b * 100:.1f}%' if b else 'n/a'


def fmt(n, dash='-'):
    return f'{n:,}' if isinstance(n, (int, float)) else dash


def build_report(biweekly=False):
    led = load(LEDGER, {'snapshots': []})
    snaps = led.get('snapshots', [])
    facts = local_facts()
    today = datetime.now().strftime('%Y-%m-%d')
    kind = '双周报' if biweekly else '周报'
    span = 14 if biweekly else 7

    L = [f'# GSC 收录与流量{kind} — {today}', '']
    if not snaps:
        L += ['台账为空。先录入一次数据（见脚本头部用法），例如：', '',
              '```', 'python .workbuddy/scripts/gsc_weekly_report.py --add --indexed 12 '
              '--discovered 4424 --impressions 30 --clicks 0', '```', '',
              '## 当前本地事实（不依赖 GSC，已确认）', '',
              f"- OE 页面：{fmt(facts['oe_pages'])}（详情 {fmt(facts['detail_pages'])} + "
              f"列表 {fmt(facts['listing_pages'])}）",
              f"- sitemap URL：{fmt(facts['sitemap_urls'])}（其中 /oe/ {fmt(facts['sitemap_oe_urls'])}）",
              f"- 已发布 / 储备队列：{fmt(facts['released'])} / {fmt(facts['queue'])}",
              f"- 站内死链：{fmt(facts['dead_links'])} ｜ 无入链页：{fmt(facts['zero_inbound'])}",
              f"- 从 /oe/ hub 可达：{fmt(facts['crawl_depth'].get('1 跳'))} 1跳 / "
              f"{fmt(facts['crawl_depth'].get('2 跳'))} 2跳 / {fmt(facts['crawl_depth'].get('3 跳'))} 3跳",
              '']
        return '\n'.join(L), None

    cur = snaps[-1]
    prev = snaps[-2] if len(snaps) > 1 else None
    base = snaps[0]
    # 双周报：取 span 天前的快照作对比基准
    ref = prev
    if biweekly:
        cutoff = (datetime.now() - timedelta(days=span)).strftime('%Y-%m-%d')
        older = [s for s in snaps if (s.get('date') or '') <= cutoff]
        ref = older[-1] if older else base

    indexed = cur.get('indexed')
    discovered = cur.get('discovered')
    sitemap_oe = cur.get('local', {}).get('sitemap_oe_urls') or facts.get('sitemap_oe_urls')
    index_rate = (indexed / sitemap_oe) if (indexed and sitemap_oe) else None

    # ── 判定 ──
    weeks_elapsed = None
    try:
        d0 = datetime.strptime(base.get('date'), '%Y-%m-%d')
        d1 = datetime.strptime(cur.get('date'), '%Y-%m-%d')
        weeks_elapsed = max(0, (d1 - d0).days) / 7
    except Exception:
        pass

    impr = cur.get('impressions')
    if index_rate is None:
        verdict, reason = '待观察', '台账缺「收录数」或本地 sitemap 口径，无法计算收录率。'
    elif weeks_elapsed is not None and weeks_elapsed < STAGING_WINDOW_WEEKS:
        if index_rate >= FASTLANE_INDEX_RATE and (impr or 0) > 0:
            verdict = '早期向好 / 仍维持节奏'
            reason = (f'观察期第 {weeks_elapsed:.1f} 周（<{STAGING_WINDOW_WEEKS} 周），'
                      f'收录率已达 {index_rate*100:.1f}% 且有 {int(impr)} 次展现。'
                      f'成效确认后再讨论加注，当前不动节奏。')
        else:
            verdict = '维持节奏（观察期）'
            reason = (f'观察期第 {weeks_elapsed:.1f} 周（<{STAGING_WINDOW_WEEKS} 周），'
                      f'收录率 {index_rate*100:.1f}%，样本不足。继续每 {RELEASE_DAYS} 天 '
                      f'{RELEASE_PER_BATCH} 页。')
    elif index_rate < HOLD_INDEX_RATE and not (impr or 0):
        verdict = '暂缓加注'
        reason = (f'收录率仅 {index_rate*100:.1f}%（<{HOLD_INDEX_RATE*100:.0f}%）且无展现。'
                  f'先把技术面（内链深度 / sitemap 新鲜度）和内容质量做透，不放量。')
    elif index_rate >= FASTLANE_INDEX_RATE and (impr or 0) > 0:
        verdict = '可讨论加注'
        reason = (f'收录率 {index_rate*100:.1f}%（≥{FASTLANE_INDEX_RATE*100:.0f}%）且有 '
                  f'{int(impr)} 次展现，说明 Google 已接受该目录。可在下一次复核时'
                  f'把每批从 {RELEASE_PER_BATCH} 提升（仍建议阶梯式，不要一次性放储备）。')
    else:
        verdict = '维持节奏'
        reason = (f'收录率 {index_rate*100:.1f}%，处于 {HOLD_INDEX_RATE*100:.0f}%~'
                  f'{FASTLANE_INDEX_RATE*100:.0f}% 之间，维持每 {RELEASE_DAYS} 天 '
                  f'{RELEASE_PER_BATCH} 页，2 周后复看。')

    L += [f'**结论：{verdict}** — {reason}', '',
          f"**观察窗口：** 距首次记录 {weeks_elapsed:.1f} 周" if weeks_elapsed is not None else '', '']

    # ── GSC 数字 ──
    L += ['## 1. GSC 数据', '', '| 指标 | 本次 | 上次 | 首次 | 变化 |', '|---|---:|---:|---:|---:|']
    def row(label, key, suffix=''):
        c = cur.get(key)
        p = ref.get(key) if ref else None
        b = base.get(key)
        delta = ''
        if isinstance(c, (int, float)) and isinstance(p, (int, float)):
            delta = f'{c - p:+,}{suffix}'
        L.append(f'| {label} | {fmt(c)}{suffix} | {fmt(p)}{suffix} | {fmt(b)}{suffix} | {delta} |')
    row('Google 收录页数', 'indexed')
    row('sitemap 已发现页数', 'discovered')
    row('展现次数（周/双周）', 'impressions')
    row('点击次数', 'clicks')
    L += ['', f"- 平均排名：{cur.get('position') or '—'}"
          f"（上次 {ref.get('position') if ref else '—'}）",
          f"- CTR：{str(cur.get('ctr')) + '%' if cur.get('ctr') is not None else '—'}",
          f"- **收录率 = 收录 / sitemap 中的 OE URL = "
          f"{fmt(indexed)} / {fmt(sitemap_oe)} = {pct(indexed, sitemap_oe) if index_rate is None and indexed else (f'{index_rate*100:.1f}%' if index_rate is not None else 'n/a')}**",
          '']

    # ── 提交 vs 收录漏斗 ──
    L += ['## 2. 提交 → 收录漏斗', '',
          '| 环节 | 数量 | 说明 |', '|---|---:|---|',
          f"| 库内 OE 总量 | {fmt(facts['db_total'])} | 含未发布储备 |",
          f"| 已发布（线上页） | {fmt(facts['detail_pages'])} | sitemap 中已登记 |",
          f"| sitemap URL 总数 | {fmt(facts['sitemap_urls'])} | 其中 /oe/ {fmt(facts['sitemap_oe_urls'])} |",
          f"| GSC 已发现 | {fmt(discovered)} | GSC sitemap 报告值 |",
          f"| GSC 已收录 | {fmt(indexed)} | GSC 覆盖报告值 |",
          f"| 未收录（已发现 − 已收录） | "
          f"{fmt((discovered - indexed)) if (discovered and indexed) else '-'} | 滞后量，观察是否收敛 |",
          f"| 储备队列 | {fmt(facts['queue'])} | 未发布，未抓取 |", '']

    # 发现率：GSC 是否读全了 sitemap（4,424 vs 10,292 这种量级差要立刻复核）
    if discovered and facts.get('sitemap_urls'):
        dr = discovered / facts['sitemap_urls']
        if dr < 0.9:
            L += [f'> ⚠️ **GSC 发现率仅 {dr*100:.1f}%**（已发现 {fmt(discovered)} / '
                  f'sitemap {fmt(facts["sitemap_urls"])}）。说明 Google 尚未读全 sitemap，'
                  f'通常是抓取排队或 sitemap 抓取到的是旧版本。'
                  f'`--fetch-from-api` 拉数时已自动重提 `/sitemap.xml`（完整 webmasters scope），'
                  f'下次周报核对「已发现」是否增长即可。', '']
        else:
            L += [f'> ✅ GSC 发现率 {dr*100:.1f}%（已发现 {fmt(discovered)} / '
                  f'sitemap {fmt(facts["sitemap_urls"])}），sitemap 已基本读全。', '']

    # ── 技术面 ──
    L += ['## 3. 技术面（本地已测得，非估算）', '',
          '| 项 | 值 | 判定 |', '|---|---:|---|',
          f"| 站内死链 | {fmt(facts['dead_links'])} | "
          f"{'✅' if facts['dead_links'] == 0 else '❌'} |",
          f"| 无入链页 | {fmt(facts['zero_inbound'])} | "
          f"{'✅' if facts['zero_inbound'] == 0 else '⚠️'} |",
          f"| 3 跳内可达页 | {fmt(facts['crawl_depth'].get('2 跳', 0) + facts['crawl_depth'].get('3 跳', 0) + facts['crawl_depth'].get('1 跳', 0))} | ✅ |",
          f"| OE 前缀族（互链簇） | {fmt(facts['series_count'])} | — |",
          f"| sitemap 新鲜度 | 最后构建 {facts['hub_built_at'] or '—'} | — |", '']

    # ── 决策框架 ──
    L += ['## 4. 下一周期动作', '',
          f'1. **发布节奏：不动。** 每 {RELEASE_DAYS} 天 {RELEASE_PER_BATCH} 页，'
          f'储备队列 {fmt(facts["queue"])} 条不得一次性放出（Scaled Content Abuse 红线）。',
          '2. **GSC：** 每周核对 sitemap 报告的「已发现」是否持续增长、覆盖报告是否出现新的排除原因。',
          f'3. **复核节点：** 进入观察期第 {STAGING_WINDOW_WEEKS} 周（'
          f'{(datetime.strptime(base.get("date"), "%Y-%m-%d") + timedelta(weeks=STAGING_WINDOW_WEEKS)).strftime("%Y-%m-%d") if base.get("date") else "n/a"}）'
          f'用收录率 + 展现两个指标判定是否加注。',
          f'4. **触发加注的条件：** 收录率 ≥ {FASTLANE_INDEX_RATE*100:.0f}% 且展现 > 0；'
          f'**触发暂缓的条件：** 收录率 < {HOLD_INDEX_RATE*100:.0f}% 且零展现。', '']

    if prev:
        L += ['## 5. 台账明细', '', '| 日期 | 收录 | 已发现 | 展现 | 点击 | 排名 | 备注 |',
              '|---|---:|---:|---:|---:|---:|---|']
        for s in snaps[-6:]:
            L.append(f"| {s.get('date')} | {fmt(s.get('indexed'))} | {fmt(s.get('discovered'))} | "
                     f"{fmt(s.get('impressions'))} | {fmt(s.get('clicks'))} | "
                     f"{s.get('position') or '-'} | {s.get('note') or ''} |")
        L.append('')

    L += ['---', '', f'台账文件：`.workbuddy/data/gsc-ledger.json`（{len(snaps)} 条快照）', '']
    name = f'gsc-biweekly-{today}.md' if biweekly else f'gsc-weekly-{today}.md'
    return '\n'.join(x for x in L if x is not None), name


def fetch_from_api(days=7, note=None):
    """从 GSC API 拉取数据，构造成 snapshot 写进台账。

    依赖 gsc_api_client.py；后者用 OAuth 凭据（gsc-token.json）。
    若未配置会给出明确指引并退出非零。
    """
    # 走专用 site-packages（与 cron 环境一致）
    sp_path = r'C:\Users\123\.workbuddy\binaries\python\envs\gsc-api\Lib\site-packages'
    if sp_path not in sys.path:
        sys.path.insert(0, sp_path)
    try:
        import gsc_api_client as gsc
    except ImportError as e:
        print(f'ERROR: 无法导入 gsc_api_client: {e}', file=sys.stderr)
        sys.exit(2)
    if not gsc.is_configured():
        print('GSC API 未配置。请按以下顺序操作：', file=sys.stderr)
        print(f'  1. 准备 OAuth credentials: {gsc.CREDENTIALS}', file=sys.stderr)
        print(f'  2. python .workbuddy/scripts/gsc_oauth_setup.py', file=sys.stderr)
        sys.exit(2)

    site = gsc.get_site_url()
    end = datetime.now().strftime('%Y-%m-%d')
    start = (datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d')
    print(f'拉取 {site}  从 {start} 到 {end}', file=sys.stderr)

    try:
        sa = gsc.fetch_search_analytics(site, start, end)
        sm = gsc.fetch_sitemaps(site)
    except Exception as e:
        print(f'API 调用失败: {e}', file=sys.stderr)
        sys.exit(3)

    # sitemap 取 /sitemap.xml 那条。
    # 字段语义（GSC Sitemaps API 实测 2026-09-29）：
    #   submitted = Google 上次实际读到的 sitemap URL 数（对应 GSC UI 的 "已发现的网页数"）
    #   indexed   = 该字段已弃用/不可靠（domain 属性常返回字符串 "0" 或 null）→ 不采信
    #   lastDownloaded = null 说明 Google 还没读最新版 → 正是发现率告警的根因
    main_sm = next((s for s in sm if s['path'].endswith('sitemap.xml') and '/sitemap' in s['path']),
                   sm[0] if sm else None)
    submitted = main_sm.get('submitted') if main_sm else None
    discovered = int(submitted) if (submitted and str(submitted).isdigit()) else None
    indexed = None  # 真实收录数不来自 sitemap API；URL Inspection 抽样另行核验

    snap = {
        'date': datetime.now().strftime('%Y-%m-%d'),
        'indexed': indexed,
        'discovered': discovered,
        'impressions': sa['impressions'],
        'clicks': sa['clicks'],
        'ctr': sa['ctr'],
        'position': sa['position'],
        'distinct_pages': sa['distinct_pages'],
        'window': sa['window'],
        'source': 'gsc-api',
    }
    snap = {k: v for k, v in snap.items() if v is not None}
    snap = add_snapshot(snap, note or f'API 拉取（{days}d）')
    print('已记录:', json.dumps(snap, ensure_ascii=False))

    # ── 自动修：GSC 发现率 < 90% 时重提 sitemap ──
    # Google 没读全 sitemap 是收录的最前置瓶颈；完整 webmasters scope 换来这个能力。
    # readonly token 会 403 —— 此时降级为提示，不中断周报。
    if discovered:
        try:
            facts = local_facts()
            local_urls = facts.get('sitemap_urls')
            if local_urls:
                dr = discovered / local_urls
                if dr < 0.90:
                    sm_url = f'{site.rstrip("/")}/sitemap.xml'
                    print(f'发现率 {dr*100:.1f}% < 90% → 自动重提 {sm_url}', file=sys.stderr)
                    try:
                        gsc.submit_sitemap(site, sm_url)
                        print(f'✅ 已重提 sitemap：{sm_url}', file=sys.stderr)
                    except Exception as se:
                        msg = str(se)
                        if '403' in msg or 'insufficient' in msg.lower():
                            print('⚠️  重提失败(403)：当前 token 只有 readonly 权限。'
                                  '改用完整 webmasters scope 后即可自动重提。', file=sys.stderr)
                        else:
                            print(f'⚠️  重提失败：{msg}', file=sys.stderr)
                else:
                    print(f'发现率 {dr*100:.1f}% ≥ 90%，sitemap 无需重提。', file=sys.stderr)
        except Exception as e:
            print(f'（跳过 sitemap 重提检查：{e}）', file=sys.stderr)

    # ── 顺带刷新 query 维度需求数据（选题器打分靠它）──
    # 失败不影响周报快照本身：需求数据缺失只是打分退化为纯供给量，不会让周报挂掉。
    try:
        fetch_queries_to_ledger(days=QUERY_DEMAND_DAYS)
    except SystemExit as e:
        print(f'（跳过 query 维度刷新：需求数据拉取失败 exit={e.code}）', file=sys.stderr)
    except Exception as e:
        print(f'（跳过 query 维度刷新：{e}）', file=sys.stderr)
    return snap


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--add', action='store_true')
    ap.add_argument('--date', default=None)
    ap.add_argument('--indexed', type=int)
    ap.add_argument('--discovered', type=int)
    ap.add_argument('--impressions', type=int)
    ap.add_argument('--clicks', type=int)
    ap.add_argument('--ctr', type=float)
    ap.add_argument('--position', type=float)
    ap.add_argument('--note', default=None)
    ap.add_argument('--from-performance-csv', default=None)
    ap.add_argument('--fetch-from-api', action='store_true',
                    help='从 GSC API 拉取并写一条快照（需先跑 gsc_oauth_setup.py）')
    ap.add_argument('--days', type=int, default=7,
                    help='--fetch-from-api 的回溯天数（双周报传 14）')
    ap.add_argument('--report', action='store_true')
    ap.add_argument('--biweekly', action='store_true')
    ap.add_argument('--fetch-queries', action='store_true',
                    help='只拉 query 维度需求数据写进台账顶层（选题器 demand 来源）')
    ap.add_argument('--query-days', type=int, default=QUERY_DEMAND_DAYS,
                    help='--fetch-queries 的回溯天数（默认 90）')
    args = ap.parse_args()

    if args.from_performance_csv:
        snap = parse_performance_csv(args.from_performance_csv)
        if not snap:
            print('CSV 解析失败：未找到有效数据行')
            return 1
        # CSV 只带流量四件套；收录/已发现需人工补
        if args.indexed is not None:
            snap['indexed'] = args.indexed
        if args.discovered is not None:
            snap['discovered'] = args.discovered
        if args.date:
            snap['date'] = args.date
        add_snapshot(snap, args.note or f"imported from {os.path.basename(args.from_performance_csv)}")
        print('已导入：', json.dumps(snap, ensure_ascii=False))

    if args.add:
        snap = {
            'date': args.date or datetime.now().strftime('%Y-%m-%d'),
            'indexed': args.indexed,
            'discovered': args.discovered,
            'impressions': args.impressions,
            'clicks': args.clicks,
            'ctr': args.ctr,
            'position': args.position,
            'source': 'manual',
        }
        snap = {k: v for k, v in snap.items() if v is not None}
        add_snapshot(snap, args.note)
        print('已记录：', json.dumps(snap, ensure_ascii=False))

    if args.fetch_from_api:
        fetch_from_api(days=args.days, note=args.note)

    if args.fetch_queries:
        fetch_queries_to_ledger(days=args.query_days, note=args.note)

    if args.report or (not args.add and not args.from_performance_csv
                       and not args.fetch_from_api and not args.fetch_queries):
        md, name = build_report(biweekly=args.biweekly)
        os.makedirs(REPORTS, exist_ok=True)
        if name:
            p = os.path.join(REPORTS, name)
            open(p, 'w', encoding='utf-8').write(md)
            print('报告 →', p)
        else:
            print(md)
    return 0


if __name__ == '__main__':
    sys.exit(main())
