#!/usr/bin/env python3
"""
PTT 看板關鍵字即時通知 -> Telegram
預設監看 watch(錶版)，可在 config.json 改成任何看板。
"""

import json
import os
import re
import sys
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE = "https://www.ptt.cc"
ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "config.json"
SEEN_PATH = ROOT / "seen.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
}
COOKIES = {"over18": "1"}


def load_json(path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return default
    return default


def fetch_index(board, pages=1):
    """抓最新 N 頁的文章列表。pages=1 就是首頁(最新約 20 篇)。"""
    posts = []
    url = f"{BASE}/bbs/{board}/index.html"

    for _ in range(pages):
        resp = requests.get(url, headers=HEADERS, cookies=COOKIES, timeout=15)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        for ent in soup.select("div.r-ent"):
            a = ent.select_one("div.title a")
            if not a:          # 已刪除的文章沒有連結
                continue
            href = a["href"]
            m = re.search(r"(M\.\d+\.A\.[0-9A-Z]+)", href)
            if not m:
                continue
            author_el = ent.select_one("div.author")
            date_el = ent.select_one("div.date")
            posts.append({
                "id": m.group(1),
                "title": a.get_text(strip=True),
                "url": BASE + href,
                "author": author_el.get_text(strip=True) if author_el else "",
                "date": date_el.get_text(strip=True) if date_el else "",
            })

        # 往前一頁（「‹ 上頁」按鈕）
        prev = soup.select_one("a.btn.wide:-soup-contains('上頁')")
        if not prev:
            break
        url = BASE + prev["href"]
        time.sleep(1)          # 對 PTT 客氣一點

    return posts


def match(title, rule):
    """
    any     : 命中其中一個就算(必填)
    all     : 這些全部都要出現(選填)
    exclude : 出現任一個就排除(選填)
    大小寫不敏感。
    """
    t = title.lower()
    anys = [k.lower() for k in rule.get("any", [])]
    alls = [k.lower() for k in rule.get("all", [])]
    nots = [k.lower() for k in rule.get("exclude", [])]

    if anys and not any(k in t for k in anys):
        return False
    if alls and not all(k in t for k in alls):
        return False
    if nots and any(k in t for k in nots):
        return False
    return bool(anys or alls)


def send_telegram(token, chat_id, text):
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        },
        timeout=15,
    )
    if not r.ok:
        print(f"[warn] Telegram 回應 {r.status_code}: {r.text}", file=sys.stderr)
    return r.ok


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        sys.exit("缺少 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 環境變數")

    cfg = load_json(CONFIG_PATH, {})
    board = cfg.get("board", "watch")
    pages = int(cfg.get("pages", 1))
    rules = cfg.get("rules", [])

    seen_data = load_json(SEEN_PATH, {"ids": []})
    seen = set(seen_data.get("ids", []))
    first_run = len(seen) == 0

    posts = fetch_index(board, pages)
    print(f"抓到 {len(posts)} 篇（{board}），已看過 {len(seen)} 筆")

    hits = []
    for p in posts:
        if p["id"] in seen:
            continue
        for rule in rules:
            if match(p["title"], rule):
                hits.append((rule.get("name", "關鍵字"), p))
                break

    if first_run:
        # 第一次執行只建立基準，不轟炸通知
        print(f"首次執行：標記 {len(posts)} 篇為已讀，不發送通知")
        hits = []
    else:
        for rule_name, p in hits:
            msg = (
                f"🔔 <b>{rule_name}</b>\n"
                f"{p['title']}\n"
                f"<i>{p['author']} · {p['date']}</i>\n"
                f"{p['url']}"
            )
            send_telegram(token, chat_id, msg)
            time.sleep(0.5)
        print(f"發送 {len(hits)} 則通知")

    # 更新已讀清單，只保留最近 800 筆
    seen.update(p["id"] for p in posts)
    SEEN_PATH.write_text(
        json.dumps({"ids": sorted(seen)[-800:]}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
