# -*- coding: utf-8 -*-
"""
GSC API 客户端：OAuth 授权 + Search Console API 拉取
=====================================================

工作目录约定:
- 凭据存: .workbuddy/secrets/gsc-credentials.json   (你从 GCP 下载)
- Token 存: .workbuddy/secrets/gsc-token.json       (脚本自动生成)
- 站点 URL: .workbuddy/secrets/gsc-site.json         (一次配置)

OAuth 流程:
  1. 用户在 GCP 创 OAuth Client ID (Desktop) → 下载 credentials.json
  2. python gsc_oauth_setup.py  → 打开浏览器 → 用户点"允许" → token.json 落盘
  3. python gsc_weekly_report.py --fetch-from-api  → 自动拉数据

权限范围:
  https://www.googleapis.com/auth/webmasters      （读 + 写：可重提 sitemap）

  为什么不用 .readonly：Search Console 的这两个 scope **都是 non-sensitive**，
  Google Auth Platform → Data Access 会把它们列在 "Your non-sensitive scopes" 下，
  sensitive / restricted 两个分区都是空的 → 发布到 production 免审核、无 100 用户上限。
  既然发布成本为零，就用完整版顺带拿到 sitemap 重提能力（周报发现率 <90% 时自动修）。
  若坚持最小权限，把 SCOPES 换成 .readonly 即可，但 GCP 里声明的 scope 必须同步改。
"""
import json
import os
import sys
from datetime import datetime, timedelta

# GSC API 所需的全部依赖走 PYTHONPATH=/c/Users/123/.workbuddy/binaries/python/envs/gsc-api/Lib/site-packages
try:
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
except ImportError:
    print('ERROR: 缺少 google-api-python-client / google-auth-oauthlib。\n'
          '请先执行: '
          'PYTHONPATH=/c/Users/123/.workbuddy/binaries/python/envs/gsc-api/Lib/site-packages '
          '"C:/Users/123/.workbuddy/binaries/python/versions/3.13.12/python.exe" -m pip install --upgrade '
          'google-api-python-client google-auth-httplib2 google-auth-oauthlib\n'
          '或直接跑 gsc_oauth_setup.py 它会自检', file=sys.stderr)
    raise

# ── 路径 ──
BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SECRETS = os.path.join(BASE, '.workbuddy', 'secrets')
CREDENTIALS = os.path.join(SECRETS, 'gsc-credentials.json')
TOKEN = os.path.join(SECRETS, 'gsc-token.json')
SITE_FILE = os.path.join(SECRETS, 'gsc-site.json')

# 完整 webmasters（读+写）+ Indexing API。GCP Data Access 里声明的 scope 必须覆盖这里请求的 scope，否则授权端点报 invalid_scope。
SCOPES = [
    'https://www.googleapis.com/auth/webmasters',
    'https://www.googleapis.com/auth/indexing',
]

# 换用最小权限时改成下面这行（并同步改 GCP Data Access 里声明的 scope）：
# SCOPES = ['https://www.googleapis.com/auth/webmasters.readonly', 'https://www.googleapis.com/auth/indexing']

# OAuth 桌面流程用 localhost callback；端口默认 8088，可用环境变量 GSC_REDIRECT_PORT 覆盖（Desktop 客户端对回环端口无白名单限制）
import os as _os
REDIRECT_PORT = int(_os.environ.get('GSC_REDIRECT_PORT', '8088'))
REDIRECT_URI = f'http://localhost:{REDIRECT_PORT}/'


def _ensure_secrets():
    os.makedirs(SECRETS, exist_ok=True)


def is_configured():
    """三件套是否齐全。"""
    return os.path.exists(CREDENTIALS) and os.path.exists(TOKEN) and os.path.exists(SITE_FILE)


def get_site_url():
    if not os.path.exists(SITE_FILE):
        raise FileNotFoundError(
            f'未配置 GSC 站点。先跑 gsc_oauth_setup.py，'
            f'或创建 {SITE_FILE} 写入 {{"siteUrl": "https://www.global-ucars.com/"}}')
    return json.load(open(SITE_FILE, encoding='utf-8'))['siteUrl']


