#!/usr/bin/env python3
"""Scrape Saving Country Music album reviews (2021-01-01 -> today) to a CSV.

Primary source: WordPress REST API. Fallback: paginated HTML archive.
Usage: python3 scrape_scm_reviews.py [--html] [--out FILE] [--top N]
"""
import argparse
import csv
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime

BASE = "https://www.savingcountrymusic.com"
API = BASE + "/wp-json/wp/v2"
AFTER = "2021-01-01T00:00:00"
START = date(2021, 1, 1)
DELAY = 0.5
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


def fetch(url, retries=4):
    """GET a URL, returning (body_text, headers). Retries with backoff."""
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8", "replace"), r.headers
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403, 404):
                raise
            err = e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            err = e
        time.sleep(2 ** attempt)
    raise err


# ---------------------------------------------------------------- text helpers
def strip_tags(s):
    return html.unescape(re.sub(r"<[^>]+>", " ", s))


def paragraphs(content_html):
    """Split post HTML into plain-text blocks (paragraph-ish units)."""
    s = re.sub(r"(?is)<(script|style|iframe|figure)[^>]*>.*?</\1>", " ", content_html)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|h[1-6]|li|blockquote|tr)>", "\n", s)
    out = []
    for block in strip_tags(s).split("\n"):
        block = re.sub(r"\s+", " ", block).strip()
        if block:
            out.append(block)
    return out


# ------------------------------------------------------------ score extraction
# "8.1/10", "8/10", "7 / 10", "(9.5/10)", "7.6 of 10", "4.875 out of 10".
# Lookarounds keep us from matching inside dates (10/10/2021), bigger numbers
# (18/100) or longer fractions.
SCORE_RE = re.compile(
    r"(?i)(?<![\d./])(10|\d(?:\.\d{1,3})?)\s*(?:/|out\s+of|of)\s*10(?![\d/]|\.\d)")
# Older posts: "1 3/4 Guns Up", "Two Guns Up", "1 1/2 Guns Down".
GUNS_RE = re.compile(r"(?i)\b(two|2|1\s*3/4|1\s*1/2|1\s*1/4)\s+guns?\s+up\b")
# Guns-only verdicts have no number. These are the median X/10 scores Trigger
# gave alongside each guns rating in the 2021+ posts that carry both.
GUNS_UP = {"two": 9.0, "2": 9.0, "1 3/4": 8.0, "1 1/2": 7.5, "1 1/4": 6.5}
TRACK_LINE_RE = re.compile(r"^\d{1,2}\s*[.)](?!\d)")       # "7. Two Hearts - 9/10"
CUE_RE = re.compile(r"(?i)\b(overall|score|rating|grade)\b")
SHORT = 80


def extract_score(content_html):
    """Return (score, how, n_distinct_verdicts).

    1. Verdict line: a short standalone line holding X/10 that is not a
       numbered track line. An "overall" line wins, otherwise the last one.
    2. In-prose verdict: X/10 inside a paragraph, only when introduced by
       "overall/score/rating/grade" (skips per-song ratings in the body).
    3. Legacy "Guns Up" verdict with no number, converted via GUNS_UP.
    """
    paras = paragraphs(content_html)
    verdicts, overall, prose = [], None, None
    for p in paras:
        for m in SCORE_RE.finditer(p):
            val = float(m.group(1))
            if len(p) <= SHORT and not TRACK_LINE_RE.match(p):
                verdicts.append(val)
                if re.search(r"(?i)\boverall\b", p):
                    overall = val
            elif len(p) > SHORT and CUE_RE.search(p[max(0, m.start() - 60):m.start()]):
                prose = val
    if verdicts:
        n = len(set(verdicts))
        return (overall if overall is not None else verdicts[-1]), "verdict-line", n
    if prose is not None:
        return prose, "in-prose", 1
    for p in reversed(paras):
        m = GUNS_RE.search(p)
        if m and len(p) <= SHORT:
            return GUNS_UP[re.sub(r"\s+", " ", m.group(1).lower())], "guns-converted", 1
    return None, "missing", 0


