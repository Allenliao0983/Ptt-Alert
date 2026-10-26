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
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

# PTT 本站封鎖雲端機房 IP（GitHub Actions 跑在 Azure 上），直接抓會 403。
# 改抓第三方鏡像 pttweb.cc，文章 ID 與原站相同，連結仍指回 PTT 本站。
BASE = "https://www.pttweb.cc"
PTT_BASE = "https://www.ptt.cc"
# 看板列表的候選路徑，依序嘗試。/page 是仿 PTT 的分頁檢視（完整、依時間排序），
# 首頁 /bbs/<board> 可能帶有篩選或改以熱度排序，當備援用。
BOARD_PATHS = ["/bbs/{board}/page", "/bbs/{board}"]
TPE = timezone(timedelta(hours=8))
ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "config.json"
SEEN_PATH = ROOT / "seen.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
}
COOKIES = {"over18": "1"}

RETRIES = 3
BACKOFF = [5, 15]      # 第 1、2 次失敗後各等幾秒


def load_config():
    """讀設定檔。語法錯誤要大聲喊，不能安靜地當成沒規則。"""
    if not CONFIG_PATH.exists():
        sys.exit("[error] 找不到 config.json")
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        sys.exit(f"[error] config.json 語法錯誤（第 {e.lineno} 行）：{e.msg}")

    rules = cfg.get("rules", [])
    if not rules:
        sys.exit("[error] config.json 裡沒有任何規則，不會有通知")

    for i, r in enumerate(rules):
        if not (r.get("any") or r.get("all")):
            sys.exit(f"[error] 第 {i+1} 條規則（{r.get('name','未命名')}）沒有 any 也沒有 all")
    print(f"設定讀取成功，共 {len(rules)} 條規則：" +
          "、".join(r.get("name", "未命名") for r in rules))
    return cfg


def load_seen():
    if SEEN_PATH.exists():
        try:
            return set(json.loads(SEEN_PATH.read_text(encoding="utf-8")).get("ids", []))
        except json.JSONDecodeError:
            print("[warn] seen.json 損毀，視為全新開始", file=sys.stderr)
    return set()


def get_with_retry(url):
    """對方偶爾會掐斷連線，重試幾次再放棄。"""
    last = None
    for attempt in range(RETRIES):
        try:
            resp = requests.get(url, headers=HEADERS, cookies=COOKIES, timeout=20)
            resp.raise_for_status()
            return resp
        except requests.RequestException as e:
            last = e
            if attempt < RETRIES - 1:
                wait = BACKOFF[attempt]
                print(f"[warn] 第 {attempt+1} 次連線失敗，{wait} 秒後重試：{e}", file=sys.stderr)
                time.sleep(wait)
    raise last


def clean_title(raw):
    """
    pttweb 的連結文字是「完整標題 + 去掉標籤的同一句」，例如
    「[賣錶] XX XX」或「Re: [心得] YY Re: YY」。這裡還原成一份。
    """
    t = " ".join(raw.split())
    words = t.split(" ")
    for i in range(len(words) - 1, 0, -1):
        left, right = " ".join(words[:i]), " ".join(words[i:])
        # 把 left 的 [標籤] 拿掉後，應該就等於 right
        stripped = left
        a, b = stripped.find("["), stripped.find("]")
        if 0 <= a < b:
            stripped = (stripped[:a] + stripped[b + 1:])
        if " ".join(stripped.split()) == right:
            return left
    return t


def parse_list(html, board):
    """從列表頁 HTML 取出文章。文章 ID 內含發文時間戳，用它排序與顯示日期。"""
    soup = BeautifulSoup(html, "html.parser")
    pattern = re.compile(rf"^/bbs/{re.escape(board)}/(M\.(\d+)\.A\.[0-9A-Z]+)$")

    posts, seen_ids = [], set()
    for a in soup.find_all("a", href=True):
        m = pattern.match(a["href"])
        if not m:
            continue
        aid, epoch = m.group(1), int(m.group(2))
        if aid in seen_ids:        # 同一篇可能有縮圖連結重複出現
            continue
        title = clean_title(a.get_text(" ", strip=True))
        if not title:
            continue
        seen_ids.add(aid)
        posts.append({
            "id": aid,
            "ts": epoch,
            "title": title,
            "url": f"{PTT_BASE}/bbs/{board}/{aid}.html",
            "author": "",
            "date": datetime.fromtimestamp(epoch, TPE).strftime("%m/%d %H:%M"),
        })

    posts.sort(key=lambda p: p["ts"], reverse=True)
    return posts


def fetch_index(board, pages=1):
    """依序嘗試候選路徑，第一個抓到文章的就用。"""
    last_err = None
    for tmpl in BOARD_PATHS:
        url = BASE + tmpl.format(board=board)
        try:
            posts = parse_list(get_with_retry(url).text, board)
        except requests.RequestException as e:
            last_err = e
            print(f"[warn] {url} 取得失敗：{e}", file=sys.stderr)
            continue
        if posts:
            print(f"來源 {url}：取得 {len(posts)} 篇")
            return posts
        print(f"[warn] {url} 解析不到任何文章，改試下一個來源", file=sys.stderr)
    if last_err:
        raise last_err
    return []


def match(title, rule):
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
        json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
        timeout=15,
    )
    if not r.ok:
        print(f"[warn] Telegram 回應 {r.status_code}: {r.text}", file=sys.stderr)
    return r.ok


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        sys.exit("[error] 缺少 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID")

    cfg = load_config()
    board = cfg.get("board", "watch")
    pages = int(cfg.get("pages", 1))
    rules = cfg["rules"]

    seen = load_seen()
    first_run = not seen

    try:
        posts = fetch_index(board, pages)
    except requests.RequestException as e:
        # 連不上通常是暫時性的，10 分鐘後排程會再跑一次。
        # 這裡正常退出，避免每次網路打嗝都寄一封失敗通知信給你。
        print(f"[warn] 連線失敗，本輪跳過：{e}", file=sys.stderr)
        return

    print(f"抓到 {len(posts)} 篇（{board}），已看過 {len(seen)} 筆")

    # 診斷用：印出最新幾篇「程式實際看到的標題」。
    # 若這裡缺了你在 PTT 上看得到的新文，問題在抓取來源；
    # 若有這些文卻沒通知，問題在 config.json 的規則。
    print("最新文章（標題為程式實際用來比對的內容）：")
    for p in posts[:8]:
        flag = "已讀" if p["id"] in seen else "新"
        print(f"  [{flag}] {p['date']}  {p['title']}")

    hits = []
    for p in posts:
        if p["id"] in seen:
            continue
        for rule in rules:
            if match(p["title"], rule):
                hits.append((rule.get("name", "關鍵字"), p))
                break

    if first_run:
        print(f"首次執行：標記 {len(posts)} 篇為已讀，不發送通知")
    else:
        for rule_name, p in hits:
            meta = " · ".join(x for x in (p["author"], p["date"]) if x)
            msg = (f"🔔 <b>{rule_name}</b>\n"
                   f"{p['title']}\n"
                   + (f"<i>{meta}</i>\n" if meta else "")
                   + p["url"])
            send_telegram(token, chat_id, msg)
            time.sleep(0.5)
        print(f"新文章 {len([p for p in posts if p['id'] not in seen])} 篇，"
              f"命中 {len(hits)} 篇，已發送通知")

    seen.update(p["id"] for p in posts)
    SEEN_PATH.write_text(
        json.dumps({"ids": sorted(seen)[-800:]}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