_TOKEN_HINT = (
    'Token 失效且无法 refresh。\n'
    '最常见原因：OAuth 应用仍处于 **Testing** 发布状态 ——\n'
    'Google 对 Testing 状态签发的 refresh token 强制 7 天后失效（无论是否使用过）。\n'
    '修复（一次性，2 分钟）：\n'
    '  GCP → Google Auth Platform → Audience → Publishing status → Publish app\n'
    '  （Search Console 的 webmasters / webmasters.readonly 都是 non-sensitive scope，\n'
    '   会列在 Data Access 的 "Your non-sensitive scopes" 下，发布无需 Google 验证）\n'
    '  然后重跑 gsc_oauth_setup.py 重新授权。\n'
    '其他可能：账号被撤销授权 / 6 个月未使用 / client secret 被重置。'
)


def load_credentials():
    """读取已存的 token；过期则自动用 refresh_token 续期（大陆网络走本地代理）。"""
    if not os.path.exists(TOKEN):
        raise FileNotFoundError(f'未找到 token: {TOKEN}\n请先跑 gsc_oauth_setup.py 完成首次授权。')
    creds = Credentials.from_authorized_user_file(TOKEN, SCOPES)
    if creds and creds.expired and creds.refresh_token:
        proxy_url = os.environ.get('GSC_PROXY', 'http://127.0.0.1:10809')
        try:
            if proxy_url:
                import requests as _rq
                s = _rq.Session()
                s.proxies = {'http': proxy_url, 'https': proxy_url}
                creds.refresh(Request(session=s))
            else:
                creds.refresh(Request())
        except Exception as e:
            raise RuntimeError(f'refresh 失败：{e}\n\n{_TOKEN_HINT}') from e
        save_token(creds)
    if not creds or not creds.valid:
        raise RuntimeError(_TOKEN_HINT)
    return creds