# --------------------------------------------------------------- title parsing
DASH = r"[–—\-:]"
PREFIX_RE = re.compile(
    r"(?i)^\s*(?:(?:vinyl|classic|vintage|live)\s+)?album\s+review\s*" + DASH + r"*\s*")
QUOTED_RE = re.compile(r"[“\"](.+)[”\"]")
IS_ALBUM_RE = re.compile(r"(?i)\balbum\s+review\b")


def parse_title(raw):
    """'Album Review – Artist’s “Album”' -> (Artist, Album)."""
    t = PREFIX_RE.sub("", raw).strip()
    st = re.match(r"(?i)(.+?)\s*[(\[]?self[- ]titled[)\]]?\s*$", t)
    if st:  # 'Artist (Self-Titled)'
        return st.group(1).strip(), "Self-Titled"
    t = re.sub(r"(?i)\s*" + DASH + r"?\s*\(?(album\s+)?review\)?\s*$", "", t).strip()
    m = QUOTED_RE.search(t)
    if m:
        album = m.group(1).strip()
        artist = t[:m.start()].strip()
        tail = t[m.end():].strip()
        if not artist and tail:  # “Album” by Artist
            artist = re.sub(r"(?i)^(by|from)\s+", "", tail)
        pm = re.match(r"(?i)(.+?)\s+presents:\s+(.+)$", album)
        if not artist and pm:  # “Ashley McBryde Presents: Lindeville”
            artist, album = pm.group(1), pm.group(2)
    else:
        parts = re.split(r"\s+" + DASH + r"\s+", t, maxsplit=1)
        if len(parts) == 2:
            artist, album = parts
        else:
            pm = re.match(r"(.+?)[’']s?\s+(.+)$", t)
            artist, album = (pm.group(1), pm.group(2)) if pm else (t, "")
    artist = re.sub(r"\s*" + DASH + r"\s*$", "", artist).strip()
    artist = re.sub(r"(?:[’']s|(?<=s)[’'])$", "", artist).strip()
    return artist, album.strip(" “”\"")


# ----------------------------------------------------------------- data source
def find_review_category():
    body, _ = fetch(API + "/categories?per_page=100")
    cats = json.loads(body)
    for want in ("album reviews", "album review", "reviews", "review"):
        for c in cats:
            if c["name"].strip().lower() == want or c["slug"] in (want.replace(" ", "-"),):
                return c["id"], c["name"]
    raise RuntimeError("No review category found")


def posts_via_api():
    cat_id, cat_name = find_review_category()
    print(f"REST API OK. Category '{cat_name}' id={cat_id}", file=sys.stderr)
    page, total_pages = 1, 1
    while page <= total_pages:
        q = urllib.parse.urlencode({
            "categories": cat_id, "after": AFTER, "per_page": 100, "page": page,
            "orderby": "date", "order": "desc",
            "_fields": "id,date,link,title,content"})
        body, hdr = fetch(f"{API}/posts?{q}")
        total_pages = int(hdr.get("X-WP-TotalPages", 1))
        batch = json.loads(body)
        print(f"  page {page}/{total_pages}: {len(batch)} posts", file=sys.stderr)
        for p in batch:
            yield {"date": p["date"][:10], "url": p["link"],
                   "title": html.unescape(strip_tags(p["title"]["rendered"])).strip(),
                   "content": p["content"]["rendered"]}
        page += 1
        time.sleep(DELAY)


