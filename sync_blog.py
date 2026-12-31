#!/usr/bin/env python3
"""Sync the Naver blog archive (blog.html) and Blog grass (grass.json).

Public sources only, no login:
  * Blog home category list - categoryNo / name / count. A count change
    (new post, post moved between categories, category renamed/added/
    removed) triggers a full category crawl.
  * Category list pages (PostList.naver, 16 posts/page) - every public
    post's logNo, title, date and category. Private and neighbour-only
    posts are excluded.
  * RSS - newest posts with exact date and leaf category; also drives
    the Blog grass counts in grass.json.

State lives in blog.json. blog.html is regenerated from it in the
existing flat design (sections merged by leaf category name, largest
first). Run by .github/workflows/grass.yml; free on a public repo.
"""
import argparse
import html
import json
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import date, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

BLOG_ID = "dev_toxa"
RSS_URL = f"https://rss.blog.naver.com/{BLOG_ID}.xml"
HOME_URLS = [f"https://blog.naver.com/{BLOG_ID}",
             f"https://m.blog.naver.com/{BLOG_ID}"]
EXCLUDE_NOS = {"0", "15"}          # 전체보기, private
EXCLUDE_NAMES = {"private", "전체보기", "전체"}
KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
PAGE_SIZE = 16


def fetch(url):
    last = None
    for attempt in range(3):
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (compatible; devtoxa-blog-sync/1.0)",
            "Accept-Language": "ko-KR,ko;q=0.9",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001 - retry transient reads
            last = e
            time.sleep(1 + attempt)
    raise last


def clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def clean_title(title):
    """List cards carry title + excerpt + date + comment count in one
    anchor. Keep only the title part; a trailing ... marks truncation."""
    title = clean(title)
    title = re.sub(r"\s*20\d\d\.\s*\d{1,2}\.\s*\d{1,2}\.\s*댓글수\s*\d+\s*$",
                   "", title)
    title = re.sub(r"\s*댓글수\s*\d+\s*$", "", title)
    title = re.sub(r"\s*\d+\s*(분|시간|일)\s*전\s*$", "", title)
    m = re.search(r"(\.\.\.|…)", title)
    if m and m.end() < len(title):
        title = title[:m.end()]
    return title.strip()


# ---------------------------------------------------------------- RSS
def parse_rss(raw):
    root = ET.fromstring(raw)
    posts = []
    for item in root.findall("./channel/item"):
        link = (item.findtext("link") or "").strip()
        m = re.search(rf"{BLOG_ID}/(\d+)", link)
        if not m:
            continue
        when = None
        pub = item.findtext("pubDate")
        if pub:
            try:
                when = parsedate_to_datetime(pub).astimezone(KST).date().isoformat()
            except (TypeError, ValueError):
                pass
        posts.append({"logNo": m.group(1),
                      "title": (item.findtext("title") or "").strip(),
                      "category": (item.findtext("category") or "").strip(),
                      "date": when})
    return posts


# ------------------------------------------------------- category list
def parse_categories(raw):
    """categoryNo -> {name, count} from blog home HTML/JSON, best effort."""
    text = raw.decode("utf-8", "ignore").replace("\\u0026", "&")
    found = {}

    def add(no, name, count=None):
        name = clean(name)
        m = re.search(r"\((\d+)\)\s*$", name)
        if m:
            count = int(m.group(1))
            name = name[:m.start()].strip()
        if (no and name and len(name) <= 60 and str(no) not in EXCLUDE_NOS
                and name not in EXCLUDE_NAMES):
            cur = found.setdefault(str(no), {"name": name, "count": count})
            if count is not None:
                cur["count"] = count
            if len(name) > len(cur["name"]):
                cur["name"] = name

    # JSON-ish objects
    for m in re.finditer(
            r'"categoryNo"\s*:\s*"?(\d+)"?[^{}]{0,300}?"categoryName"\s*:\s*"([^"]+)"'
            r'(?:[^{}]{0,200}?"(?:postCnt|postCount|count)"\s*:\s*"?(\d+)"?)?', text):
        add(m.group(1), m.group(2), int(m.group(3)) if m.group(3) else None)
    for m in re.finditer(
            r'"categoryName"\s*:\s*"([^"]+)"[^{}]{0,300}?"categoryNo"\s*:\s*"?(\d+)"?',
            text):
        add(m.group(2), m.group(1))
    # Anchors: ...categoryNo=126... >AI (136)</a>  (count may be a child span)
    for m in re.finditer(
            r'href="[^"]*PostList\.naver[^"]*categoryNo=(\d+)[^"]*"[^>]*>(.*?)</a>',
            text, re.S):
        inner = m.group(2)
        if len(inner) < 200:
            add(m.group(1), inner)
    return found