def save_token(creds):
    _ensure_secrets()
    json.dump({
        'token': creds.token,
        'refresh_token': creds.refresh_token,
        'token_uri': creds.token_uri,
        'client_id': creds.client_id,
        'client_secret': creds.client_secret,
        'scopes': creds.scopes,
    }, open(TOKEN, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)


def build_service(creds):
    """构造 webmasters API service（大陆网络自动走本地代理）。"""
    import httplib2
    from google_auth_httplib2 import AuthorizedHttp

    proxy_url = os.environ.get('GSC_PROXY', 'http://127.0.0.1:10809')
    if proxy_url:
        # 解析 http://127.0.0.1:10809 或 socks5://127.0.0.1:10808
        pi = proxy_url.split('://', 1)
        scheme, hostport = (pi[0], pi[1]) if len(pi) == 2 else ('http', pi[0])
        proxy_type = httplib2.socks.PROXY_TYPE_HTTP
        if scheme.startswith('socks5'):
            proxy_type = httplib2.socks.PROXY_TYPE_SOCKS5
        host, port = hostport.rsplit(':', 1)
        http = httplib2.Http(
            proxy_info=httplib2.ProxyInfo(proxy_type, host, int(port)),
            timeout=30,
        )
        authorized_http = AuthorizedHttp(creds, http=http)
        return build('searchconsole', 'v1', http=authorized_http,
                     cache_discovery=False)
    return build('searchconsole', 'v1', credentials=creds, cache_discovery=False)


# ════════════════════════════════════════════════════════════════════
#  数据拉取
# ════════════════════════════════════════════════════════════════════


def fetch_search_analytics(site_url, start_date, end_date, row_limit=5000):
    """
    拉 Search Analytics 汇总（聚合到日期维度）。
    返回: {clicks, impressions, ctr, position, dates:[{date, clicks, impressions, ctr, position}], distinct_pages}
    """
    service = build_service(load_credentials())
    body = {
        'startDate': start_date,
        'endDate': end_date,
        'type': 'web',           # 排除图片/视频
        'aggregationType': 'byProperty',   # 合法枚举: auto/byProperty/byPage/byNewsShowcasePanel
        'rowLimit': row_limit,
        'dimensions': ['date'],
    }
    rows = []
    start_row = 0
    while True:
        body['startRow'] = start_row
        try:
            resp = service.searchanalytics().query(siteUrl=site_url, body=body).execute()
        except HttpError as e:
            if e.resp.status == 429:
                import time
                time.sleep(2)
                continue
            raise
        batch = resp.get('rows', [])
        rows.extend(batch)
        if len(batch) < row_limit:
            break
        start_row += row_limit

    if not rows:
        return {
            'clicks': 0, 'impressions': 0, 'ctr': 0.0, 'position': None,
            'dates': [], 'distinct_pages': 0,
            'window': f'{start_date}~{end_date}', 'source': 'gsc-api',
        }

    total_clicks = sum(r['clicks'] for r in rows)
    total_impr = sum(r['impressions'] for r in rows)
    avg_position = sum(r['position'] * r['impressions'] for r in rows) / max(1, total_impr)
    ctr = (total_clicks / total_impr * 100) if total_impr else 0.0

    # 用 page 维度拿 distinct_pages（独立页数 = 收到过展现的 URL 数）
    body_page = {**body, 'dimensions': ['page'], 'aggregationType': 'byPage', 'startRow': 0}
    pages = set()
    while True:
        try:
            resp = service.searchanalytics().query(siteUrl=site_url, body=body_page).execute()
        except HttpError:
            break
        batch = resp.get('rows', [])
        for r in batch:
            if r.get('impressions', 0) > 0:
                pages.add(r['keys'][0])
        if len(batch) < row_limit:
            break
        body_page['startRow'] += row_limit

    return {
        'clicks': total_clicks,
        'impressions': total_impr,
        'ctr': round(ctr, 2),
        'position': round(avg_position, 1),
        'dates': [{'date': r['keys'][0], 'clicks': r['clicks'],
                  'impressions': r['impressions'],
                  'position': round(r['position'], 1)} for r in rows],
        'distinct_pages': len(pages),
        'window': f'{start_date}~{end_date}',
        'source': 'gsc-api',
    }


def fetch_queries(site_url, start_date, end_date, row_limit=5000, service=None):
    """
    拉 Search Analytics 的 **query 维度**（选题器 demand 信号的来源）。

    与 fetch_search_analytics 的区别：后者聚合到 date 维度，只回答「整体涨没涨」；
    本函数回答「用户在搜什么」——没有它，选题器只能用供给量打分，于是油冷器
    这种库存最多的品类天然霸榜（实测 top30 里 20 个是 cooling）。

    返回: [{query, clicks, impressions, ctr, position}]，按 impressions 降序。
    """
    service = service or build_service(load_credentials())
    body = {
        'startDate': start_date,
        'endDate': end_date,
        'type': 'web',           # 排除图片/视频
        'dimensions': ['query'],
        'rowLimit': row_limit,
    }
    rows = []
    start_row = 0
    while True:
        body['startRow'] = start_row
        try:
            resp = service.searchanalytics().query(siteUrl=site_url, body=body).execute()
        except HttpError as e:
            if e.resp.status == 429:
                import time
                time.sleep(2)
                continue
            raise
        batch = resp.get('rows', [])
        rows.extend(batch)
        if len(batch) < row_limit:
            break
        start_row += row_limit

    out = []
    for r in rows:
        keys = r.get('keys') or []
        if not keys:
            continue
        imp = r.get('impressions', 0) or 0
        if imp <= 0:
            continue
        out.append({
            'query': keys[0],
            'clicks': r.get('clicks', 0) or 0,
            'impressions': imp,
            'ctr': round((r.get('ctr', 0) or 0) * 100, 2),
            'position': round(r.get('position', 0) or 1, 1),
        })
    out.sort(key=lambda x: (-x['impressions'], -x['clicks']))
    return out


def fetch_sitemaps(site_url):
    """
    拉 sitemap 列表（含 submitted / discovered / indexed / errors / warnings）。
    返回: [{path, lastSubmitted, isPending, lastDownloaded, discovered, indexed}]
    """
    service = build_service(load_credentials())
    try:
        resp = service.sitemaps().list(siteUrl=site_url).execute()
    except HttpError as e:
        if e.resp.status == 404:
            return []
        raise
    out = []
    for s in resp.get('sitemap', []):
        content = s.get('contents', [{}])[0] if s.get('contents') else {}
        out.append({
            'path': s['path'],
            'lastSubmitted': s.get('lastSubmitted'),
            'isPending': s.get('isPending', False),
            'lastDownloaded': content.get('lastDownloaded'),
            'submitted': content.get('submitted'),
            'discovered': content.get('discovered'),
            'indexed': content.get('indexed'),  # ← 这就是 GSC 给的"已收录"数
            'errors': content.get('errors', 0),
            'warnings': content.get('warnings', 0),
        })
    return out


def submit_sitemap(site_url, sitemap_url):
    """
    重新提交 sitemap（幂等：重复提交只是让 Google 重新排一次抓取）。
    需要完整 webmasters scope；.readonly 会 403。

    用途：周报里 GSC 发现率 < 90%（Google 没读全 sitemap）时自动补救。
    返回: True / 抛 HttpError
    """
    service = build_service(load_credentials())
    service.sitemaps().submit(siteUrl=site_url, feedpath=sitemap_url).execute()
    return True


def fetch_url_inspection_batch(site_url, urls):
    """
    URL Inspection API：批量检查单个 URL 的索引状态。
    每请求 50 条以内，免费额度 2000/天。
    返回: [{url, verdict, coverageState, indexingState, lastCrawlTime}]
    """
    service = build_service(load_credentials())
    out = []
    for u in urls:
        try:
            # siteUrl 属于 request body（2026-10 discovery 文档实测），不是方法参数，
            # 否则 TypeError: Got an unexpected keyword argument siteUrl
            resp = service.urlInspection().index().inspect(
                body={'siteUrl': site_url, 'inspectionUrl': u,
                      'languageCode': 'en-US'}).execute()
            ins = resp.get('inspectionResult', {})
            idx = ins.get('indexStatusResult', {})  # 2026-10 实测字段名是 indexStatusResult（不是 indexingStatus）
            out.append({
                'url': u,
                'verdict': idx.get('verdict'),  # PASS/NEUTRAL/FAIL，位于 indexStatusResult 内
                'coverage': idx.get('coverageState'),
                'indexingState': idx.get('indexingState'),
                'lastCrawl': idx.get('lastCrawlTime'),
                'robots': idx.get('robotsTxtState'),
            })
        except HttpError as e:
            out.append({'url': u, 'error': str(e)})
    return out


# ════════════════════════════════════════════════════════════════════
#  CLI（独立调试用）
# ════════════════════════════════════════════════════════════════════


def _cli():
    import argparse
    ap = argparse.ArgumentParser(description='GSC API 数据拉取调试')
    sub = ap.add_subparsers(dest='cmd')

    p1 = sub.add_parser('analytics', help='拉 Search Analytics')
    p1.add_argument('--days', type=int, default=7)

    p2 = sub.add_parser('sitemaps', help='拉 sitemap 列表')

    p2b = sub.add_parser('submit-sitemap', help='重新提交 sitemap（需完整 webmasters scope）')
    p2b.add_argument('--url', default=None,
                     help='sitemap 完整 URL，默认 <site>/sitemap.xml')

    p3 = sub.add_parser('inspection', help='URL Inspection 抽样')
    p3.add_argument('--urls', nargs='+', required=True)

    args = ap.parse_args()
    site = get_site_url()
    print(f'# Site = {site}', file=sys.stderr)

    if args.cmd == 'analytics':
        end = datetime.now().strftime('%Y-%m-%d')
        start = (datetime.now() - timedelta(days=args.days)).strftime('%Y-%m-%d')
        data = fetch_search_analytics(site, start, end)
        print(json.dumps(data, ensure_ascii=False, indent=2))
    elif args.cmd == 'sitemaps':
        data = fetch_sitemaps(site)
        print(json.dumps(data, ensure_ascii=False, indent=2))
    elif args.cmd == 'submit-sitemap':
        sm = args.url or (site.rstrip('/') + '/sitemap.xml')
        try:
            submit_sitemap(site, sm)
            print(f'已重新提交: {sm}')
        except HttpError as e:
            if e.resp.status == 403:
                print('403 —— 当前 token 只有 .readonly 权限，无法提交 sitemap。\n'
                      '解决：GCP → Data Access 改为完整 webmasters scope，'
                      '把 SCOPES 同步改后重跑 gsc_oauth_setup.py。', file=sys.stderr)
            raise
    elif args.cmd == 'inspection':
        data = fetch_url_inspection_batch(site, args.urls)
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        ap.print_help()


if __name__ == '__main__':
    _cli()