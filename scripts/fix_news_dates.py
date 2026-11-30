#!/usr/bin/env python3
"""把 news_items.date 从「抓取日」纠正为「发布日」。

1) URL 自带日期（CNN /YYYY/MM/DD/、部分站点 /2026/11/29/）→ 直接采用；
2) 华为类无日期 URL → 抓页面 meta/JSON-LD 的 published_time；
3) 演讲/名人 是人工归档的历史内容，日期有语义，跳过。

默认 dry-run，加 --apply 才写库。
"""
import re, sqlite3, sys, urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / 'data' / 'cache.db'
SKIP_CATS = {'演讲', '名人'}
BROWSER_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept-Language': 'en-US,en;q=0.9',
}


def norm_date(s):
    m = re.search(r'(20\d\d)[-/. ](\d{1,2})[-/. ](\d{1,2})', s or '')
    if m:
        y, mo, d = (int(x) for x in m.groups())
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return '%04d-%02d-%02d' % (y, mo, d)
    return ''


def page_date(html):
    head = (html or '')[:400000]
    pats = (
        r'property=["\']article:published_time["\'][^>]*content=["\']([^"\']+)',
        r'content=["\']([^"\']+)["\'][^>]*property=["\']article:published_time["\']',
        r'itemprop=["\']datePublished["\'][^>]*content=["\']([^"\']+)',
        r'"datePublished"\s*:\s*"([^"]+)"',
        r'name=["\'](?:pubdate|publish-date|publish_date|DC\.date\.issued)["\'][^>]*content=["\']([^"\']+)',
        r'<time[^>]+datetime=["\']([^"\']+)',
    )
    for p in pats:
        m = re.search(p, head, re.I)
        if m:
            d = norm_date(m.group(1))
            if d:
                return d
    return ''


def fetch_html(url):
    req = urllib.request.Request(url, headers=BROWSER_HEADERS)
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode('utf-8', 'ignore')


def main():
    apply = '--apply' in sys.argv
    fetch_missing = '--fetch' in sys.argv
    conn = sqlite3.connect(DB, timeout=15)
    rows = conn.execute('SELECT id,date,category,url FROM news_items ORDER BY id DESC').fetchall()
    changed, skipped = [], 0
    for i, d, cat, u in rows:
        if cat in SKIP_CATS or not u:
            continue
        nd = norm_date(u)
        if not nd and fetch_missing and cat == '华为':
            try:
                nd = page_date(fetch_html(u))
            except Exception as e:
                print('FETCH FAIL', i, str(e)[:50])
                continue
            # 页面 meta 可能抓到无关 <time>（如页脚/历史条目），偏离原记录 30 天以上不入库
            try:
                gap = abs((datetime.strptime(nd, '%Y-%m-%d') - datetime.strptime(d, '%Y-%m-%d')).days)
            except Exception:
                gap = 999
            if nd and gap > 30:
                print('SUSPECT', i, d, '->', nd, (u or '')[:60])
                nd = ''
        if not nd or nd == d:
            skipped += 1
            continue
        changed.append((i, d, nd, cat, (u or '')[:60]))
    print('待修正 %d 条，跳过 %d 条' % (len(changed), skipped))
    for x in changed[:15]:
        print('  id=%-4s %s -> %s  [%s] %s' % x)
    if len(changed) > 15:
        print('  ... 共 %d 条' % len(changed))
    if apply and changed:
        for i, d, nd, cat, u in changed:
            conn.execute('UPDATE news_items SET date=? WHERE id=?', (nd, i))
        conn.commit()
        print('已更新 %d 条' % len(changed))
    elif changed:
        print('dry-run，未写库（加 --apply）')
    conn.close()


if __name__ == '__main__':
    main()