# ------------------------------------------------------ category pages
def list_url(no, parent_arg, page):
    return (f"https://blog.naver.com/PostList.naver?blogId={BLOG_ID}"
            f"&from=postList&categoryNo={no}"
            f"&parentCategoryNo={parent_arg or ''}&currentPage={page}")


def parse_list_page(raw, today=None):
    """Posts on one category list page: logNo, title, date, visibility."""
    text = raw.decode("utf-8", "ignore")
    today = today or date.today()
    posts = {}
    anchors = list(re.finditer(
        r'<a[^>]+href="[^"]*logNo=(\d+)[^"]*"[^>]*>(.*?)</a>', text, re.S))
    for i, m in enumerate(anchors):
        log_no, inner = m.group(1), m.group(2)
        seg_end = anchors[i + 1].start() if i + 1 < len(anchors) else len(text)
        segment = text[m.start():min(seg_end, m.start() + 4000)]
        title = clean_title(inner)
        attr = re.search(r'title="([^"]+)"', m.group(0))
        if attr and len(clean_title(attr.group(1))) > len(title):
            title = clean_title(attr.group(1))
        when = None
        dm = re.search(r"(20\d\d)\.\s*(\d{1,2})\.\s*(\d{1,2})\.", segment)
        if dm:
            when = (f"{int(dm.group(1)):04d}-{int(dm.group(2)):02d}"
                    f"-{int(dm.group(3)):02d}")
        else:
            rm = re.search(r"(\d+)\s*(분|시간|일)\s*전", segment)
            if rm:
                days = int(rm.group(1)) if rm.group(2) == "일" else 0
                when = (today - timedelta(days=days)).isoformat()
        hidden = "이웃공개" in segment or "비공개" in segment
        cur = posts.get(log_no)
        if cur is None:
            posts[log_no] = {"logNo": log_no, "title": title,
                             "date": when, "hidden": hidden}
        else:
            if len(title) > len(cur["title"]):
                cur["title"] = title
            cur["date"] = cur["date"] or when
            cur["hidden"] = cur["hidden"] and hidden
    return [p for p in posts.values() if not p["hidden"]]


