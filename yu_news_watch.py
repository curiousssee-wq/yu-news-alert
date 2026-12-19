#!/usr/bin/env python3
"""영남대 뉴스 게시판 새 글 감시 -> ntfy 푸시 알림.

사용법
  python yu_news_watch.py            # 평소 실행 (GitHub Actions가 30분마다 호출)
  python yu_news_watch.py --test     # 폰으로 테스트 알림만 보냄
  python yu_news_watch.py --debug    # 게시판 파싱 결과만 출력 (알림/저장 없음)

환경변수 NTFY_TOPIC 에 ntfy 주제 이름(추측하기 어려운 문자열)을 넣어야 합니다.
표준 라이브러리만 사용합니다.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

BASE = "https://www.yu.ac.kr/main/intro/yu-news.do"
LIST_URL = BASE + "?mode=list&articleLimit=10&article.offset={off}"
PAGE_OFFSETS = [0, 10]          # 한 번에 확인하는 목록 페이지 (최신 20개)
STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.json")
KEEP_SEEN = 300                 # 기억해 둘 글 번호 개수
MAX_INDIVIDUAL_PUSH = 5         # 한 번에 새 글이 많을 때 개별 알림 최대 개수
FAIL_ALERT_AT = 6               # 연속 실패가 이 횟수가 되면 폰으로 경고
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
KST = timezone(timedelta(hours=9))
DATE_RE = re.compile(r"\d{4}\.\d{2}\.\d{2}")
ARTICLE_RE = re.compile(r"articleNo=(\d+)")


# ---------------------------------------------------------------- 파싱
class _RowParser(HTMLParser):
    """<tr> 단위로 articleNo 링크, 제목, 작성일, 작성자를 모은다."""

    def __init__(self, base_url):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.rows = []
        self._row = None
        self._cell = None
        self._a_text = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "tr":
            self._row = {"cells": [], "no": None, "href": None,
                         "title_attr": None, "a_text": ""}
        elif self._row is not None and tag in ("td", "th"):
            self._cell = []
        elif self._row is not None and tag == "a":
            href = a.get("href") or ""
            m = ARTICLE_RE.search(href)
            if (m and "fileDownload" not in href and self._row["no"] is None):
                self._row["no"] = m.group(1)
                self._row["href"] = urllib.parse.urljoin(
                    self.base_url, href.replace("&amp;", "&"))
                self._row["title_attr"] = a.get("title")
                self._a_text = []

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)
        if self._a_text is not None:
            self._a_text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._a_text is not None:
            self._row["a_text"] = " ".join("".join(self._a_text).split())
            self._a_text = None
        elif tag in ("td", "th") and self._row is not None and self._cell is not None:
            self._row["cells"].append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row["no"]:
                self.rows.append(self._row)
            self._row = None


def _clean_title(raw):
    t = " ".join((raw or "").split())
    t = re.sub(r"\s*자세히\s*보기\s*$", "", t)
    return t.strip()


def parse_list(html, base_url=BASE):
    """목록 HTML -> [{no, title, date, author, link}] (화면 순서 유지, 중복 제거)."""
    p = _RowParser(base_url)
    p.feed(html)
    out, seen = [], set()
    for r in p.rows:
        if r["no"] in seen:
            continue
        seen.add(r["no"])
        title = _clean_title(r["title_attr"]) or _clean_title(r["a_text"]) or "(제목 없음)"
        date, author = "", ""
        for i, c in enumerate(r["cells"]):
            m = DATE_RE.search(c)
            if m:
                date = m.group(0)
                if i >= 1 and r["cells"][i - 1] and not DATE_RE.search(r["cells"][i - 1]):
                    author = r["cells"][i - 1]
                break
        out.append({"no": r["no"], "title": title, "date": date,
                    "author": author, "link": r["href"]})
    return out


# ---------------------------------------------------------------- 네트워크
def http_get(url, tries=2):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=25) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3)
    raise last


def fetch_posts():
    posts, seen = [], set()
    for off in PAGE_OFFSETS:
        try:
            html = http_get(LIST_URL.format(off=off))
        except Exception as e:  # noqa: BLE001
            print(f"[경고] offset={off} 목록을 못 가져옴: {e}", file=sys.stderr)
            continue
        for p in parse_list(html):
            if p["no"] not in seen:
                seen.add(p["no"])
                posts.append(p)
        time.sleep(1)
    return posts


def push(topic, title, message, click=None, priority=3):
    """ntfy JSON 발행 (한글 안전)."""
    body = {"topic": topic, "title": title, "message": message,
            "priority": priority, "tags": ["bell"]}
    if click:
        body["click"] = click
    req = urllib.request.Request(
        "https://ntfy.sh/", data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


# ---------------------------------------------------------------- 상태
def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")


def notify_new(topic, new_posts):
    """새 글을 오래된 것부터 보내서 폰 맨 위에 가장 최신 글이 오게 한다."""
    ordered = list(reversed(new_posts))          # 화면은 최신이 위 -> 뒤집기
    shown, rest = ordered[-MAX_INDIVIDUAL_PUSH:], ordered[:-MAX_INDIVIDUAL_PUSH]
    if rest:
        push(topic, f"영남대 뉴스 새 글 {len(rest)}개 더",
             "알림이 많아 일부는 묶었어요. 게시판에서 확인하세요.", BASE + "?mode=list")
    for p in shown:
        meta = " · ".join(x for x in (p["author"], p["date"]) if x)
        push(topic, "영남대 뉴스 새 글", f"{p['title']}\n{meta}".strip(), p["link"])


def main(argv):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    debug = "--debug" in argv

    if "--test" in argv:
        if not topic:
            print("NTFY_TOPIC 이 비어 있어요.", file=sys.stderr)
            return 2
        push(topic, "영남대 알림 테스트", "이 알림이 보이면 폰 연결이 정상이에요.")
        print("테스트 알림 전송 완료")
        return 0

    posts = fetch_posts()
    if debug:
        print(f"파싱된 글 {len(posts)}개")
        for p in posts:
            print(p["no"], p["date"], p["author"], "|", p["title"])
            print("   ", p["link"])
        return 0 if posts else 1

    if not topic:
        print("NTFY_TOPIC 이 비어 있어요.", file=sys.stderr)
        return 2

    today = datetime.now(KST).strftime("%Y-%m-%d")
    state = load_state()
    first_run = state is None
    if first_run:
        state = {"seen": [], "fails": 0, "checked": today}

    if not posts:                                  # 전부 실패 또는 구조 변경
        state["fails"] = int(state.get("fails", 0)) + 1
        save_state(state)
        print("[오류] 글 목록을 읽지 못했어요 (연속 실패 %d회)" % state["fails"],
              file=sys.stderr)
        if state["fails"] == FAIL_ALERT_AT:
            push(topic, "영남대 알림 점검 필요",
                 "게시판을 연속으로 읽지 못하고 있어요. 접속 차단이나 페이지 구조 변경일 수 있어요.",
                 priority=4)
        return 1

    recovered = int(state.get("fails", 0)) >= FAIL_ALERT_AT
    state["fails"] = 0
    state["checked"] = today
    known = set(state["seen"])

    if first_run:
        state["seen"] = [p["no"] for p in posts][:KEEP_SEEN]
        save_state(state)
        push(topic, "영남대 새 글 알림 연결 완료",
             f"앞으로 새 글이 올라오면 알려드릴게요.\n현재 최신 글: {posts[0]['title']}",
             posts[0]["link"])
        print(f"기준 목록 {len(posts)}개 저장 (첫 실행, 새 글 알림 없음)")
        return 0

    new_posts = [p for p in posts if p["no"] not in known]
    if new_posts:
        notify_new(topic, new_posts)
        print(f"새 글 {len(new_posts)}개 알림 전송")
    else:
        print("새 글 없음")
    if recovered:
        push(topic, "영남대 알림 복구", "게시판 읽기가 다시 정상이에요.")

    merged = [p["no"] for p in new_posts] + state["seen"]
    state["seen"] = list(dict.fromkeys(merged))[:KEEP_SEEN]
    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