def posts_via_html():
    """Fallback: walk /category/reviews/page/N/ and fetch each album review."""
    print("Using HTML archive fallback.", file=sys.stderr)
    page, seen = 1, set()
    while True:
        # HTML pages are served from the bare domain (www 301-redirects to it).
        url = "https://savingcountrymusic.com/category/reviews/" + (f"page/{page}/" if page > 1 else "")
        try:
            body, _ = fetch(url)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return
            raise
        time.sleep(DELAY)
        links = re.findall(
            r'<h[1-3][^>]*>\s*<a[^>]+href="(https?://(?:www\.)?savingcountrymusic\.com/[^"]+)"[^>]*>(.*?)</a>',
            body, flags=re.S)
        if not links:
            return
        oldest = None
        for link, title_html in links:
            title = html.unescape(strip_tags(title_html)).strip()
            if link in seen or not IS_ALBUM_RE.search(title):
                continue
            seen.add(link)
            post, _ = fetch(link)
            time.sleep(DELAY)
            dm = re.search(r'property="article:published_time" content="(\d{4}-\d\d-\d\d)', post)
            d = dm.group(1) if dm else ""
            oldest = d or oldest
            if d and d < START.isoformat():
                continue
            cm = re.search(r'(?s)<div[^>]+class="[^"]*entry-content[^"]*"[^>]*>(.*?)'
                           r'(?:<div[^>]+(?:id="comments"|class="[^"]*sharedaddy)|</article>)', post)
            yield {"date": d, "url": link, "title": title,
                   "content": cm.group(1) if cm else post}
        print(f"  archive page {page} (oldest {oldest})", file=sys.stderr)
        if oldest and oldest < START.isoformat():
            return
        page += 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--html", action="store_true", help="force HTML fallback")
    ap.add_argument("--out", default="scm_reviews_2021_2026.csv")
    ap.add_argument("--top", type=int, default=25)
    args = ap.parse_args()

    posts = None
    if not args.html:
        try:
            posts = list(posts_via_api())
        except Exception as e:  # blocked / disabled -> fall back
            print(f"REST API failed ({e}); falling back to HTML.", file=sys.stderr)
    if posts is None:
        posts = list(posts_via_html())

    today = date.today().isoformat()
    rows, skipped = [], 0
    for p in posts:
        if not IS_ALBUM_RE.search(p["title"]) or not (START.isoformat() <= p["date"] <= today):
            skipped += 1
            continue
        score, how, nver = extract_score(p["content"])
        artist, album = parse_title(p["title"])
        rows.append({"Score": score, "Date": p["date"], "Artist": artist, "Album": album,
                     "Raw_Title": p["title"], "URL": p["url"], "_how": how, "_nver": nver})

    # Highest score first; unscored last; newest first within ties.
    rows.sort(key=lambda r: r["Date"], reverse=True)
    rows.sort(key=lambda r: (r["Score"] is None, -(r["Score"] or 0)))

    cols = ["Score", "Date", "Artist", "Album", "Raw_Title", "URL"]
    with open(args.out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({**r, "Score": "" if r["Score"] is None else f"{r['Score']:g}"})

    missing = [r for r in rows if r["Score"] is None]
    how = {}
    for r in rows:
        how[r["_how"]] = how.get(r["_how"], 0) + 1
    print(f"\nPosts in review category since 2021-01-01: {len(posts)} "
          f"({skipped} non-album posts skipped)")
    print(f"Album reviews found: {len(rows)}")
    print(f"Missing/unparsed scores: {len(missing)}   extraction methods: {how}")
    for r in missing:
        print(f"   NO SCORE  {r['Date']}  {r['Raw_Title']}  {r['URL']}")
    for r in rows:
        if r["_how"] == "guns-converted":
            print(f"   GUNS->{r['Score']:g}  {r['Date']}  {r['Raw_Title']}")
    for r in rows:
        if r["_nver"] > 1:
            print(f"   MULTI-SCORE (kept {r['Score']:g})  {r['Date']}  {r['Raw_Title']}")
    print(f"Wrote {args.out}\n\nTop {args.top} highest-scored albums:")
    for i, r in enumerate(rows[:args.top], 1):
        print(f"{i:>3}. {r['Score']:>4g}  {r['Date']}  {r['Artist']} — {r['Album']}")


if __name__ == "__main__":
    main()