def crawl_category(cat, expected, fetch_page, parent_arg=""):
    """All public posts in one category, newest first."""
    seen, posts = set(), []
    max_pages = (expected // PAGE_SIZE + 3) if expected else 60
    for page in range(1, max_pages + 1):
        try:
            items = parse_list_page(fetch_page(cat, page, parent_arg))
        except Exception as e:  # noqa: BLE001
            print(f"  crawl failed {cat['name']} p{page}: {e}")
            break
        fresh = [p for p in items if p["logNo"] not in seen]
        for p in fresh:
            seen.add(p["logNo"])
            posts.append(p)
        if len(items) < PAGE_SIZE or not fresh:
            break
        if expected and len(posts) >= expected:
            break
        time.sleep(0.2)
    return posts


def post_title(log_no):
    """Full title from a post page (list pages truncate long titles)."""
    for url in (f"https://m.blog.naver.com/{BLOG_ID}/{log_no}",
                f"https://blog.naver.com/{BLOG_ID}/{log_no}"):
        try:
            text = fetch(url).decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            continue
        m = (re.search(r'property="og:title"\s+content="([^"]+)"', text)
             or re.search(r"<title>([^<]+)</title>", text))
        if m:
            title = clean(m.group(1))
            title = re.sub(r"\s*:\s*네이버 블로그\s*$", "", title)
            if title:
                return title
    return ""


def post_is_public(log_no):
    """True if the post page still serves a public post (used to keep
    posts moved into a category the sync does not know yet)."""
    try:
        text = fetch(f"https://m.blog.naver.com/{BLOG_ID}/{log_no}")\
            .decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        return False
    if any(k in text for k in ("이웃공개", "비공개 글", "존재하지 않는",
                               "삭제된 글", "권한이 없")):
        return False
    return 'property="og:title"' in text


# ---------------------------------------------------------------- state
def seed_state():
    page = (ROOT / "blog.html").read_text(encoding="utf-8")
    posts = []
    for m in re.finditer(r"<h2 class='blue'>(.*?) \((\d+)\)</h2><ul>(.*?)</ul>",
                         page, re.S):
        cat = html.unescape(m.group(1))
        for log_no, title in re.findall(
                rf"<li><a href='https://blog\.naver\.com/{BLOG_ID}/(\d+)'>(.*?)</a></li>",
                m.group(3), re.S):
            posts.append({"logNo": log_no, "title": html.unescape(title),
                          "category": cat, "date": None})
    return {"blogId": BLOG_ID, "categories": [], "posts": posts}


def load_state():
    p = ROOT / "blog.json"
    if p.exists():
        try:
            state = json.loads(p.read_text(encoding="utf-8"))
            if state.get("posts"):
                return state
        except json.JSONDecodeError:
            pass
    return seed_state()


def render_blog_html(state):
    page = (ROOT / "blog.html").read_text(encoding="utf-8")
    head = page[:page.index("<div class='cols'>") + len("<div class='cols'>\n")]
    by_cat = {}
    for post in state["posts"]:
        by_cat.setdefault(post["category"], []).append(post)
    out = [head]
    for name in sorted(by_cat, key=lambda n: -len(by_cat[n])):
        items = sorted(by_cat[name], key=lambda p: int(p["logNo"]), reverse=True)
        out.append(f"<h2 class='blue'>{html.escape(name)} ({len(items)})</h2><ul>\n")
        for p in items:
            out.append(f"<li><a href='https://blog.naver.com/{BLOG_ID}/{p['logNo']}'>"
                       f"{html.escape(p['title'])}</a></li>\n")
        out.append("</ul>\n")
    out.append("</div><script>/* 이름순 날짜순 카테고리 월별 페이징 */</script>"
               "</body></html>")
    return "".join(out)


def write_if_changed(path, content):
    if not path.exists() or path.read_text(encoding="utf-8") != content:
        path.write_text(content, encoding="utf-8")
        return True
    return False


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rss-file")
    ap.add_argument("--home-file")
    ap.add_argument("--no-crawl", action="store_true")
    ap.add_argument("--force-crawl", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    state = load_state()
    old_posts = {p["logNo"]: p for p in state["posts"]}
    changes = []

    # --- current category list -------------------------------------
    home = {}
    if args.home_file:
        home = parse_categories(Path(args.home_file).read_bytes())
    else:
        sources = [f"https://m.blog.naver.com/PostList.naver?blogId={BLOG_ID}",
                   list_url(0, "", 1)] + HOME_URLS
        for url in sources:
            try:
                raw = fetch(url)
                parsed = parse_categories(raw)
                print(f"category source {url[:80]}: {len(raw)} bytes, "
                      f"categoryNo x{raw.count(b'categoryNo')}, "
                      f"parsed {len(parsed)}")
                if len(parsed) > len(home):
                    home = parsed
            except Exception as e:  # noqa: BLE001
                print(f"category source failed {url[:80]}: {e}")
            if len(home) >= 10:
                break
    known = {c["no"]: c for c in state["categories"] if c.get("no")}
    overlap = sum(1 for no in home if no in known)
    trusted = len(home) >= 10 and overlap >= 5
    print(f"categories from home: {len(home)} (known: {overlap}, "
          f"trusted: {trusted})")
    if trusted:
        for no, info in home.items():
            cur = known.get(no)
            if cur:
                if cur["name"] != info["name"]:
                    changes.append(f"category renamed: {cur['name']} -> {info['name']}")
                    cur["name"] = info["name"]
                if info["count"] is not None:
                    cur["count"] = info["count"]
            else:
                state["categories"].append(
                    {"no": no, "name": info["name"], "parent": None,
                     "parentName": None, "count": info["count"]})
                changes.append(f"category added: {info['name']} (no={no})")
        gone = [c for c in state["categories"]
                if c.get("no") and c["no"] not in home]
        for c in gone:
            changes.append(f"category removed: {c['name']} (no={c['no']})")
        state["categories"] = [c for c in state["categories"]
                               if not c.get("no") or c["no"] in home]
        known = {c["no"]: c for c in state["categories"] if c.get("no")}
    signature = {no: info["count"] for no, info in home.items()} if trusted else None

    # --- RSS ---------------------------------------------------------
    rss_posts = parse_rss(Path(args.rss_file).read_bytes()
                          if args.rss_file else fetch(RSS_URL))
    if not rss_posts:
        print("RSS returned no posts; aborting without changes")
        return 1
    rss_by_id = {p["logNo"]: p for p in rss_posts}
    print(f"RSS posts: {len(rss_posts)}, newest: {rss_posts[0]['title']}")

    # --- decide full crawl -------------------------------------------
    need_crawl = args.force_crawl or not state.get("signature")
    if signature is not None and signature != state.get("signature"):
        need_crawl = True
    if any(p["logNo"] not in old_posts for p in rss_posts):
        need_crawl = True
    if args.no_crawl or args.rss_file:
        need_crawl = False
    print(f"full crawl: {need_crawl}")

    crawled = None
    if need_crawl and state["categories"]:
        parents = {c["parent"] for c in state["categories"] if c.get("parent")}
        leaves = [c for c in state["categories"] if c["no"] not in parents]
        fetch_page = lambda cat, page, parent_arg="": fetch(  # noqa: E731
            list_url(cat["no"], parent_arg, page))
        found = {}
        ok = True
        for cat in leaves:
            expected = cat.get("count") or 0
            items = crawl_category(cat, expected, fetch_page)
            print(f"  [{cat.get('parentName') or '-'} > {cat['name']}] "
                  f"crawled {len(items)} / expected {expected}")
            if expected >= 32 and len(items) < expected * 0.5:
                print("  too few posts; aborting rebuild, RSS-only sync")
                ok = False
                break
            for p in items:
                found[p["logNo"]] = (cat, p)
        if ok:
            # Direct-to-parent posts: parent list minus subcategory posts.
            for cat in state["categories"]:
                if cat["no"] not in parents:
                    continue
                leaf_sum = sum(c.get("count") or 0 for c in leaves
                               if c.get("parent") == cat["no"])
                gap = (cat.get("count") or 0) - leaf_sum
                known_direct = sum(1 for p in state["posts"]
                                   if p.get("categoryNo") == cat["no"])
                items = crawl_category(cat, cat.get("count"), fetch_page,
                                       parent_arg=cat["no"])
                if (cat.get("count") or 0) >= 32 and \
                        len(items) < (cat.get("count") or 0) * 0.5:
                    print(f"  [{cat['name']} direct] parent crawl partial "
                          f"({len(items)}); keeping known direct posts")
                    for old_post in state["posts"]:
                        if old_post.get("categoryNo") == cat["no"] and \
                                old_post["logNo"] not in found:
                            found[old_post["logNo"]] = (cat, {
                                "logNo": old_post["logNo"],
                                "title": old_post["title"],
                                "date": old_post.get("date"),
                                "hidden": False})
                direct = [p for p in items if p["logNo"] not in found]
                print(f"  [{cat['name']} direct] crawled {len(items)}, "
                      f"direct {len(direct)} / gap {gap}")
                for p in direct:
                    found[p["logNo"]] = (cat, p)
            if ok and len(found) >= 400:
                crawled = found
            else:
                print(f"crawl total {len(found)} too small; RSS-only sync")

    # --- rebuild or incrementally update posts ------------------------
    if crawled is not None:
        posts = []
        for log_no, (cat, item) in crawled.items():
            old = old_posts.get(log_no)
            title = clean_title(item["title"])
            truncated = (not title or title.endswith(("…", "..."))
                         or "댓글수" in title)
            if old and "댓글수" not in old["title"] and (
                    truncated or old["title"].startswith(title.rstrip("…."))
                    or title.startswith(old["title"][:20])
                    or title.endswith(old["title"])):
                title = old["title"]
                truncated = False
            if log_no in rss_by_id and rss_by_id[log_no]["title"]:
                title = rss_by_id[log_no]["title"]
                truncated = False
            if truncated and not args.rss_file:
                title = post_title(log_no) or title
            path = (f"{cat['parentName']} > {cat['name']}"
                    if cat.get("parentName") else cat["name"])
            post = {"logNo": log_no, "title": title, "category": cat["name"],
                    "categoryNo": cat["no"], "path": path,
                    "date": (rss_by_id.get(log_no, {}).get("date")
                             or item["date"] or (old or {}).get("date"))}
            posts.append(post)
            if old is None:
                changes.append(f"added [{path}] {post['date']} {title}")
            elif old.get("path") and old["path"] != path:
                changes.append(f"moved [{old['path']} -> {path}] {title}")
            elif old["category"] != cat["name"]:
                changes.append(f"moved [{old['category']} -> {path}] {title}")
        for rp in rss_posts:
            if rp["logNo"] not in crawled and \
                    rp["logNo"] not in {p["logNo"] for p in posts}:
                posts.append({"logNo": rp["logNo"], "title": rp["title"],
                              "category": rp["category"] or "기타",
                              "categoryNo": None,
                              "path": rp["category"] or "기타",
                              "date": rp["date"]})
                changes.append(f"kept from RSS [{rp['category']}] "
                               f"{rp['title']}")
        kept_ids = {p["logNo"] for p in posts}
        for log_no, old in old_posts.items():
            if log_no not in crawled and log_no not in kept_ids:
                if not args.rss_file and post_is_public(log_no):
                    posts.append(old)
                    changes.append(f"kept (still public, unknown "
                                   f"category) [{old['category']}] "
                                   f"{old['title']}")
                else:
                    changes.append(f"removed [{old['category']}] "
                                   f"{old['title']}")
        state["posts"] = posts
        if signature is not None:
            state["signature"] = signature
    else:
        posts_by_id = {p["logNo"]: p for p in state["posts"]}
        cat_names = {c["name"] for c in state["categories"]}
        for rp in rss_posts:
            cur = posts_by_id.get(rp["logNo"])
            if cur is None:
                cat = rp["category"] or "기타"
                post = {"logNo": rp["logNo"], "title": rp["title"],
                        "category": cat, "date": rp["date"]}
                state["posts"].append(post)
                posts_by_id[rp["logNo"]] = post
                changes.append(f"added [{cat}] {rp['date']} {rp['title']}")
            else:
                if rp["title"] and cur["title"] != rp["title"]:
                    changes.append(f"title changed: {cur['title']} -> {rp['title']}")
                    cur["title"] = rp["title"]
                if rp["category"] and cur["category"] != rp["category"] \
                        and rp["category"] in cat_names:
                    changes.append(f"moved [{cur['category']} -> "
                                   f"{rp['category']}] {cur['title']}")
                    cur["category"] = rp["category"]
                if rp["date"]:
                    cur["date"] = rp["date"]
        rss_dates = sorted(p["date"] for p in rss_posts if p["date"])
        if rss_dates:
            oldest = rss_dates[0]
            kept = []
            for p in state["posts"]:
                if p.get("date") and p["date"] > oldest \
                        and p["logNo"] not in rss_by_id:
                    changes.append(f"removed (gone from RSS) "
                                   f"[{p['category']}] {p['title']}")
                else:
                    kept.append(p)
            state["posts"] = kept

    state["posts"].sort(key=lambda p: int(p["logNo"]), reverse=True)
    for c in state["categories"]:
        c["count"] = c.get("count")
    counts = Counter(p["category"] for p in state["posts"])
    junk = sum(1 for p in state["posts"]
               if "댓글수" in p["title"] or p["title"].endswith(("…", "...")))
    print(f"archive posts: {len(state['posts'])}, sections: {len(counts)}, "
          f"unclean titles: {junk}")
    for name, n in counts.most_common():
        print(f"  {name} ({n})")
    for line in changes[:80]:
        print(line)
    if len(changes) > 80:
        print(f"... and {len(changes) - 80} more changes")

    # --- grass.json Blog counts (merge; keep older dates) -------------
    grass_path = ROOT / "grass.json"
    try:
        grass = json.loads(grass_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        grass = {}
    grass.setdefault("github", [])
    blog_counts = grass.get("blog") if isinstance(grass.get("blog"), dict) else {}
    rss_counts = Counter(p["date"] for p in rss_posts if p["date"])
    state_counts = Counter(p["date"] for p in state["posts"] if p.get("date"))
    rss_dates = sorted(rss_counts)
    for when, count in rss_counts.items():
        if rss_dates and when > rss_dates[0]:
            blog_counts[when] = max(count, state_counts.get(when, 0))
        else:
            blog_counts[when] = max(int(blog_counts.get(when, 0)), count)
    grass["blog"] = dict(sorted(blog_counts.items()))
    print(f"grass blog dates: {len(grass['blog'])}, "
          f"latest: {list(grass['blog'].items())[-3:]}")

    if args.dry_run:
        return 0
    write_if_changed(ROOT / "blog.json",
                     json.dumps(state, ensure_ascii=False, indent=1) + "\n")
    write_if_changed(ROOT / "blog.html", render_blog_html(state))
    write_if_changed(grass_path,
                     json.dumps(grass, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
