#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Codex 每日日报 v2 —— WxPusher 推送 · 精美 HTML 排版 · 配图 · 漏发自动补投

特性:
  * HTML 卡片式排版（渐变头图 / 分区卡片 / 项目卡片 / 推荐卡片），推送到微信
  * 配图: GitHub 项目自动带官方封面图; 新闻尽量抓文章头图
  * 漏发补投: 每天 7:00 检查所有未发送日期, 逐日补生成补发(最多 14 天)
  * 状态文件 state.json 记录已发送日期, 保证不重不漏

用法:
  python daily_digest.py                    # 完整流程(自动补发所有漏发日期 + 今天)
  python daily_digest.py --dry-run          # 只生成不推送(保存到 output/)
  python daily_digest.py --test-push        # 发一条测试消息
  python daily_digest.py --setup-wxpusher   # 查询关注用户并保存 UID
  python daily_digest.py --set-token AT_xxx # 写入 appToken
  python daily_digest.py --no-llm           # 不调用 AI(模板版)
  python daily_digest.py --date 2026-10-09 --dry-run   # 单独生成某个日期
"""
from __future__ import annotations

import argparse
import datetime as dt
import html as html_mod
import hashlib
import json
import logging
import os
import re
import sys
import time
import traceback

import requests
import feedparser

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(BASE_DIR, "output")
# Delivery state is shared across copies of this project on the same machine.
# Two project folders must not both send the same edition.
DELIVERY_STATE_DIR = os.environ.get("DIGEST_STATE_DIR") or os.path.join(os.path.expanduser("~"), ".codex-digest")
os.makedirs(DELIVERY_STATE_DIR, exist_ok=True)
LOG_DIR = os.path.join(BASE_DIR, "log")
STATE_PATH = os.path.join(BASE_DIR, "state.json")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
HEADERS = {"User-Agent": UA}

# GitHub token 只加在 api.github.com 的请求上。不能塞进全局 HEADERS，
# 否则它会被一起发给新闻源、图片 CDN 这些第三方站点。
GH_TOKEN = ""


def gh_headers():
    h = dict(HEADERS)
    if GH_TOKEN:
        h["Authorization"] = "Bearer " + GH_TOKEN
        h["Accept"] = "application/vnd.github+json"
    return h
TZ = dt.timezone(dt.timedelta(hours=8))
FONT = "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;"
log = logging.getLogger("digest")

DEFAULT_CONFIG = {
    "options": {
        "news_window_hours": 36,
        "news_max_candidates": 24,
        "news_per_feed": 4,
        "repos_for_llm": 10,
        "catchup_repos": 7,
        "readme_chars": 3000,
    },
    "catchup": {"max_days": 14},
    "images": {"repo_cards": True, "news_og": True},
    "llm": {
        "enabled": True,
        "base_url": "",
        "model": "",
        "bearer_token": "",
        "max_output_tokens": 6000,
        "timeout_seconds": 420,
    },
    "news_feeds": [
        {"name": "smol.ai", "url": "https://news.smol.ai/rss.xml"},
        {"name": "TLDR AI", "url": "https://tldr.tech/api/rss/ai"},
        {"name": "量子位", "url": "https://www.qbitai.com/feed"},
        {"name": "机器之心", "url": "https://www.jiqizhixin.com/rss"},
        {"name": "TechCrunch AI", "url": "https://techcrunch.com/category/artificial-intelligence/feed/"},
        {"name": "The Verge", "url": "https://www.theverge.com/rss/index.xml"},
        {"name": "Simon Willison", "url": "https://simonwillison.net/atom/everything/"},
        {"name": "Latent Space", "url": "https://www.latent.space/feed"},
    ],
    "github": {
        "token": "",
        "trending_since": "daily",
        "search_days": 7,
        "search_min_stars": 50,
        "search_per_page": 12,
    },
    "repos": {
        "history_days": 21,
        "new_count": 3,
        "useful_count": 2,
        "fun_count": 2,
    },
    "skills": {
        "enabled": True, "count": 4, "lookback_days": 60, "min_stars": 20, "readme_chars": 2000,
        "queries": ["topic:codex-skills", "codex skill in:name,description",
                    "codex skills in:name,description", "codex-skills in:name,description"],
    },
    "channels": {
        "wxpusher": {"enabled": True, "app_token": "", "uids": [], "topic_ids": [], "mode": "auto",
                     "github_uids": [], "topic_full": False, "auto_full": True},
    },
    "retention": {"output_days": 90, "log_days": 30},
}


# ---------------------------------------------------------------- 基础工具

def setup_logging():
    os.makedirs(LOG_DIR, exist_ok=True)
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    log.info("进程启动 pid=%d argv=%s", os.getpid(), " ".join(sys.argv[1:]) or "(default)")
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    fh = logging.FileHandler(os.path.join(LOG_DIR, "digest-%s.log" % dt.datetime.now(TZ).strftime("%Y-%m-%d")),
                             encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(sh)


def clip(text: str, limit_bytes: int) -> str:
    if not text:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= limit_bytes:
        return text
    return raw[:limit_bytes].decode("utf-8", "ignore").rstrip() + "…"


def clean_text(s: str, limit: int = 400) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = html_mod.unescape(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def now8() -> dt.datetime:
    return dt.datetime.now(TZ)


def _atomic_json_write(path: str, value) -> None:
    """Write JSON to a sibling temp file, then atomically replace the target."""
    tmp = path + ".tmp-%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class DshDailyLock:
    """Cross-process lock for one DSH daily date.

    The scheduled task and a logon/sleep catch-up may start together. The old
    state check alone was racy because both processes could read the same stale
    history before either wrote it.
    """

    def __init__(self, date_str: str):
        self.path = os.path.join(DELIVERY_STATE_DIR, ".dsh-daily-%s.lock" % date_str)

    def __enter__(self):
        os.makedirs(BASE_DIR, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if dsh_lock_is_stale(self.path):
                log.warning("发现过期 DSH 运行锁，清理后重试: %s", self.path)
                try:
                    os.remove(self.path)
                except Exception as ex:
                    log.warning("过期 DSH 运行锁清理失败: %s", ex)
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            else:
                raise
        try:
            os.write(fd, ("%d %s\n" % (os.getpid(), now8().isoformat())).encode("ascii"))
        finally:
            os.close(fd)
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass
        except Exception as ex:
            log.warning("DSH 运行锁清理失败: %s", ex)
        return False


def dsh_lock_is_stale(path: str, max_age_seconds: int = 1800) -> bool:
    try:
        return (time.time() - os.path.getmtime(path)) > max_age_seconds
    except OSError:
        return False



def delivery_guard_begin(title: str, fingerprint: str, day: str, window_seconds: int = 1800) -> bool:
    """Atomically reserve a delivery slot before calling WxPusher.

    Returns False when the same edition was delivered (or is being delivered)
    within the window. This is the last line of defence against two different
    processes sending the same daily report.
    """
    path = os.path.join(DELIVERY_STATE_DIR, "delivery_ledger.json")
    now = time.time()
    try:
        data = json.load(open(path, encoding="utf-8")) if os.path.isfile(path) else {}
    except Exception:
        data = {}
    key = day + "|" + fingerprint[:24]
    prev = data.get(key)
    if prev and now - float(prev.get("ts") or 0) < window_seconds:
        log.warning("发送闸门拦截：%s 在 %.0f 秒内已投递（%s）", day, now - float(prev.get("ts") or 0), prev.get("title") or title)
        return False
    data = {k: v for k, v in data.items() if now - float((v or {}).get("ts") or 0) < 14 * 86400}
    data[key] = {"ts": now, "title": title, "status": "sending"}
    try:
        _atomic_json_write(path, data)
    except Exception as ex:
        log.warning("发送闸门写入失败: %s", ex)
    return True


def delivery_guard_finish(fingerprint: str, day: str, message_id: str) -> None:
    path = os.path.join(BASE_DIR, "delivery_ledger.json")
    try:
        data = json.load(open(path, encoding="utf-8")) if os.path.isfile(path) else {}
    except Exception:
        data = {}
    key = day + "|" + fingerprint[:24]
    rec = data.get(key) or {}
    rec.update({"ts": time.time(), "status": "sent", "messageContentId": message_id})
    data[key] = rec
    try:
        _atomic_json_write(path, data)
    except Exception as ex:
        log.warning("发送闸门完成写入失败: %s", ex)


def day_already_delivered(day: str, window_seconds: int = 6 * 3600) -> bool:
    """True if any AI-digest edition (normal or fallback) was sent that day."""
    path = os.path.join(BASE_DIR, "delivery_ledger.json")
    try:
        data = json.load(open(path, encoding="utf-8")) if os.path.isfile(path) else {}
    except Exception:
        data = {}
    now = time.time()
    for key, rec in data.items():
        if not key.startswith(day + "|"):
            continue
        if rec.get("status") != "sent":
            continue
        if now - float(rec.get("ts") or 0) < window_seconds:
            return True
    return False

def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def autodetect_llm(llm_cfg: dict):
    path = os.path.join(os.path.expanduser("~"), ".codex", "config.toml")
    text = ""
    if os.path.isfile(path):
        try:
            text = open(path, encoding="utf-8", errors="replace").read()
        except Exception:
            text = ""
    if text:
        if not llm_cfg.get("model"):
            m = re.search(r'^model\s*=\s*"([^"]+)"', text, re.M)
            if m:
                llm_cfg["model"] = m.group(1)
        if not llm_cfg.get("bearer_token"):
            m = re.search(r'experimental_bearer_token\s*=\s*"([^"]+)"', text)
            if m:
                llm_cfg["bearer_token"] = m.group(1)
        if not llm_cfg.get("base_url"):
            m = re.search(r'\[model_providers\.custom\][^\[]*?base_url\s*=\s*"([^"]+)"', text, re.S)
            if m:
                llm_cfg["base_url"] = m.group(1).rstrip("/")
    if not llm_cfg.get("bearer_token"):
        # 新版 Codex 不再把密钥写进 config.toml，而是放在 auth.json 的 OPENAI_API_KEY
        auth_path = os.path.join(os.path.expanduser("~"), ".codex", "auth.json")
        if os.path.isfile(auth_path):
            try:
                auth = json.load(open(auth_path, encoding="utf-8")) or {}
            except Exception:
                auth = {}
            for key in ("OPENAI_API_KEY", "openai_api_key", "api_key"):
                val = auth.get(key)
                if isinstance(val, str) and val.strip():
                    llm_cfg["bearer_token"] = val.strip()
                    log.info("已从 ~/.codex/auth.json 读取 LLM 密钥（%s）", key)
                    break


def load_config(path: str) -> dict:
    cfg = DEFAULT_CONFIG
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            user_cfg = json.load(f)
        cfg = deep_merge(DEFAULT_CONFIG, user_cfg)
    autodetect_llm(cfg["llm"])
    global GH_TOKEN
    GH_TOKEN = (os.environ.get("GITHUB_TOKEN")
                or (cfg.get("github") or {}).get("token") or "").strip()
    return cfg


def load_state(path: str):
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            log.warning("state.json 读取失败，将重新初始化")
    return None


def save_state(path: str, st: dict):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)


HISTORY_PATH = os.path.join(BASE_DIR, "repo_history.json")


def load_repo_history(path=None):
    """读取最近推荐过的仓库（用于跨天去重）。"""
    p = path or HISTORY_PATH
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        log.warning("repo_history.json 读取失败，本次不启用去重")
        return {}


def save_repo_history(hist: dict, path=None):
    p = path or HISTORY_PATH
    try:
        with open(p, "w", encoding="utf-8") as f:
            json.dump(hist, f, ensure_ascii=False, indent=2)
    except Exception as ex:
        log.warning("repo_history.json 保存失败: %s", ex)


def recent_repos(hist: dict, days: int):
    """返回最近 days 天内推荐过的仓库名集合。"""
    cutoff = (now8() - dt.timedelta(days=int(days or 0))).date()
    out = set()
    for repo, meta in (hist or {}).items():
        try:
            d = dt.date.fromisoformat(str((meta or {}).get("date") or "")[:10])
        except Exception:
            continue
        if d >= cutoff:
            out.add(str(repo).lower())
    return out


def record_repos(hist: dict, repos, date):
    """把本次推荐的仓库写入历史。"""
    for r in (repos or []):
        name = (r.get("repo") or "").strip()
        if not name:
            continue
        hist[name.lower()] = {"repo": name, "date": date.isoformat()}
    return hist


def cleanup_old_files(cfg: dict):
    """自动清理过期的日报存档与日志，避免无限占用磁盘。"""
    ret = cfg.get("retention") or {}
    now_ts = time.time()

    def _sweep(folder, days, exts, skip_names=()):
        if not days:
            return 0
        cutoff = now_ts - days * 86400
        removed = 0
        try:
            for name in os.listdir(folder):
                if name in skip_names:
                    continue
                full = os.path.join(folder, name)
                if not os.path.isfile(full):
                    continue
                if exts and not name.lower().endswith(tuple(exts)):
                    continue
                try:
                    if os.path.getmtime(full) < cutoff:
                        os.remove(full)
                        removed += 1
                except Exception:
                    pass
        except Exception:
            pass
        return removed

    r1 = _sweep(OUTPUT_DIR, int(ret.get("output_days", 90) or 0), (".md", ".html"),
                skip_names=("latest.md", "latest.html"))
    r2 = _sweep(LOG_DIR, int(ret.get("log_days", 30) or 0), (".log",))
    if r1 or r2:
        log.info("自动清理: 删除过期日报 %d 个、日志 %d 个", r1, r2)


# ---------------------------------------------------------------- 抓取: AI 新闻

def collect_news(cfg: dict, date_filter = None):
    opt = cfg["options"]
    window = dt.timedelta(hours=opt.get("news_window_hours", 36))
    now = now8()
    items, seen = [], set()
    for feed in cfg["news_feeds"]:
        try:
            r = requests.get(feed["url"], headers=HEADERS, timeout=30)
            d = feedparser.parse(r.content)
            got = 0
            for e in d.entries:
                if got >= opt.get("news_per_feed", 4) * (2 if date_filter else 1):
                    break
                title = clean_text(e.get("title") or "", 160)
                link = e.get("link") or ""
                if not title or not link:
                    continue
                key = re.sub(r"\W+", "", title.lower())[:60]
                if key in seen:
                    continue
                published = None
                for f in ("published_parsed", "updated_parsed"):
                    stt = e.get(f)
                    if stt:
                        published = dt.datetime(*stt[:6], tzinfo=dt.timezone.utc).astimezone(TZ)
                        break
                if date_filter is not None:
                    if not published or published.date() != date_filter:
                        continue
                elif published and (now - published) > window:
                    continue
                seen.add(key)
                got += 1
                img = ""
                for m in (e.get("media_content") or []) + (e.get("media_thumbnail") or []):
                    u = m.get("url") or ""
                    if u.startswith("http"):
                        img = u
                        break
                items.append({
                    "source": feed["name"],
                    "title": title,
                    "link": link,
                    "dt": published,
                    "date": published.strftime("%m-%d %H:%M") if published else "",
                    "summary": clean_text(e.get("summary") or e.get("description") or "", 350),
                    "img": img,
                })
            log.info("新闻源 %s: 采用 %d 条", feed["name"], got)
        except Exception as ex:
            log.warning("新闻源 %s 抓取失败: %s", feed["name"], ex)
    items.sort(key=lambda x: x["date"], reverse=True)
    return items[: opt.get("news_max_candidates", 24)]


_og_cache = {}

def fetch_og_image(url: str, timeout: int = 8) -> str:
    if not url:
        return ""
    if url in _og_cache:
        return _og_cache[url]
    img = ""
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        if r.status_code == 200 and r.text:
            m = re.search(r'<meta[^>]+(?:property|name)\s*=\s*["\x27]og:image["\x27][^>]*>', r.text, re.I)
            if m:
                cm = re.search(r'content\s*=\s*["\x27]([^"\x27]+)["\x27]', m.group(0))
                if cm:
                    img = html_mod.unescape(cm.group(1)).strip()
            if not img:
                m = re.search(r'<meta[^>]+(?:property|name)\s*=\s*["\x27]twitter:image["\x27][^>]*>', r.text, re.I)
                if m:
                    cm = re.search(r'content\s*=\s*["\x27]([^"\x27]+)["\x27]', m.group(0))
                    if cm:
                        img = html_mod.unescape(cm.group(1)).strip()
    except Exception:
        img = ""
    low = img.lower()
    if (not img.startswith("http")) or ("logo" in low) or low.endswith(".svg") or "avatar" in low or "icon" in low:
        img = ""
    _og_cache[url] = img
    return img


# ---------------------------------------------------------------- 抓取: GitHub

def fetch_trending(since: str = "daily"):
    url = "https://github.com/trending?since=%s" % since
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    arts = re.findall(r'(?s)<article class="Box-row">(.*?)</article>', r.text)
    out = []
    reserved = {"sponsors", "orgs", "topics", "collections", "trending", "features",
                "settings", "login", "signup", "about", "explore"}
    for a in arts:
        m = re.search(r'<h2[^>]*>\s*<a[^>]*href="/([^"]+)"', a)
        if not m:
            m = re.search(r'href="/([^"/]+/[^"/]+?)"', a)
        if not m:
            continue
        repo = m.group(1)
        if repo.split("/")[0].lower() in reserved:
            continue
        desc = re.search(r'(?s)<p class="col-9[^>]*>\s*(.*?)\s*</p>', a)
        lang = re.search(r'itemprop="programmingLanguage">(.*?)<', a)
        total = re.search(r'href="/%s/stargazers"[^>]*>(.*?)</a>' % re.escape(repo), a, re.S)
        total_n = ""
        if total:
            digits = re.search(r'([\d,]+)', re.sub(r'<[^>]+>', ' ', total.group(1)))
            if digits:
                total_n = digits.group(1)
        today = re.search(r'([\d,]+)\s*stars (today|this week)', a)
        out.append({
            "repo": repo,
            "url": "https://github.com/%s" % repo,
            "desc": clean_text(desc.group(1), 220) if desc else "",
            "lang": clean_text(lang.group(1), 30) if lang else "",
            "stars": total_n,
            "stars_today": today.group(1) if today else "",
            "created": "",
            "source": "GitHub Trending",
        })
    return out


def fetch_search_repos(cfg: dict, date_from = None, date_to = None):
    g = cfg["github"]
    if date_from and date_to:
        q = "created:%s..%s stars:>20" % (date_from.isoformat(), date_to.isoformat())
        per = 15
        src_label = "新创建项目 %s ~ %s" % (date_from.strftime("%m-%d"), date_to.strftime("%m-%d"))
    else:
        since = (now8() - dt.timedelta(days=int(g.get("search_days", 7)))).strftime("%Y-%m-%d")
        q = "created:>%s stars:>%d" % (since, int(g.get("search_min_stars", 50)))
        per = int(g.get("search_per_page", 12))
        src_label = "新创建(最近%d天)" % int(g.get("search_days", 7))
    url = ("https://api.github.com/search/repositories?q=%s&sort=stars&order=desc&per_page=%d"
           % (requests.utils.quote(q, safe=""), per))
    r = requests.get(url, headers=gh_headers(), timeout=30)
    if r.status_code != 200:
        log.warning("GitHub 搜索接口异常: HTTP %s", r.status_code)
        return []
    out = []
    for it in (r.json().get("items") or []):
        out.append({
            "repo": it.get("full_name", ""),
            "url": it.get("html_url", ""),
            "desc": clean_text(it.get("description") or "", 220),
            "lang": it.get("language") or "",
            "stars": str(it.get("stargazers_count", "")),
            "stars_today": "",
            "created": (it.get("created_at") or "")[:10],
            "topics": it.get("topics") or [],
            "source": src_label,
        })
    return out


def fetch_readme(repo: str, limit_chars: int = 3000) -> str:
    urls = []
    for ref in ("HEAD", "main", "master"):
        for name in ("README.md", "readme.md", "README.rst"):
            urls.append("https://raw.githubusercontent.com/%s/%s/%s" % (repo, ref, name))
    for u in urls:
        try:
            r = requests.get(u, headers=HEADERS, timeout=20)
            if r.status_code == 200 and len(r.text) > 80:
                return clean_readme(r.text, limit_chars)
        except Exception:
            continue
    return ""


def clean_readme(text: str, limit_chars: int) -> str:
    lines = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            lines.append("")
            continue
        if "![" in s or "<img" in s or s.startswith("[!["):
            continue
        if re.match(r"^\[[^\]]+\]:", s):
            continue
        s = re.sub(r"<[^>]+>", "", s)
        lines.append(s)
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:limit_chars]


def fetch_skill_repos(cfg: dict, days=None):
    """搜索 Codex / Agent Skill 生态里较新的高星项目。"""
    sk = cfg.get("skills") or {}
    days = int(days or sk.get("lookback_days", 60))
    since = (now8() - dt.timedelta(days=days)).strftime("%Y-%m-%d")
    min_stars = int(sk.get("min_stars", 20))
    out, seen = [], set()
    queries = sk.get("queries") or ["topic:codex-skills"]
    for q in queries:
        query = "%s created:>%s stars:>%d" % (q, since, min_stars)
        url = ("https://api.github.com/search/repositories?q=%s&sort=stars&order=desc&per_page=30"
               % requests.utils.quote(query, safe=""))
        try:
            r = requests.get(url, headers=gh_headers(), timeout=30)
            if r.status_code == 403:
                time.sleep(3)
                r = requests.get(url, headers=gh_headers(), timeout=30)
            if r.status_code != 200:
                log.warning("技能搜索 [%s] 异常: HTTP %s", q, r.status_code)
                continue
            for it in (r.json().get("items") or []):
                repo = it.get("full_name") or ""
                if not repo or repo.lower() in seen:
                    continue
                seen.add(repo.lower())
                out.append({
                    "repo": repo,
                    "url": it.get("html_url") or ("https://github.com/" + repo),
                    "desc": clean_text(it.get("description") or "", 220),
                    "lang": it.get("language") or "",
                    "stars": str(it.get("stargazers_count", "")),
                    "stars_today": "",
                    "created": (it.get("created_at") or "")[:10],
                    "topics": it.get("topics") or [],
                    "source": "Skill 生态",
                })
        except Exception as ex:
            log.warning("技能搜索 [%s] 失败: %s", q, ex)

    def _stars(x):
        try:
            return int(str(x.get("stars") or 0).replace(",", ""))
        except Exception:
            return 0

    def _codex_score(x):
        """Codex 相关度打分：命中 codex 最高，其次 skill/agent，最后看星数。"""
        blob = ("%s %s %s" % (x.get("repo", ""), x.get("desc", ""),
                              " ".join(x.get("topics") or []))).lower()
        score = 0
        if "codex" in blob:
            score += 100
        if "skill" in blob:
            score += 30
        if "claude" in blob or "agent" in blob:
            score += 10
        stars = _stars(x)
        score += min(stars, 5000) / 1000.0   # 星数做温和加权
        return score

    def _relevant(x):
        """必须与 Codex 相关，且是提升编码/工程能力的技能。"""
        blob = ("%s %s %s" % (x.get("repo", ""), x.get("desc", ""),
                              " ".join(x.get("topics") or []))).lower()
        if "codex" not in blob:
            return False
        # 排除垂直内容类技能（内容创作/电商/营销等），只保留编码代理增强
        drop = ("xiaohongshu", "小红书", "marketing", "seo", "copywrit", "ecommerce",
                "shopify", "podcast", "subtitle", "logo-design", "wedding", "fashion")
        return not any(k in blob for k in drop)

    out = [x for x in out if _relevant(x)]
    out.sort(key=_codex_score, reverse=True)
    return out


def fetch_repo_details(repo: str):
    """取单个仓库的元信息（用于补足实用/趣味项目）。"""
    try:
        r = requests.get("https://api.github.com/repos/%s" % repo, headers=gh_headers(), timeout=25)
        if r.status_code != 200:
            return None
        it = r.json()
        return {
            "repo": it.get("full_name") or repo,
            "url": it.get("html_url") or ("https://github.com/" + repo),
            "desc": clean_text(it.get("description") or "", 220),
            "lang": it.get("language") or "",
            "stars": str(it.get("stargazers_count", "")),
            "stars_today": "",
            "created": (it.get("created_at") or "")[:10],
            "topics": it.get("topics") or [],
            "source": "精选",
        }
    except Exception:
        return None


def fetch_useful_repos(cfg: dict, exclude=None):
    """实用项目：近半年高星、对开发者真正有用的工具/框架。"""
    exclude = exclude or set()
    keep = ("developer tool", "cli", "framework", "library", "sdk", "terminal",
            "editor", "database", "self-hosted", "automation", "devops", "api",
            "tool", "engine", "runtime", "compiler", "debugger")
    # 久经考验：门槛高一些，且排除清单类仓库
    since = (now8() - dt.timedelta(days=540)).strftime("%Y-%m-%d")
    out, seen = [], set()
    queries = [
        "topic:developer-tools stars:>5000 pushed:>%s" % since,
        "topic:cli stars:>5000 pushed:>%s" % since,
        "topic:self-hosted stars:>5000 pushed:>%s" % since,
        "topic:devops stars:>4000 pushed:>%s" % since,
        "topic:automation stars:>5000 pushed:>%s" % since,
    ]
    for q in queries:
        try:
            url = ("https://api.github.com/search/repositories?q=%s&sort=stars&order=desc&per_page=50"
                   % requests.utils.quote(q, safe=""))
            r = requests.get(url, headers=gh_headers(), timeout=30)
            if r.status_code != 200:
                continue
            for it in (r.json().get("items") or []):
                repo = it.get("full_name") or ""
                if not repo or repo.lower() in seen or repo.lower() in exclude:
                    continue
                blob = ("%s %s %s" % (repo, it.get("description") or "",
                                      " ".join(it.get("topics") or []))).lower()
                if not any(k in blob for k in keep):
                    continue
                if "awesome" in repo.lower() or "awesome-list" in blob:
                    continue
                seen.add(repo.lower())
                out.append({
                    "repo": repo, "url": it.get("html_url") or ("https://github.com/" + repo),
                    "desc": clean_text(it.get("description") or "", 220),
                    "lang": it.get("language") or "", "stars": str(it.get("stargazers_count", "")),
                    "stars_today": "", "created": (it.get("created_at") or "")[:10],
                    "topics": it.get("topics") or [], "source": "实用精选",
                })
        except Exception as ex:
            log.warning("实用项目搜索失败 [%s]: %s", q, ex)
    out.sort(key=lambda x: _stars_of(x), reverse=True)
    return out


def fetch_fun_repos(cfg: dict, exclude=None):
    """趣味项目：好玩、有创意、非纯商业的项目。"""
    exclude = exclude or set()
    since = (now8() - dt.timedelta(days=365)).strftime("%Y-%m-%d")
    fun_kw = ("game", "toy", "playful", "generator", "pixel art", "music", "emoji",
              "meme", "visual", "story", "simulator", "fun", "creative", "animation",
              "art project", "demo", "retro", "drawing", "chiptune")
    out, seen = [], set()
    queries = [
        "topic:fun stars:>500 created:>%s" % since,
        "topic:game stars:>1500 created:>%s" % since,
        "topic:creative-coding stars:>800 created:>%s" % since,
        "topic:generative-art stars:>500 created:>%s" % since,
        "topic:awesome stars:>8000 created:>%s" % since,
    ]
    for q in queries:
        try:
            url = ("https://api.github.com/search/repositories?q=%s&sort=stars&order=desc&per_page=50"
                   % requests.utils.quote(q, safe=""))
            r = requests.get(url, headers=gh_headers(), timeout=30)
            if r.status_code != 200:
                continue
            for it in (r.json().get("items") or []):
                repo = it.get("full_name") or ""
                if not repo or repo.lower() in seen or repo.lower() in exclude:
                    continue
                blob = ("%s %s %s" % (repo, it.get("description") or "",
                                      " ".join(it.get("topics") or []))).lower()
                if not any(k in blob for k in fun_kw):
                    continue
                # 排除清单/技能集合/纯资源聚合
                if ("awesome" in repo.lower() or "skills" in repo.lower()
                        or "collection" in blob or "curated list" in blob
                        or "resources" in blob):
                    continue
                seen.add(repo.lower())
                out.append({
                    "repo": repo, "url": it.get("html_url") or ("https://github.com/" + repo),
                    "desc": clean_text(it.get("description") or "", 220),
                    "lang": it.get("language") or "", "stars": str(it.get("stargazers_count", "")),
                    "stars_today": "", "created": (it.get("created_at") or "")[:10],
                    "topics": it.get("topics") or [], "source": "趣味精选",
                })
        except Exception as ex:
            log.warning("趣味项目搜索失败 [%s]: %s", q, ex)
    out.sort(key=lambda x: _stars_of(x), reverse=True)
    return out


def _stars_of(x):
    try:
        return int(str(x.get("stars") or 0).replace(",", "") or 0)
    except Exception:
        return 0


def collect_skills(cfg: dict):
    """收集当日要推荐的 Codex Skill 项目。"""
    sk = cfg.get("skills") or {}
    if not sk.get("enabled", True):
        return []
    try:
        cands = fetch_skill_repos(cfg)
        log.info("Codex Skill 候选: %d 个", len(cands))
    except Exception as ex:
        log.warning("Skill 抓取失败: %s", ex)
        return []
    hist = load_repo_history()
    seen_before = recent_repos(hist, int((cfg.get("repos") or {}).get("history_days", 21)))
    cands = [c for c in cands if c["repo"].lower() not in seen_before]
    if cands:
        log.info("Skill 去重后剩余 %d 个候选", len(cands))
    top = cands[: int(sk.get("count", 4))]
    for r in top:
        try:
            r["readme"] = fetch_readme(r["repo"], int(sk.get("readme_chars", 2000)))
        except Exception:
            r["readme"] = ""
    log.info("为 %d 个 Skill 项目抓取了 README", sum(1 for r in top if r.get("readme")))
    return top


def filter_recently_created(repos, max_age_days: int):
    """GitHub Trending 里混着大量多年老仓库（榜单只代表今天涨星快）。

    「新项目」板块只保留近 max_age_days 天内新建的，老仓库直接剔除。
    """
    cutoff = (now8() - dt.timedelta(days=int(max_age_days or 7))).strftime("%Y-%m-%d")
    out = []
    for r in repos:
        created = str(r.get("created") or "")[:10]
        if not created:
            meta = fetch_repo_details(r["repo"])
            created = str((meta or {}).get("created") or "")[:10]
        if created and created >= cutoff:
            r["created"] = created
            out.append(r)
    if len(out) != len(repos):
        log.info("新项目过滤: 剔除 %d 个非近期新建的仓库（只留 %d 天内）",
                 len(repos) - len(out), max_age_days)
    return out


def collect_repos(cfg: dict, date = None, exclude=None):
    """按三类收集 GitHub 项目：新项目 / 实用项目 / 趣味项目（已做历史去重）。"""
    opt = cfg["options"]
    rcfg = cfg.get("repos") or {}
    exclude = set(x.lower() for x in (exclude or []))
    cands, seen = [], set()

    # ---- A. 新项目：当日 trending + 近期新建高星 ----
    new_list = []
    if date is None:
        try:
            trending = fetch_trending(cfg["github"].get("trending_since", "daily"))
            log.info("GitHub Trending: %d 个候选", len(trending))
            new_list.extend(filter_recently_created(trending, int(cfg["github"].get("search_days", 7))))
        except Exception as ex:
            log.warning("GitHub Trending 抓取失败: %s", ex)
        try:
            extra = fetch_search_repos(cfg)
            log.info("GitHub 新仓库搜索: %d 个候选", len(extra))
        except Exception as ex:
            extra = []
            log.warning("GitHub 新仓库搜索失败: %s", ex)
    else:
        try:
            extra = fetch_search_repos(cfg, date_from=date - dt.timedelta(days=7), date_to=date)
            log.info("GitHub 补发搜索(%s): %d 个候选", date, len(extra))
        except Exception as ex:
            extra = []
            log.warning("GitHub 补发搜索失败: %s", ex)

    for r in new_list:
        seen.add(r["repo"].lower())
    for r in extra:
        k = r["repo"].lower()
        if k not in seen and r["repo"]:
            seen.add(k)
            new_list.append(r)
    # 新项目去重（历史 + 本次）
    deduped_new = []
    for r in new_list:
        k = r["repo"].lower()
        if k in exclude:
            continue
        exclude.add(k)
        deduped_new.append(r)
    if len(deduped_new) != len(new_list):
        log.info("新项目去重: 过滤掉 %d 个近期已推荐过的仓库", len(new_list) - len(deduped_new))
    new_pick = deduped_new[: int(rcfg.get("new_count", opt.get("repos_for_llm", 6)))]

    # ---- B. 实用项目 ----
    useful_pick = []
    try:
        useful_pool = fetch_useful_repos(cfg, exclude=exclude)
        for r in useful_pool:
            k = r["repo"].lower()
            if k in exclude:
                continue
            exclude.add(k)
            useful_pick.append(r)
            if len(useful_pick) >= int(rcfg.get("useful_count", 2)):
                break
        log.info("实用项目: 选中 %d 个", len(useful_pick))
    except Exception as ex:
        log.warning("实用项目收集失败: %s", ex)

    # ---- C. 趣味项目 ----
    fun_pick = []
    try:
        fun_pool = fetch_fun_repos(cfg, exclude=exclude)
        for r in fun_pool:
            k = r["repo"].lower()
            if k in exclude:
                continue
            exclude.add(k)
            fun_pick.append(r)
            if len(fun_pick) >= int(rcfg.get("fun_count", 2)):
                break
        log.info("趣味项目: 选中 %d 个", len(fun_pick))
    except Exception as ex:
        log.warning("趣味项目收集失败: %s", ex)

    for group in (new_pick, useful_pick, fun_pick):
        for r in group:
            try:
                r["readme"] = fetch_readme(r["repo"], opt.get("readme_chars", 3000))
            except Exception:
                r["readme"] = ""
    total = len(new_pick) + len(useful_pick) + len(fun_pick)
    log.info("为 %d 个仓库抓取了 README（新 %d / 实用 %d / 趣味 %d）", total,
             len(new_pick), len(useful_pick), len(fun_pick))
    return {"new": new_pick, "useful": useful_pick, "fun": fun_pick}


# ---------------------------------------------------------------- AI 总结(JSON)

def build_prompt(date_str: str, news, repo_groups, is_catchup: bool, skills=None) -> str:
    L = []
    L.append("你是资深 AI 行业分析师兼开源布道者，为一位中文读者撰写每日《AI + GitHub 日报》。")
    L.append("请严格基于下方素材写作：不得编造事实、数字或链接；素材不足时宁缺毋滥。")
    if is_catchup:
        L.append("注意：这是为 " + date_str + " 补发的日报（当天因故未发）。")
    L.append("")
    L.append("输出必须是一个合法的 JSON 对象（RFC 8259，UTF-8，不要 markdown 代码块，不要任何注释或多余文字），结构如下：")
    L.append('{"news":[{"title":"一句话标题","summary":"2-3句中文说明","url":"原文链接"}],')
    L.append(' "repos_new":[{"repo":"owner/name","rows":[["一句话定位","..."],["核心功能","3-4句"],["技术亮点 / 创新点","1-2句"],["上手方式","按README简述"],["适用场景","适合谁"],["点评","1-2句"]]}],')
    L.append(' "repos_useful":[{同上结构}],')
    L.append(' "repos_fun":[{同上结构}],')
    L.append(' "skills":[{"repo":"owner/name","rows":[["一句话定位","..."],["能做什么","2-3句，结合 README 说明这个 Skill 的实际能力"],["怎么用","安装/使用方式，如 npx/npm/git clone/放进 skills 目录等，README 没写就写「见仓库说明」"],["亮点","1-2句，为什么值得装"],["适合谁","面向哪些使用者或场景"]]}],')
    L.append(' "pick":"今日特别推荐：从今天内容挑1个做一句话推荐"}')
    L.append("")
    L.append("要求：news 选 6-8 条最重要(模型发布、产品更新、重要研究/开源、行业大事优先)；")
    L.append("GitHub 项目分三组，务必严格按素材分组输出，且【绝不允许出现最近推荐过的仓库】：")
    L.append("- repos_new：从 new 素材里挑最多 %d 个；" % len((repo_groups or {}).get("new") or []))
    L.append("- repos_useful：从 useful 素材里挑最多 %d 个；" % len((repo_groups or {}).get("useful") or []))
    L.append("- repos_fun：从 fun 素材里挑最多 %d 个；" % len((repo_groups or {}).get("fun") or []))
    L.append("如果某一组素材为空，就输出空数组 []，不要用其他组的项目填补。")
    if skills:
        L.append("skills 选 3-5 个最值得装的 Codex Skill 项目(优先实用性强、说明清晰、近期活跃)，每个项目的 rows 标签固定为上面 skills 里的 5 个。")
    L.append("所有文字用简体中文；repo 字段必须来自素材，不得编造；repos 与 skills 的 rows 标签各自固定为上面列出的那几项。")
    if not news:
        L.append("如果【AI 新闻素材】为空，news 数组输出空数组 []。")
    L.append("")
    L.append("===== 素材开始 =====")
    L.append("【AI 新闻素材】")
    for i, n in enumerate(news, 1):
        L.append("%d. [%s][%s] %s\n   链接: %s\n   摘要: %s" %
                 (i, n["source"], n["date"] or "时间未知", n["title"], n["link"], n["summary"]))
    L.append("")
    groups = repo_groups or {}
    for gkey, glabel in (("new", "新项目 new"), ("useful", "实用项目 useful"), ("fun", "趣味项目 fun")):
        L.append("【%s】" % glabel)
        for r in (groups.get(gkey) or []):
            L.append("### %s" % r["repo"])
            L.append("- 链接: %s" % r["url"])
            L.append("- 来源: %s | 语言: %s | 总星标: %s | 今日/本周新增: %s | 创建时间: %s" %
                     (r.get("source", ""), r.get("lang") or "未知", r.get("stars") or "未知",
                      r.get("stars_today") or "无数据", r.get("created") or "未知"))
            if r.get("desc"):
                L.append("- 官方简介: %s" % r["desc"])
            if r.get("topics"):
                L.append("- 主题标签: %s" % ", ".join(r["topics"][:8]))
            if r.get("readme"):
                L.append("- README 内容摘要:")
                L.append(r["readme"])
            L.append("")
        L.append("")
    if skills:
        L.append("【Codex Skill 素材】")
        for r in skills:
            L.append("### %s" % r["repo"])
            L.append("- 链接: %s" % r["url"])
            L.append("- 语言: %s | 总星标: %s | 创建时间: %s | 标签: %s" %
                     (r.get("lang") or "未知", r.get("stars") or "未知", r.get("created") or "未知",
                      ", ".join((r.get("topics") or [])[:6])))
            if r.get("desc"):
                L.append("- 官方简介: %s" % r["desc"])
            if r.get("readme"):
                L.append("- README 内容摘要:")
                L.append(r["readme"])
            L.append("")
    L.append("===== 素材结束 =====")
    L.append("")
    L.append("现在直接输出 JSON 对象本身。")
    return "\n".join(L)


def safe_json(resp):
    """稳健解析 API 响应：强制按 UTF-8 解码，避免 charset 缺失时被误判为 Latin-1。

    实测：当模型返回较长内容时，服务端会以 text/event-stream 且不带 charset 返回，
    requests 会把 r.encoding 判成 ISO-8859-1，导致中文全部变成乱码（åæéç）。
    """
    raw = resp.content or b""
    if raw:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", "replace")
        try:
            return json.loads(text)
        except Exception:
            pass
        # 兜底：SSE 流式格式（data: {...} 逐行）
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload and payload != "[DONE]":
                    try:
                        return json.loads(payload)
                    except Exception:
                        continue
    try:
        return resp.json()
    except Exception as ex:
        raise RuntimeError("API 响应解析失败: %s" % ex)

def looks_mojibake(text: str) -> bool:
    """检测 UTF-8 被误按 Latin-1 解码产生的乱码。"""
    if not text:
        return False
    bad = sum(text.count(c) for c in "åæéçèÃ¢ÅÆÉÇÈ")
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    if bad >= 20 and bad > cjk:
        return True
    if bad >= 8 and cjk == 0:
        return True
    return False


def llm_call_raw(cfg: dict, prompt: str) -> str:
    llm = cfg["llm"]
    base = (llm.get("base_url") or "").rstrip("/")
    token = llm.get("bearer_token") or ""
    model = llm.get("model") or ""
    if not (base and token and model):
        raise RuntimeError("LLM 配置不完整（base_url/token/model 缺失）")
    url = base + "/responses"
    payload = {"model": model, "input": prompt,
               "max_output_tokens": int(llm.get("max_output_tokens", 6000))}
    headers = {"Authorization": "Bearer %s" % token, "Content-Type": "application/json"}
    timeout = int(llm.get("timeout_seconds", 420))
    r = requests.post(url, json=payload, headers=headers, timeout=timeout)
    if r.status_code >= 400 and "max_output_tokens" in r.text:
        payload.pop("max_output_tokens", None)
        r = requests.post(url, json=payload, headers=headers, timeout=timeout)
    r.raise_for_status()
    data = safe_json(r)
    parts = []
    for item in data.get("output") or []:
        if item.get("type") == "message":
            for c in item.get("content") or []:
                if c.get("type") in ("output_text", "text") and c.get("text"):
                    parts.append(c["text"])
    text = "\n".join(parts).strip()
    if not text and isinstance(data.get("output_text"), str):
        text = data["output_text"].strip()
    if not text:
        raise RuntimeError("LLM 返回内容为空")
    if looks_mojibake(text):
        raise RuntimeError("检测到乱码（疑似编码被误判），将重试")
    return text


def parse_json_lenient(text: str):
    t = (text or "").strip()
    t = re.sub(r"^\x60\x60\x60(?:json)?\s*", "", t)
    t = re.sub(r"\s*\x60\x60\x60$", "", t)
    i = t.find("{")
    if i < 0:
        return None
    frag = t[i:]
    j = frag.rfind("}")
    cands = []
    if j > 0:
        cands.append(frag[:j + 1])
    cands.append(frag)
    # 尝试补齐被截断的 JSON（模型输出超长时常见）
    for c in list(cands):
        for close in ("", "}", "]}", "\"]}", "}]}", "\"]}]} "):
            cands.append(c + close)
    for candidate in cands:
        fixed = re.sub(r",\s*([}\]])", r"\1", candidate)
        try:
            return json.loads(fixed)
        except Exception:
            continue
    return None


def summarize(cfg: dict, date, news, repo_groups, use_llm: bool, is_catchup: bool, skills=None):
    date_str = date.strftime("%Y-%m-%d")
    if use_llm and cfg["llm"].get("enabled", True):
        for attempt in (1, 2):
            try:
                log.info("调用 AI 生成日报（模型: %s，第 %d 次）…", cfg["llm"].get("model") or "auto", attempt)
                prompt = build_prompt(date_str, news, repo_groups, is_catchup, skills)
                if attempt == 2:
                    prompt += "\n\n【重要】你上一次输出不是合法 JSON。这次必须只输出一个合法 JSON 对象，以 { 开头、以 } 结尾。"
                text = llm_call_raw(cfg, prompt)
                data = parse_json_lenient(text)
                if data is None and looks_mojibake(text):
                    # 兜底：把误判为 Latin-1 的文本还原回 UTF-8
                    try:
                        fixed = text.encode("latin-1", "ignore").decode("utf-8", "ignore")
                        data = parse_json_lenient(fixed)
                        if data:
                            log.info("已自动修复编码错乱的内容")
                    except Exception:
                        pass
                if data and (data.get("news") is not None or data.get("repos_new") is not None
                             or data.get("repos_useful") is not None or data.get("repos_fun") is not None):
                    log.info("AI 日报生成成功（news=%d, 新=%d, 实用=%d, 趣味=%d, skill=%d）",
                             len(data.get("news") or []), len(data.get("repos_new") or []),
                             len(data.get("repos_useful") or []), len(data.get("repos_fun") or []),
                             len(data.get("skills") or []))
                    return normalize_data(data, news, repo_groups, skills), False
                log.warning("第 %d 次 JSON 解析失败，重试…", attempt)
            except Exception as ex:
                log.error("AI 生成失败(第 %d 次): %s", attempt, ex)
    log.warning("使用模板版日报（未调用 AI 或失败）")
    return fallback_data(news, repo_groups, skills), True


def normalize_data(data: dict, news, repo_groups, skills=None):
    by_link = {}
    for n in news:
        by_link[n["link"]] = n
    out_news = []
    for n in (data.get("news") or []):
        if not isinstance(n, dict):
            continue
        url = (n.get("url") or "").strip()
        title = clean_text(n.get("title") or "", 160)
        if not title:
            continue
        src = by_link.get(url) or {}
        out_news.append({
            "title": title,
            "summary": clean_text(n.get("summary") or "", 500),
            "url": url,
            "source": src.get("source") or "",
            "date": src.get("date") or "",
            "img": src.get("img") or "",
        })

    groups = repo_groups or {}
    by_repo = {}
    for g in (groups.get("new") or [], groups.get("useful") or [], groups.get("fun") or []):
        for r in g:
            by_repo[r["repo"].lower()] = r

    def _build(items):
        parsed = []
        for r in (items or []):
            if not isinstance(r, dict):
                continue
            repo = (r.get("repo") or "").strip()
            if not repo:
                continue
            src = by_repo.get(repo.lower()) or {}
            rows = []
            for row in (r.get("rows") or []):
                if isinstance(row, (list, tuple)) and len(row) >= 2:
                    lab = clean_text(str(row[0]), 40)
                    txt = clean_text(str(row[1]), 700)
                    if lab and txt:
                        rows.append([lab, txt])
                elif isinstance(row, dict):
                    for k, v in row.items():
                        rows.append([clean_text(str(k), 40), clean_text(str(v), 700)])
            meta_bits = []
            if src.get("stars"):
                meta_bits.append("★" + str(src["stars"]))
            if src.get("lang"):
                meta_bits.append(src["lang"])
            if src.get("stars_today"):
                meta_bits.append("今日/本周 +" + str(src["stars_today"]))
            if src.get("created"):
                meta_bits.append("创建于 " + src["created"])
            if src.get("source") and not src.get("stars_today"):
                meta_bits.append(src["source"])
            meta = (r.get("meta") or "").strip() or " · ".join(meta_bits)
            parsed.append({
                "repo": repo,
                "url": "https://github.com/" + repo,
                "meta": clean_text(meta, 160),
                "rows": rows,
                "img": ("https://opengraph.githubassets.com/1/" + repo) if src else "",
            })
        return parsed

    out_new = _build(data.get("repos_new"))
    out_useful = _build(data.get("repos_useful"))
    out_fun = _build(data.get("repos_fun"))

    out_skills = []
    by_skill = {}
    for s in (skills or []):
        by_skill[s["repo"].lower()] = s
    for r in (data.get("skills") or []):
        if not isinstance(r, dict):
            continue
        repo = (r.get("repo") or "").strip()
        if not repo:
            continue
        s_src = by_skill.get(repo.lower()) or {}
        rows = []
        for row in (r.get("rows") or []):
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                lab = clean_text(str(row[0]), 40)
                txt = clean_text(str(row[1]), 700)
                if lab and txt:
                    rows.append([lab, txt])
            elif isinstance(row, dict):
                for k, v in row.items():
                    rows.append([clean_text(str(k), 40), clean_text(str(v), 700)])
        meta_bits = []
        if s_src.get("stars"):
            meta_bits.append("★" + str(s_src["stars"]))
        if s_src.get("lang"):
            meta_bits.append(s_src["lang"])
        if s_src.get("created"):
            meta_bits.append("创建于 " + s_src["created"])
        if s_src.get("topics"):
            meta_bits.append(" ".join("#" + t for t in s_src["topics"][:3]))
        meta = (r.get("meta") or "").strip() or " · ".join(meta_bits)
        out_skills.append({
            "repo": repo,
            "url": "https://github.com/" + repo,
            "meta": clean_text(meta, 180),
            "rows": rows,
            "img": ("https://opengraph.githubassets.com/1/" + repo) if s_src else "",
        })

    pick = clean_text(data.get("pick") or "", 400)
    fb = fallback_data(news, repo_groups, skills)
    if not out_new:
        out_new = fb.get("new") or []
    if not out_useful:
        out_useful = fb.get("useful") or []
    if not out_fun:
        out_fun = fb.get("fun") or []
    if not out_news and news:
        out_news = fb["news"]
    if not out_skills and skills:
        out_skills = fb.get("skills") or []
    return {"news": out_news, "new": out_new, "useful": out_useful, "fun": out_fun,
            "skills": out_skills, "pick": pick}


def fallback_data(news, repo_groups, skills=None):
    out_news = []
    for n in news[:8]:
        out_news.append({
            "title": n["title"], "summary": n["summary"][:220], "url": n["link"],
            "source": n["source"], "date": n["date"], "img": n.get("img") or "",
        })

    def _rows(r):
        rows = [["一句话定位", r.get("desc") or "见仓库说明"]]
        rd = (r.get("readme") or "").strip()
        if rd:
            rows.append(["核心功能", clean_text(rd, 300)])
        if r.get("topics"):
            rows.append(["技术亮点 / 创新点", "、".join(r["topics"][:8])])
        rows.append(["上手方式", "见 README"])
        rows.append(["适用场景", "开发者 / 研究人员"])
        rows.append(["点评", "本期精选项目，值得关注。"])
        return rows

    def _mk(r):
        meta_bits = []
        if r.get("stars"):
            meta_bits.append("★" + str(r["stars"]))
        if r.get("lang"):
            meta_bits.append(r["lang"])
        if r.get("stars_today"):
            meta_bits.append("今日/本周 +" + str(r["stars_today"]))
        if r.get("created"):
            meta_bits.append("创建于 " + r["created"])
        return {
            "repo": r["repo"], "url": r["url"], "meta": " · ".join(meta_bits),
            "rows": _rows(r),
            "img": ("https://opengraph.githubassets.com/1/" + r["repo"]) if r.get("repo") else "",
        }

    groups = repo_groups or {}
    out_new = [_mk(r) for r in (groups.get("new") or [])]
    out_useful = [_mk(r) for r in (groups.get("useful") or [])]
    out_fun = [_mk(r) for r in (groups.get("fun") or [])]

    out_skills = []
    for r in (skills or [])[:5]:
        rows = [["一句话定位", r.get("desc") or "见仓库说明"]]
        rd = (r.get("readme") or "").strip()
        if rd:
            rows.append(["能做什么", clean_text(rd, 300)])
        rows.append(["怎么用", "见 README"])
        rows.append(["亮点", "近期活跃的 Skill 项目"])
        rows.append(["适合谁", "使用 Codex / AI 编码代理的用户"])
        meta_bits = []
        if r.get("stars"):
            meta_bits.append("★" + str(r["stars"]))
        if r.get("lang"):
            meta_bits.append(r["lang"])
        if r.get("created"):
            meta_bits.append("创建于 " + r["created"])
        out_skills.append({
            "repo": r["repo"], "url": r["url"], "meta": " · ".join(meta_bits),
            "rows": rows,
            "img": ("https://opengraph.githubassets.com/1/" + r["repo"]) if r.get("repo") else "",
        })
    return {"news": out_news, "new": out_new, "useful": out_useful, "fun": out_fun,
            "skills": out_skills, "pick": ""}


# ---------------------------------------------------------------- 渲染

def esc(s) -> str:
    return html_mod.escape(str(s or ""), quote=True)


def render_markdown(data, date_str: str, is_catchup: bool, news_only: bool = False) -> str:
    L = ["# AI 日报 · %s%s" % (date_str, "（补发）" if is_catchup else ""), ""]
    L.append("## 一、AI 要闻")
    news = data.get("news") or []
    if news:
        for i, n in enumerate(news, 1):
            L.append("%d. **%s** —— %s\n   原文链接：%s" % (i, n["title"], n["summary"], n["url"]))
    else:
        L.append("（当日新闻源未保留存档）")
    if not news_only:
        def _block(title, items):
            if not items:
                return
            L.append("")
            L.append("## %s" % title)
            for i, r in enumerate(items, 1):
                L.append("### %d. %s（%s）" % (i, r["repo"], r.get("meta") or ""))
                for lab, txt in (r.get("rows") or []):
                    L.append("**%s：** %s" % (lab, txt))
                L.append("项目链接：%s" % r["url"])
                L.append("")
        _block("二、GitHub 新项目", data.get("new"))
        _block("三、GitHub 实用项目", data.get("useful"))
        _block("四、GitHub 趣味项目", data.get("fun"))
        _block("五、Codex Skill 精选", data.get("skills"))
    pick = data.get("pick") or ""
    if pick and not news_only:
        L.append("")
        L.append("## 今日特别推荐")
        L.append(pick)
    return "\n".join(L)


def render_html(data, date_str: str, is_catchup: bool, news_only: bool = False) -> str:
    news = data.get("news") or []
    new_r = data.get("new") or []
    useful_r = data.get("useful") or []
    fun_r = data.get("fun") or []
    skills = data.get("skills") or []
    pick = (data.get("pick") or "").strip()
    total_repos = len(new_r) + len(useful_r) + len(fun_r)
    P = []
    P.append("<div style='margin:0 auto;padding:14px 12px 20px;background:#eef1f6;max-width:640px;" + FONT + "'>")
    tag = "<span style='display:inline-block;font-size:11px;background:rgba(255,255,255,.22);padding:2px 8px;border-radius:20px;margin-left:6px;vertical-align:1px;'>补发</span>" if is_catchup else ""
    P.append("<div style='background:linear-gradient(135deg,#6366f1 0%,#8b5cf6 55%,#a855f7 100%);border-radius:16px;padding:20px 18px;color:#ffffff;'>")
    P.append("<div style='font-size:24px;font-weight:800;letter-spacing:1px;'>📮 AI 日报" + tag + "</div>")
    if news_only:
        P.append("<div style='font-size:13px;opacity:.94;margin-top:8px;'>" + esc(date_str) + " · AI 要闻精选</div>")
        P.append("<div style='font-size:12px;opacity:.82;margin-top:6px;'>📰 " + str(len(news)) + " 条要闻</div>")
    else:
        P.append("<div style='font-size:13px;opacity:.94;margin-top:8px;'>" + esc(date_str) + " · AI 要闻 + GitHub 精选</div>")
        _extra = (" &nbsp;·&nbsp; 🧩 " + str(len(skills)) + " 个 Skill") if skills else ""
        P.append("<div style='font-size:12px;opacity:.82;margin-top:6px;'>📰 " + str(len(news)) + " 条要闻 &nbsp;·&nbsp; 🚀 " + str(total_repos) + " 个项目" + _extra + "</div>")
    P.append("</div>")

    # AI 要闻
    P.append("<div style='background:#ffffff;border-radius:14px;padding:4px 14px 10px;margin-top:14px;box-shadow:0 1px 3px rgba(16,24,40,.06);'>")
    P.append("<div style='font-size:17px;font-weight:800;color:#1f2329;padding:14px 0 4px;'>📰 AI 要闻</div>")
    if news:
        for i, n in enumerate(news, 1):
            P.append("<div style='padding:12px 0;border-bottom:1px dashed #eceff4;'>")
            P.append("<div style='font-size:15px;font-weight:700;color:#1f2329;line-height:1.55;'>" + str(i) + ". " + esc(n["title"]) + "</div>")
            if n.get("summary"):
                P.append("<div style='font-size:13.5px;color:#5b6470;line-height:1.8;margin-top:6px;'>" + esc(n["summary"]) + "</div>")
            if n.get("img"):
                P.append("<img src='" + esc(n["img"]) + "' style='width:100%;border-radius:10px;margin-top:9px;display:block;' />")
            src_label = (esc(n.get("source")) + " · ") if n.get("source") else ""
            P.append("<div style='margin-top:7px;'><a href='" + esc(n["url"]) + "' style='font-size:12px;color:#6d4aff;text-decoration:none;'>🔗 " + src_label + "阅读原文</a></div>")
            P.append("</div>")
    else:
        P.append("<div style='font-size:13.5px;color:#8a919c;line-height:1.8;padding:10px 0 12px;'>📌 当日新闻源无存档。</div>")
    P.append("</div>")

    if not news_only:
        def _repo_card(r, i, theme):
            bg, border, accent = theme
            P.append("<div style='background:" + bg + ";border:1px solid " + border + ";border-radius:12px;padding:13px 12px;margin-top:12px;'>")
            P.append("<div style='font-size:15.5px;font-weight:800;color:#1f2329;'>" + str(i) + ". " + esc(r["repo"]) + "</div>")
            if r.get("meta"):
                P.append("<div style='font-size:12px;color:#8a919c;margin-top:5px;'>" + esc(r["meta"]) + "</div>")
            if r.get("img"):
                P.append("<img src='" + esc(r["img"]) + "' style='width:100%;border-radius:10px;margin-top:9px;display:block;border:1px solid " + border + ";' />")
            for lab, txt in (r.get("rows") or []):
                P.append("<div style='font-size:13.5px;color:#3f4753;line-height:1.8;margin-top:7px;'><b style='color:" + accent + ";'>" + esc(lab) + "</b>：" + esc(txt) + "</div>")
            P.append("<div style='margin-top:9px;'><a href='" + esc(r["url"]) + "' style='font-size:12px;color:#6d4aff;text-decoration:none;'>🔗 项目地址</a></div>")
            P.append("</div>")

        def _section(num, icon, title, subtitle, items, theme):
            if not items:
                return
            P.append("<div style='background:#ffffff;border-radius:14px;padding:4px 14px 12px;margin-top:14px;box-shadow:0 1px 3px rgba(16,24,40,.06);'>")
            P.append("<div style='font-size:17px;font-weight:800;color:#1f2329;padding:14px 0 2px;'>" + icon + " " + title + "</div>")
            if subtitle:
                P.append("<div style='font-size:12px;color:#8a919c;line-height:1.7;margin-bottom:4px;'>" + subtitle + "</div>")
            for i, r in enumerate(items, 1):
                _repo_card(r, i, theme)
            P.append("</div>")

        _section("二", "🚀", "GitHub 新项目", "近期新建、涨星最快的项目", new_r, ("#fafbfd", "#eef0f4", "#5b4bdb"))
        _section("三", "🛠️", "GitHub 实用项目", "久经考验、真正好用的工具", useful_r, ("#f7fbf8", "#e3f0e7", "#0f7b4a"))
        _section("四", "🎲", "GitHub 趣味项目", "好玩、有创意、不无聊", fun_r, ("#fffaf3", "#f6e8d5", "#b45309"))
        _section("五", "🧩", "Codex Skill 精选", "给 Codex / AI 编码代理加装的新技能", skills, ("#f6f7ff", "#e4e7fb", "#4f46e5"))

        if pick:
            P.append("<div style='background:#fffbeb;border:1px solid #fde68a;border-left:4px solid #f59e0b;border-radius:12px;padding:13px 14px;margin-top:14px;'>")
            P.append("<div style='font-size:14px;font-weight:800;color:#92400e;'>🌟 今日特别推荐</div>")
            P.append("<div style='font-size:13.5px;color:#57534e;line-height:1.8;margin-top:6px;'>" + esc(pick) + "</div>")
            P.append("</div>")
    P.append("<div style='text-align:center;font-size:11.5px;color:#9aa1ac;margin-top:16px;'>由 Codex 自动生成 · 每日 7:00 WxPusher 推送</div>")
    P.append("</div>")
    return "".join(P)


def attach_images(cfg, data, date, today, note_older=False):
    imgs = cfg.get("images") or {}
    if imgs.get("news_og", True) and not note_older:
        budget_end = time.time() + 45
        for n in (data.get("news") or [])[:8]:
            if n.get("img"):
                continue
            if time.time() > budget_end:
                log.info("新闻配图抓取超时预算，跳过剩余")
                break
            img = fetch_og_image(n.get("url") or "")
            if img:
                n["img"] = img
                log.info("新闻配图: %s -> %s", (n.get("title") or "")[:30], img[:80])
    if not imgs.get("repo_cards", True):
        for key in ("new", "useful", "fun", "skills"):
            for r in (data.get(key) or []):
                r["img"] = ""
    return data


def save_outputs(md: str, html: str, date_str: str):
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    md_path = os.path.join(OUTPUT_DIR, date_str + ".md")
    html_path = os.path.join(OUTPUT_DIR, date_str + ".html")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md)
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html)
    with open(os.path.join(OUTPUT_DIR, "latest.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(OUTPUT_DIR, "latest.html"), "w", encoding="utf-8") as f:
        f.write(html)
    log.info("已保存: %s", html_path)
    return md_path, html_path


# ---------------------------------------------------------------- WxPusher

WXPUSHER_API = "https://wxpusher.zjiecode.com"


def fetch_wxpusher_uids(app_token: str):
    """获取所有订阅者 UID（不含已拉黑/退订的用户）。"""
    uids = []
    page = 1
    while page <= 5:
        try:
            r = requests.get(WXPUSHER_API + "/api/fun/wxuser/v2",
                             params={"appToken": app_token, "page": page, "pageSize": 100,
                                     "isBlock": "false"},
                             timeout=30)
            j = safe_json(r)
        except Exception as ex:
            log.warning("查询 WxPusher 用户列表失败: %s", ex)
            return uids
        if j.get("code") != 1000:
            log.warning("查询 WxPusher 用户列表返回: %s", j.get("msg") or j)
            return uids
        data = j.get("data") or {}
        records = data.get("records") or []
        uids.extend([rec.get("uid") for rec in records if rec.get("uid")])
        total = int(data.get("total") or 0)
        if not records or len(uids) >= total:
            break
        page += 1
    if uids:
        log.info("当前订阅者 %d 人", len(uids))
    return uids


def push_wxpusher(c, title, md, html, md_lite=None, html_lite=None):
    """分级推送：授权 UID 收完整版；其他订阅者只收「AI 要闻」精简版。"""
    app_token = (c.get("app_token") or "").strip()
    if not app_token:
        raise RuntimeError("未填写 WxPusher app_token（config.json -> channels.wxpusher.app_token）")
    mode = (c.get("mode") or "").strip().lower()
    uids = [u for u in (c.get("uids") or []) if u]
    topic_ids = []
    for t in (c.get("topic_ids") or []):
        try:
            topic_ids.append(int(t))
        except Exception:
            log.warning("忽略无效 topic_id: %s", t)
    if mode == "auto" or (not uids and not topic_ids):
        uids = fetch_wxpusher_uids(app_token)
        if uids:
            log.info("自动获取到 %d 个订阅用户", len(uids))
    if not uids and not topic_ids:
        raise RuntimeError("未找到 WxPusher 接收者：可先用微信扫码关注你的应用，"
                           "或在后台创建主题(Topic)并填写 topic_ids"
                           "（后台 https://wxpusher.zjiecode.com/admin/）")
    # ---- 内容分级 ----
    auto_full = c.get("auto_full")
    if auto_full is None:
        auto_full = True
    gh_uids = [u for u in (c.get("github_uids") or []) if u]
    if auto_full:
        # 扫码订阅即收完整版：所有订阅者都进完整版名单
        gh_uids = list(uids)
    topic_full = bool(c.get("topic_full"))
    full_uids = [u for u in uids if u in gh_uids]
    lite_uids = [u for u in uids if u not in gh_uids]
    lite_html = html_lite if html_lite else html
    lite_md = md_lite if md_lite else md
    if gh_uids:
        log.info("内容分级：完整版 %d 人（含 GitHub），要闻版 %d 人", len(full_uids), len(lite_uids))
    title_lite = title.replace("AI要闻+GitHub新项目", "AI要闻精选").replace("+Codex Skill", "")

    def _send(target_uids, target_topic_ids, body_html, body_md, label, send_title=None):
        payload = {
            "appToken": app_token,
            "content": body_html if (body_html and len(body_html.encode("utf-8")) <= 60000) else clip(body_md, 45000),
            "contentType": 2,
            "summary": (send_title or title)[:100],
            "verifyPayType": 0,
        }
        if target_uids:
            payload["uids"] = target_uids
        if target_topic_ids:
            payload["topicIds"] = target_topic_ids
        r = requests.post(WXPUSHER_API + "/api/send/message", json=payload, timeout=60)
        j = safe_json(r)
        if j.get("code") != 1000:
            raise RuntimeError("WxPusher 返回: %s" % (j.get("msg") or j))
        for rec in (j.get("data") or []):
            if rec.get("code") not in (1000, None):
                log.warning("WxPusher 单条发送异常: %s", rec)
        log.info("WxPusher 已发送[%s]: %s (uids=%d, topics=%d)", label, title,
                 len(target_uids), len(target_topic_ids))

    if not gh_uids:
        # 尚未授权任何人：全部收「要闻版」
        _send(uids, topic_ids, lite_html, lite_md, "要闻版", send_title=title_lite)
        return
    # 已授权：白名单收完整版；其他订阅者收要闻版
    if full_uids:
        _send(full_uids, [], html, md, "完整版")
    if lite_uids:
        _send(lite_uids, [], lite_html, lite_md, "要闻版", send_title=title_lite)
    if topic_ids:
        if topic_full:
            _send([], topic_ids, html, md, "主题/完整版")
        else:
            _send([], topic_ids, lite_html, lite_md, "主题/要闻版", send_title=title_lite)


PUSHERS = {"wxpusher": push_wxpusher}


def ai_push_guarded(cfg: dict, title: str, md: str, html: str, md_lite=None, html_lite=None, day=None, force=False):
    """Single guarded exit for every AI-digest push.

    It is deliberately used by the normal run, retry run and the Chinese
    fallback notice. If a day already has any delivered edition, a second
    edition is skipped instead of being sent.
    """
    day = day or now8().date().isoformat()
    if not force and day_already_delivered(day, window_seconds=36 * 3600):
        log.warning("AI 日报 %s 当天已有送达记录，拦截重复推送：%s", day, title)
        return [("wxpusher", True, "duplicate-day-skipped")]
    fingerprint = hashlib.sha256((title + "\n" + html).encode("utf-8")).hexdigest()
    if not force and not delivery_guard_begin(title, fingerprint, day, window_seconds=36 * 3600):
        return [("wxpusher", True, "delivery-guard-skipped")]
    results = push_all(cfg, title, md, html, md_lite=md_lite, html_lite=html_lite)
    if results and all(r[1] for r in results):
        delivery_guard_finish(fingerprint, day, "ai-digest")
    return results


def push_all(cfg: dict, title: str, md: str, html: str, md_lite=None, html_lite=None):
    results = []
    for name, fn in PUSHERS.items():
        c = cfg["channels"].get(name) or {}
        if not c.get("enabled"):
            continue
        try:
            if name == "wxpusher":
                fn(c, title, md, html, md_lite=md_lite, html_lite=html_lite)
            else:
                fn(c, title, md, html)
            results.append((name, True, "ok"))
            log.info("推送 %s: 成功", name)
        except Exception as ex:
            results.append((name, False, str(ex)))
            log.error("推送 %s: 失败 %s", name, ex)
    if not results:
        log.warning("没有启用任何推送渠道")
    return results


# ---------------------------------------------------------------- 单日生成


RETRY_QUEUE_PATH = os.path.join(BASE_DIR, "ai_retry_queue.json")


def load_retry_queue():
    if os.path.isfile(RETRY_QUEUE_PATH):
        try:
            return json.load(open(RETRY_QUEUE_PATH, encoding="utf-8")) or {}
        except Exception:
            pass
    return {}


def save_retry_queue(q):
    try:
        json.dump(q, open(RETRY_QUEUE_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    except Exception as ex:
        log.warning("重试队列保存失败: %s", ex)


def mark_retry(date_str, title, attempt, reason=""):
    """把 AI 失败的日报加入重试队列：首次 30 分钟，之后 60 分钟，最多 3 次。"""
    q = load_retry_queue()
    item = q.get(date_str) or {}
    item["title"] = title
    item["attempts"] = int(item.get("attempts") or 0) + 1
    item["last_reason"] = str(reason)[:200]
    delay = 1800 if item["attempts"] <= 1 else 3600
    item["next_at"] = int(time.time()) + delay
    item["interval"] = delay
    q[date_str] = item
    save_retry_queue(q)
    log.info("已加入重试队列: %s（第 %d 次失败，%d 分钟后重试）",
             date_str, item["attempts"], delay // 60)


def clear_retry(date_str):
    q = load_retry_queue()
    if date_str in q:
        q.pop(date_str, None)
        save_retry_queue(q)



def render_cn_fallback(date_str):
    """AI 多次重试仍失败时，发给订阅者的中文提示（不发英文模板）。"""
    title = "AI日报 %s｜今日暂缓" % date_str[5:]
    md = "# AI 日报 · %s\n\n很抱歉，今日的 AI 日报因内容生成服务临时异常，暂时无法出刊。\n\n系统会继续自动重试，恢复后会尽快补发完整日报。感谢理解。\n\n—— Codex 自动日报" % date_str
    parts = []
    parts.append("<div style='margin:0 auto;padding:24px 18px;max-width:560px;" + FONT + "'>")
    parts.append("<div style='background:linear-gradient(135deg,#6366f1,#a855f7);border-radius:14px;padding:22px;color:#fff;'>")
    parts.append("<div style='font-size:22px;font-weight:800;'>AI 日报</div>")
    parts.append("<div style='font-size:13px;opacity:.9;margin-top:8px;'>" + esc(date_str) + "</div></div>")
    parts.append("<div style='background:#fff;border-radius:14px;padding:20px 18px;margin-top:14px;box-shadow:0 1px 3px rgba(16,24,40,.06);'>")
    parts.append("<div style='font-size:15px;font-weight:700;color:#1f2329;'>今日暂缓出刊</div>")
    parts.append("<div style='font-size:13.5px;color:#5b6470;line-height:1.9;margin-top:10px;'>很抱歉，今日的 AI 日报因内容生成服务临时异常，暂时无法出刊。<br><br>系统会继续自动重试，恢复后会尽快补发完整日报。感谢理解。</div></div>")
    parts.append("<div style='text-align:center;font-size:11px;color:#9aa1ac;margin-top:16px;'>由 Codex 自动生成</div></div>")
    return title, md, "".join(parts)

def check_network(timeout=8):
    """快速检查网络与 DNS 是否可用（避免断网时生成空白日报）。"""
    probes = ["https://api.github.com/rate_limit", "https://www.qbitai.com"]
    for u in probes:
        try:
            r = requests.get(u, headers=HEADERS, timeout=timeout)
            if r.status_code < 500:
                return True
        except Exception:
            continue
    return False


def build_digest_for_date(cfg: dict, date, today, use_llm: bool, dry_run: bool, history=None):
    is_catchup = date != today
    date_str = date.isoformat()
    log.info("===== 生成 %s 的日报%s =====", date_str, "（补发）" if is_catchup else "")
    # 断网守卫：没网就直接失败，避免生成空白日报发出去
    if not check_network():
        raise RuntimeError("网络不可用（DNS/连接失败），跳过本次生成，等待重试")
    news_all = collect_news(cfg, date_filter=(date if is_catchup else None))
    if is_catchup:
        log.info("补发模式: 该日期新闻 %d 条", len(news_all))
    log.info("新闻候选共 %d 条", len(news_all))

    # 跨天去重：近期推荐过的仓库不再重复推荐
    hist = history if history is not None else load_repo_history()
    hdays = int((cfg.get("repos") or {}).get("history_days", 21))
    exclude = recent_repos(hist, hdays)
    if exclude:
        log.info("去重名单: 最近 %d 天内已推荐 %d 个仓库", hdays, len(exclude))

    # 先定 Skill（它们也会被历史去重），再收普通项目，保证四个板块互不重复
    try:
        skills = collect_skills(cfg)
    except Exception as ex:
        log.warning("Skill 收集失败: %s", ex)
        skills = []
    for s in skills:
        exclude.add(s["repo"].lower())
    repo_groups = collect_repos(cfg, date=(date if is_catchup else None), exclude=exclude)
    data, used_fallback = summarize(cfg, date, news_all, repo_groups, use_llm, is_catchup, skills)
    ai_failed = bool(used_fallback and use_llm and cfg.get("llm", {}).get("enabled", True))
    data = attach_images(cfg, data, date, today, note_older=((today - date).days > 3))
    md = render_markdown(data, date_str, is_catchup)
    html = render_html(data, date_str, is_catchup)
    guard = 0
    while len(html.encode("utf-8")) > 60000 and guard < 8:
        guard += 1
        if (data.get("news") or []) and len(data["news"]) > 4:
            data["news"].pop()
        elif (data.get("fun") or []):
            data["fun"].pop()
        elif (data.get("useful") or []):
            data["useful"].pop()
        elif (data.get("new") or []) and len(data["new"]) > 2:
            data["new"].pop()
        else:
            break
        md = render_markdown(data, date_str, is_catchup)
        html = render_html(data, date_str, is_catchup)
    if looks_mojibake(md) or looks_mojibake(html):
        log.warning("最终日报检测到疑似乱码，请检查 API 编码！")
    md_path, html_path = save_outputs(md, html, date_str)
    md_lite = render_markdown(data, date_str, is_catchup, news_only=True)
    html_lite = render_html(data, date_str, is_catchup, news_only=True)
    try:
        with open(os.path.join(OUTPUT_DIR, date_str + "-lite.html"), "w", encoding="utf-8") as f:
            f.write(html_lite)
        with open(os.path.join(OUTPUT_DIR, date_str + "-lite.md"), "w", encoding="utf-8") as f:
            f.write(md_lite)
    except Exception:
        pass
    # 记录本次推荐的仓库，供后续去重（dry-run 不记录）
    try:
        all_picked = []
        for g in ("new", "useful", "fun"):
            all_picked.extend(data.get(g) or [])
        all_picked.extend(data.get("skills") or [])
        if history is not None and not dry_run:
            record_repos(history, all_picked, date)
            log.info("已记录 %d 个推荐项目到历史", len(all_picked))
        else:
            log.info("本次推荐（未记录历史）: %s", ", ".join(x["repo"] for x in all_picked) or "无")
    except Exception as ex:
        log.warning("记录推荐历史失败: %s", ex)

    n_new = len(data.get("new") or [])
    n_useful = len(data.get("useful") or [])
    n_fun = len(data.get("fun") or [])
    has_sk = bool(data.get("skills"))
    title = ("AI日报 " + date.strftime("%m-%d") + ("（补发）" if is_catchup else "")
             + "｜AI要闻+GitHub精选" + ("+Codex Skill" if has_sk else ""))
    log.info("板块统计: 新项目 %d / 实用 %d / 趣味 %d / Skill %d", n_new, n_useful, n_fun, len(data.get("skills") or []))
    return title, md, html, md_lite, html_lite, md_path, html_path, ai_failed


# ---------------------------------------------------------------- 主流程（含补发）

def compute_pending(st: dict, today, max_days: int):
    start = dt.date.fromisoformat(st["baseline"])
    floor = today - dt.timedelta(days=max_days - 1)
    if start < floor:
        start = floor
    out = []
    d = start
    while d <= today:
        if d.isoformat() not in (st.get("sent") or {}):
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def run(config_path: str, state_path: str, dry_run: bool, use_llm: bool, only_date=None, force=False) -> int:
    cfg = load_config(config_path)
    today = now8().date()
    st = load_state(state_path)
    if st is None:
        st = {"baseline": today.isoformat(), "sent": {}}
        log.info("初始化 state.json（基线 %s）", st["baseline"])
        if not dry_run:
            save_state(state_path, st)
    if only_date is not None:
        # 幂等保护：指定日期已发过就跳过（除非 force）
        if not force and not dry_run and only_date.isoformat() in (st.get("sent") or {}):
            log.info("AI 日报 %s 已发送过，跳过（如需重发请加 --force）", only_date.isoformat())
            return 0
        pending = [only_date]
    else:
        pending = compute_pending(st, today, int((cfg.get("catchup") or {}).get("max_days", 14)))
        # 早上 7 点前不开机补发"今天"的日报，避免提前收到；今天会在 7:00 后或下次开机时发送
        if pending and pending[-1] == today and now8().time() < dt.time(7, 0):
            pending = pending[:-1]
            log.info("当前未到 7:00，今天(%s)的日报将于 7:00 后发送", today.isoformat())
    if not pending:
        log.info("没有待发送的日报，退出")
        return 0
    log.info("待发送日期: %s", ", ".join(d.isoformat() for d in pending))
    history = load_repo_history()
    try:
        check_subscribe_qr(config_path)
    except Exception as ex:
        log.warning("订阅二维码检查失败: %s", ex)
    try:
        cleanup_old_files(cfg)
    except Exception as ex:
        log.warning("自动清理失败: %s", ex)
    sent_any, fail_any = 0, False
    for d in pending:
        try:
            title, md, html, md_lite, html_lite, md_path, html_path, ai_failed = build_digest_for_date(
                cfg, d, today, use_llm, dry_run, history=history)
            if ai_failed and not dry_run:
                # AI 失败：不发英文模板，加入重试队列
                mark_retry(d.isoformat(), title, 1, "AI 生成失败，等待重试")
                log.warning("AI 生成失败，今日日报暂不发送（已排队重试）")
                continue
            if dry_run:
                log.info("dry-run: 已生成 %s（未推送）", md_path)
                continue
            results = ai_push_guarded(cfg, title, md, html, md_lite=md_lite, html_lite=html_lite, day=d.isoformat(), force=force)
            ok = results and all(r[1] for r in results)
            if ok:
                st.setdefault("sent", {})[d.isoformat()] = {"ts": int(time.time()), "title": title}
                save_state(state_path, st)
                sent_any += 1
                time.sleep(2)
            else:
                fail_any = True
                log.error("日期 %s 推送失败，将留待下次重试", d.isoformat())
        except Exception as ex:
            fail_any = True
            log.error("日期 %s 生成失败: %s\n%s", d.isoformat(), ex, traceback.format_exc())
            # 失败入队重试（断网等情况也要能在网络恢复后补发）
            if not dry_run:
                try:
                    mark_retry(d.isoformat(), "AI日报 %s" % d.strftime("%m-%d"), 1, str(ex))
                except Exception as ex2:
                    log.warning("加入重试队列失败: %s", ex2)
    try:
        save_repo_history(history)
    except Exception as ex:
        log.warning("保存推荐历史失败: %s", ex)
    log.info("===== 完成: 成功发送 %d 天, 失败 %s =====", sent_any, "有" if fail_any else "无")
    return 1 if fail_any else 0


# ---------------------------------------------------------------- 工具命令

def set_token(config_path: str, token: str) -> int:
    token = (token or "").strip()
    if not token.startswith("AT_"):
        print("这不像 WxPusher appToken（应以 AT_ 开头）。")
        print("请在 https://wxpusher.zjiecode.com/admin/ 创建应用后获取 appToken。")
        if not token:
            return 1
    if not os.path.isfile(config_path):
        print("找不到配置文件: %s" % config_path)
        return 1
    raw = json.load(open(config_path, encoding="utf-8"))
    raw.setdefault("channels", {}).setdefault("wxpusher", {})["app_token"] = token
    raw["channels"]["wxpusher"]["enabled"] = True
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
    print("已写入 appToken: %s****%s" % (token[:6], token[-4:]))
    print("下一步运行: python daily_digest.py --setup-wxpusher 自动获取你的 UID")
    return 0


def setup_wxpusher(config_path: str) -> int:
    if not os.path.isfile(config_path):
        print("找不到配置文件: %s" % config_path)
        return 1
    raw = json.load(open(config_path, encoding="utf-8"))
    wx = (raw.get("channels") or {}).get("wxpusher") or {}
    app_token = (wx.get("app_token") or "").strip()
    if not app_token:
        print("请先在 config.json 里填写 channels.wxpusher.app_token")
        return 1
    print("正在查询已关注你应用的微信用户…")
    uids = fetch_wxpusher_uids(app_token)
    if not uids:
        print("未查询到关注用户。请先用微信扫码关注你的应用后重试。")
        return 1
    raw.setdefault("channels", {}).setdefault("wxpusher", {})["uids"] = uids
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
    print("已保存 %d 个 UID 到 config.json:" % len(uids))
    for u in uids:
        print("  -", u)
    return 0


def check_uid(config_path: str, uid: str) -> int:
    """检查某 UID 是否已订阅本应用。"""
    if not os.path.isfile(config_path):
        print("找不到配置文件: %s" % config_path)
        return 1
    raw = json.load(open(config_path, encoding="utf-8"))
    token = ((raw.get("channels") or {}).get("wxpusher") or {}).get("app_token", "")
    uid = (uid or "").strip()
    if not token:
        print("config.json 里还没有 app_token")
        return 1
    if not uid:
        print("请提供 UID，例如 --check-uid UID_xxx")
        return 1
    try:
        r = requests.get(WXPUSHER_API + "/api/fun/wxuser/v2",
                         params={"appToken": token, "page": 1, "pageSize": 100, "uid": uid}, timeout=30)
        j = safe_json(r)
    except Exception as ex:
        print("查询失败: %s" % ex)
        return 1
    if j.get("code") != 1000:
        print("接口返回: %s" % (j.get("msg") or j))
        return 1
    data = j.get("data") or {}
    total = int(data.get("total") or 0)
    if total > 0:
        print("[OK] UID %s 已订阅本应用，可以正常接收日报。" % uid)
        return 0
    print("[NO] UID %s 尚未订阅本应用。" % uid)
    print("     请让该账号扫描订阅二维码（daily-digest\\subscribe-qr.jpg）。")
    return 2


def make_subscribe_qr(config_path: str, valid_days: int = 30) -> int:
    """生成微信扫码订阅二维码（WxPusher 官方接口，30 天有效期，脚本会自动续期）。"""
    if not os.path.isfile(config_path):
        print("找不到配置文件: %s" % config_path)
        return 1
    raw = json.load(open(config_path, encoding="utf-8"))
    token = ((raw.get("channels") or {}).get("wxpusher") or {}).get("app_token", "")
    if not token:
        print("config.json 里还没有 app_token")
        return 1
    try:
        r = requests.post(WXPUSHER_API + "/api/fun/create/qrcode",
                          json={"appToken": token, "extra": "ai-daily-subscribe",
                                "validTime": int(valid_days) * 86400}, timeout=30)
        j = safe_json(r)
        if j.get("code") != 1000:
            print("生成失败: %s" % (j.get("msg") or j))
            return 1
        data = j.get("data") or {}
        url = data.get("url") or data.get("shortUrl")
        img = requests.get(url, headers=HEADERS, timeout=30)
        out = os.path.join(BASE_DIR, "订阅二维码.jpg")
        with open(out, "wb") as f:
            f.write(img.content)
        exp_ms = data.get("expires")
        info = {
            "code": data.get("code"), "image_url": url, "short_url": data.get("shortUrl"),
            "expires_ms": exp_ms,
            "expires_date": dt.datetime.fromtimestamp((exp_ms or 0) / 1000, TZ).strftime("%Y-%m-%d"),
            "generated_at": now8().strftime("%Y-%m-%d %H:%M"),
            "usage": "微信扫码即订阅，订阅后每天 7:00 自动收到 AI 日报",
        }
        with open(os.path.join(BASE_DIR, "订阅二维码.json"), "w", encoding="utf-8") as f:
            json.dump(info, f, ensure_ascii=False, indent=2)
        print("订阅二维码已生成: %s" % out)
        print("  有效期至: %s（脚本会在到期前自动换新）" % info["expires_date"])
        print("  把它发给需要订阅的人，微信扫码即可。")
        return 0
    except Exception as ex:
        print("生成失败: %s" % ex)
        return 1


def check_subscribe_qr(config_path: str, renew_days: int = 25) -> int:
    """检查订阅二维码是否快过期，快过期就自动续期（供每日任务调用）。"""
    info_path = os.path.join(BASE_DIR, "订阅二维码.json")
    need_renew = True
    if os.path.isfile(info_path):
        try:
            info = json.load(open(info_path, encoding="utf-8"))
            exp_ms = int(info.get("expires_ms") or 0)
            if exp_ms:
                days_left = (exp_ms / 1000 - time.time()) / 86400
                if days_left > (30 - renew_days):
                    need_renew = False
                else:
                    log.info("订阅二维码将在 %.1f 天后过期，自动续期…", days_left)
        except Exception:
            need_renew = True
    if need_renew:
        try:
            rc = make_subscribe_qr(config_path, 30)
            if rc == 0:
                log.info("订阅二维码已自动续期")
                return 0
        except Exception as ex:
            log.warning("订阅二维码续期失败: %s", ex)
    return 0


def setup_topic(config_path: str, topic_id, name: str = "") -> int:
    """把主题(Topic) ID 加入 config.json，实现多人订阅群发。"""
    try:
        tid = int(str(topic_id).strip())
    except Exception:
        print("topic_id 必须是数字（在 WxPusher 后台主题详情里查看）")
        return 1
    if not os.path.isfile(config_path):
        print("找不到配置文件: %s" % config_path)
        return 1
    raw = json.load(open(config_path, encoding="utf-8"))
    wx = raw.setdefault("channels", {}).setdefault("wxpusher", {})
    ids = wx.get("topic_ids") or []
    if tid not in [int(x) for x in ids if str(x).isdigit()]:
        ids.append(tid)
    wx["topic_ids"] = ids
    wx["enabled"] = True
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
    print("已添加主题 ID: %d%s" % (tid, ("（%s）" % name) if name else ""))
    print("当前主题列表: %s" % wx["topic_ids"])
    print("提醒：所有订阅了该主题的用户都会收到日报；他们只需扫描主题订阅二维码。")
    return 0


def add_github_uid(config_path: str, uid: str) -> int:
    """授权某个订阅者接收 GitHub 内容。"""
    uid = (uid or "").strip()
    if not uid.startswith("UID_"):
        print("UID 应以 UID_ 开头，例如 UID_xxxx")
        return 1
    if not os.path.isfile(config_path):
        print("找不到配置文件: %s" % config_path)
        return 1
    raw = json.load(open(config_path, encoding="utf-8"))
    wx = raw.setdefault("channels", {}).setdefault("wxpusher", {})
    gh = wx.get("github_uids") or []
    if uid not in gh:
        gh.append(uid)
    wx["github_uids"] = gh
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
    print("已授权 %s 接收 GitHub 内容。" % uid)
    print("当前授权名单: %s" % gh)
    return 0


def remove_github_uid(config_path: str, uid: str) -> int:
    """取消某订阅者的 GitHub 内容授权（改为只收 AI 要闻）。"""
    uid = (uid or "").strip()
    if not os.path.isfile(config_path):
        print("找不到配置文件: %s" % config_path)
        return 1
    raw = json.load(open(config_path, encoding="utf-8"))
    wx = raw.setdefault("channels", {}).setdefault("wxpusher", {})
    gh = [u for u in (wx.get("github_uids") or []) if u != uid]
    wx["github_uids"] = gh
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
    print("已取消 %s 的 GitHub 内容授权。" % uid)
    print("当前授权名单: %s" % gh)
    return 0


def list_subscribers(config_path: str) -> int:
    """列出当前所有订阅者（含是否已授权完整版）。"""
    if not os.path.isfile(config_path):
        print("找不到配置文件: %s" % config_path)
        return 1
    raw = json.load(open(config_path, encoding="utf-8"))
    wx = (raw.get("channels") or {}).get("wxpusher") or {}
    token = (wx.get("app_token") or "").strip()
    if not token:
        print("config.json 里还没有 app_token")
        return 1
    uids = fetch_wxpusher_uids(token)
    gh = set(wx.get("github_uids") or [])
    auto_full = wx.get("auto_full", True)
    print("共 %d 位订阅者（auto_full=%s）：" % (len(uids), auto_full))
    for u in uids:
        if auto_full:
            tag = "完整版"
        else:
            tag = "完整版" if u in gh else "仅 AI 要闻"
        print("   - %s   [%s]" % (u, tag))
    return 0


def authorize_all(config_path: str) -> int:
    """把当前所有订阅者一次性加入完整版名单。"""
    if not os.path.isfile(config_path):
        print("找不到配置文件: %s" % config_path)
        return 1
    raw = json.load(open(config_path, encoding="utf-8"))
    wx = raw.setdefault("channels", {}).setdefault("wxpusher", {})
    token = (wx.get("app_token") or "").strip()
    if not token:
        print("config.json 里还没有 app_token")
        return 1
    uids = fetch_wxpusher_uids(token)
    if not uids:
        print("没有查询到订阅者")
        return 1
    wx["github_uids"] = uids
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
    print("已把 %d 位订阅者全部加入完整版名单" % len(uids))
    for u in uids:
        print("   -", u)
    return 0


def show_topics(config_path: str) -> int:
    if not os.path.isfile(config_path):
        print("找不到配置文件: %s" % config_path)
        return 1
    raw = json.load(open(config_path, encoding="utf-8"))
    wx = (raw.get("channels") or {}).get("wxpusher") or {}
    print("app_token    : %s" % (("是" if wx.get("app_token") else "未填写")))
    print("mode         : %s" % (wx.get("mode") or "(默认)"))
    print("uids         : %s" % (wx.get("uids") or []))
    print("topic_ids    : %s" % (wx.get("topic_ids") or []))
    print("github_uids  : %s  <- 仅这些订阅者能收到 GitHub 内容" % (wx.get("github_uids") or []))
    return 0


def test_push(config_path: str) -> int:
    cfg = load_config(config_path)
    date_str = now8().strftime("%Y-%m-%d")
    data = {
        "news": [{"title": "WxPusher 推送测试成功 🎉",
                  "summary": "如果你收到这条卡片消息，说明每日日报的推送配置一切正常。正式日报每天 7:00 送达；如果电脑没开机，会在下次开机后自动补发漏掉的每一天。",
                  "url": "https://wxpusher.zjiecode.com", "source": "系统测试", "date": "", "img": ""}],
        "new": [{"repo": "示例卡片样式/demo",
                   "url": "https://github.com",
                   "meta": "★1.2k · Python · 今日 +120",
                   "rows": [["一句话定位", "这是一张演示项目卡片，正式日报里每个项目都会这样排版。"],
                            ["核心功能", "展示卡片背景、圆角、间距与配色效果。"],
                            ["点评", "收到即说明一切正常 ✅"]],
                   "img": ""}],
        "useful": [{"repo": "示例/实用工具", "url": "https://github.com", "meta": "★8.1k · Go",
                    "rows": [["一句话定位", "演示「实用项目」板块的绿色卡片样式。"], ["点评", "久经考验的工具型项目。"]], "img": ""}],
        "fun": [{"repo": "示例/趣味项目", "url": "https://github.com", "meta": "★4.2k · JavaScript",
                 "rows": [["一句话定位", "演示「趣味项目」板块的橙色卡片样式。"], ["点评", "好玩、有创意。"]], "img": ""}],
        "skills": [{"repo": "示例/codex-skill",
                    "url": "https://github.com",
                    "meta": "★2.3k · Python · 创建于 2026-09-20",
                    "rows": [["一句话定位", "这是一张演示的 Skill 卡片，正式日报里每个技能都这样展示。"],
                             ["能做什么", "展示与普通项目卡片区分开的配色、圆角与间距。"],
                             ["怎么用", "把目录放进 ~/.codex/skills/ 即可。"],
                             ["亮点", "紫色系配色，一眼区分 Skill 板块。"],
                             ["适合谁", "所有使用 Codex 的用户。"]],
                    "img": ""}],
        "pick": "看到这张卡片就说明：排版升级、配图能力、补发机制都已就位。",
    }
    md = render_markdown(data, date_str, False)
    html = render_html(data, date_str, False)
    md_lite = render_markdown(data, date_str, False, news_only=True)
    html_lite = render_html(data, date_str, False, news_only=True)
    results = push_all(cfg, "【测试】Codex 每日日报 · 卡片样式", md, html, md_lite=md_lite, html_lite=html_lite)
    return 0 if all(ok for _, ok, _ in results) else 1


# ================================================================ 周报模块
WEEKLY_STATE_PATH = os.path.join(BASE_DIR, "weekly_state.json")
WEEKLY_ACCENT = "#b8860b"


def week_range(sunday):
    return sunday - dt.timedelta(days=6), sunday


def parse_daily_md(path):
    """解析一天日报的 Markdown 存档，提取新闻 / 项目 / Skill。"""
    try:
        text = open(path, encoding="utf-8").read()
    except Exception:
        return None
    out = {"news": [], "repos": [], "skills": []}
    for m in re.finditer(r"(?m)^\d+\.\s+\*\*(.+?)\*\*\s*——\s*([^\n]*)\n\s*原文链接：\s*(https?://\S+)", text):
        out["news"].append({
            "title": m.group(1).strip(),
            "summary": m.group(2).strip(),
            "url": m.group(3).strip(),
        })
    for sec in re.split(r"(?m)^##\s+", text):
        head = sec.split("\n", 1)[0]
        if "Codex Skill" in head:
            target = "skills"
        elif "GitHub" in head:
            target = "repos"
        else:
            continue
        for b in re.finditer(r"(?ms)^###\s+\d+\.\s+(.+?)（(.*?)）\s*\n(.*?)(?=^###\s+\d+\.|\Z)", sec):
            repo = b.group(1).strip()
            meta = b.group(2).strip()
            body = b.group(3)
            rows = []
            for rm in re.finditer(r"(?m)^\*\*(.+?)：\*\*\s*(.+)$", body):
                rows.append([rm.group(1).strip(), rm.group(2).strip()])
            um = re.search(r"(?m)^项目链接：\s*(https?://\S+)", body)
            if repo and rows:
                out[target].append({
                    "repo": repo, "meta": meta, "rows": rows,
                    "url": um.group(1).strip() if um else "https://github.com/" + repo,
                })
    return out


def collect_week_material(week_start, week_end):
    """只读取本周 7 天的日报存档（不重新抓网）。"""
    days, news, repos, skills = [], [], [], []
    news_seen, repo_seen, skill_seen = set(), set(), set()
    for i in range(7):
        d = week_start + dt.timedelta(days=i)
        p = os.path.join(OUTPUT_DIR, d.isoformat() + ".md")
        parsed = parse_daily_md(p) if os.path.isfile(p) else None
        days.append({"date": d.isoformat(), "ok": bool(parsed),
                     "news": len((parsed or {}).get("news") or []),
                     "repos": len((parsed or {}).get("repos") or []),
                     "skills": len((parsed or {}).get("skills") or [])})
        if not parsed:
            continue
        for n in parsed["news"]:
            key = (n.get("url") or "").rstrip("/").lower() or re.sub(r"\W+", "", n["title"].lower())[:60]
            if key in news_seen:
                continue
            news_seen.add(key)
            n = dict(n)
            n["date"] = d.isoformat()
            news.append(n)
        for r in parsed["repos"]:
            key = r["repo"].lower()
            if key in repo_seen:
                continue
            repo_seen.add(key)
            r = dict(r)
            r["date"] = d.isoformat()
            repos.append(r)
        for r in parsed["skills"]:
            key = r["repo"].lower()
            if key in skill_seen:
                continue
            skill_seen.add(key)
            r = dict(r)
            r["date"] = d.isoformat()
            skills.append(r)
    return {"days": days, "news": news, "repos": repos, "skills": skills}


def weekly_stats(daily_state, week_start, week_end):
    sent = (daily_state or {}).get("sent") or {}
    missing = []
    for i in range(7):
        d = week_start + dt.timedelta(days=i)
        if d.isoformat() not in sent:
            missing.append(d.isoformat())
    return {"expected": 7, "success": 7 - len(missing), "failed": len(missing), "missing": missing}


def _stars_from_meta(meta):
    m = re.search(r"★\s*([\d,]+)", meta or "")
    if not m:
        return 0
    try:
        return int(m.group(1).replace(",", ""))
    except Exception:
        return 0


def build_weekly_prompt(week_start, week_end, material, stats):
    L = []
    L.append("你是资深 AI 行业分析师。为一位中文读者撰写《AI 周报》的 JSON 内容。")
    L.append("严格基于素材，不得编造事实/数字/链接。素材不足宁可少写。")
    L.append("")
    L.append("只输出一个合法 JSON 对象（不要 markdown 代码块、不要注释），结构：")
    L.append('{"overview":{"summary":"80-110字总览","keywords":["词1","词2","词3"]},')
    L.append(' "news":[{"title":"标题","summary":"1-2句","url":"素材链接"}],')
    L.append(' "repos":[{"repo":"owner/name","rows":[["一句话定位","..."],["核心功能","..."],["技术亮点 / 创新点","..."],["上手方式","..."],["适用场景","..."],["点评","..."]]}],')
    L.append(' "skills":[{"repo":"owner/name","rows":[["一句话定位","..."],["能做什么","..."],["怎么用","..."],["亮点","..."],["适合谁","..."]]}],')
    L.append(' "theme":{"title":"本周主题","intro":"2-3句","points":[{"title":"小标题","body":"2-3句"}],"takeaway":"1-2句"},')
    L.append(' "pick":"一句话","next_week":"一句话"}')
    L.append("")
    L.append("硬性要求（务必遵守，否则输出会超长失败）：")
    L.append("- news 恰好 8 条；每条 summary 不超过 60 字；")
    L.append("- repos 恰好 6 个；每个 rows 的 6 项，每项文字不超过 60 字；优先选择本周内较晚出现/较新的素材；")
    L.append("- skills 恰好 3 个；每个 rows 的 5 项，每项文字不超过 50 字；")
    L.append("- theme.points 恰好 2 个，每个 body 不超过 80 字；")
    L.append("- 全文总字数控制在 1800 字以内；")
    L.append("- repo 和 url 必须原样来自素材，不得改写。")
    L.append("")
    L.append("===== 本周：%s ~ %s（日报 %d/%d 期送达）=====" %
             (week_start.isoformat(), week_end.isoformat(), stats["success"], stats["expected"]))
    if stats["missing"]:
        L.append("缺失日期：" + "、".join(stats["missing"]))
    L.append("")
    L.append("【新闻素材】（已跨天去重）")
    for i, n in enumerate(material["news"][:20], 1):
        L.append("%d. [%s] %s | %s" % (i, n.get("date", ""), n["title"], n.get("summary", "")[:100]))
        L.append("   URL: " + n["url"])
    L.append("")
    L.append("【GitHub 项目素材】（按星数排序）")
    repos_sorted = sorted(material["repos"],
                          key=lambda x: (x.get("date", ""), _stars_from_meta(x.get("meta"))),
                          reverse=True)
    for r in repos_sorted[:12]:
        L.append("### %s（%s）" % (r["repo"], r.get("meta", "")))
        L.append("- URL: %s" % r.get("url", ""))
        for lab, txt in (r.get("rows") or [])[:4]:
            L.append("- %s：%s" % (lab, txt[:120]))
    L.append("")
    L.append("【Codex Skill 素材】")
    skills_sorted = sorted(material["skills"], key=lambda x: _stars_from_meta(x.get("meta")), reverse=True)
    for r in skills_sorted[:8]:
        L.append("### %s（%s）" % (r["repo"], r.get("meta", "")))
        L.append("- URL: %s" % r.get("url", ""))
        for lab, txt in (r.get("rows") or [])[:3]:
            L.append("- %s：%s" % (lab, txt[:100]))
    L.append("")
    L.append("现在直接输出 JSON。")
    return "\n".join(L)


def call_llm_json(prompt, cfg, attempts=2):
    last_err = None
    for i in range(attempts):
        try:
            p = prompt
            if i:
                p += "\n\n【重要】上一次输出不是合法 JSON，请只输出一个合法 JSON 对象。"
            text = llm_call_raw(cfg, p)
            if looks_mojibake(text):
                try:
                    text = text.encode("latin-1", "ignore").decode("utf-8", "ignore")
                except Exception:
                    pass
            data = parse_json_lenient(text)
            if data:
                return data
            last_err = "JSON 解析失败"
        except Exception as ex:
            last_err = str(ex)
            time.sleep(2)
    raise RuntimeError("AI 生成失败: %s" % last_err)


def normalize_weekly(data, material):
    by_repo = {}
    for r in (material["repos"] + material["skills"]):
        by_repo[r["repo"].lower()] = r

    def _rows(items):
        out = []
        for row in (items or []):
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                lab = clean_text(str(row[0]), 40)
                txt = clean_text(str(row[1]), 800)
                if lab and txt:
                    out.append([lab, txt])
        return out

    def _repo(r):
        repo = (r.get("repo") or "").strip()
        if not repo:
            return None
        src = by_repo.get(repo.lower()) or {}
        meta = (src.get("meta") or "").strip()
        if not meta or meta in ("（）", "()"):
            meta = "本周精选"
        return {
            "repo": repo,
            "url": src.get("url") or ("https://github.com/" + repo),
            "meta": meta,
            "rows": _rows(r.get("rows")),
            "img": "https://opengraph.githubassets.com/1/" + repo,
        }

    news = []
    by_url = {n["url"].rstrip("/"): n for n in material["news"]}
    for n in (data.get("news") or []):
        url = (n.get("url") or "").strip()
        title = clean_text(n.get("title") or "", 180)
        if not title:
            continue
        src = by_url.get(url.rstrip("/")) or {}
        if not src:
            continue
        news.append({
            "title": title, "summary": clean_text(n.get("summary") or "", 500),
            "url": url, "date": src.get("date", ""),
        })
    repos = [x for x in (_repo(r) for r in (data.get("repos") or [])) if x]
    skills = [x for x in (_repo(r) for r in (data.get("skills") or [])) if x]
    ov = data.get("overview") or {}
    theme = data.get("theme") or {}
    return {
        "overview": {"summary": clean_text(ov.get("summary") or "", 400),
                     "keywords": [clean_text(str(k), 20) for k in (ov.get("keywords") or [])][:3]},
        "news": news, "repos": repos, "skills": skills,
        "theme": {"title": clean_text(theme.get("title") or "", 120),
                  "intro": clean_text(theme.get("intro") or "", 400),
                  "points": [{"title": clean_text(str(p.get("title") or ""), 80),
                              "body": clean_text(str(p.get("body") or ""), 600)}
                             for p in (theme.get("points") or []) if isinstance(p, dict)],
                  "takeaway": clean_text(theme.get("takeaway") or "", 300)},
        "pick": clean_text(data.get("pick") or "", 300),
        "next_week": clean_text(data.get("next_week") or "", 300),
    }


def weekly_markdown(data, week_start, week_end, stats):
    L = ["# AI 周报 · %s ~ %s" % (week_start.strftime("%m.%d"), week_end.strftime("%m.%d")), ""]
    ov = data.get("overview") or {}
    if ov.get("summary"):
        L.append("> " + ov["summary"])
        L.append("")
    if ov.get("keywords"):
        L.append("**关键词：** " + " · ".join(ov["keywords"]))
        L.append("")
    L.append("## 一、本周 AI 要闻 TOP %d" % len(data.get("news") or []))
    for i, n in enumerate(data.get("news") or [], 1):
        L.append("%d. **%s** —— %s" % (i, n["title"], n["summary"]))
        L.append("   %s" % n["url"])
    if data.get("repos"):
        L.append("")
        L.append("## 二、本周 GitHub 精选 TOP %d" % len(data["repos"]))
        for i, r in enumerate(data["repos"], 1):
            L.append("### %d. %s（%s）" % (i, r["repo"], r.get("meta") or ""))
            for lab, txt in (r.get("rows") or []):
                L.append("**%s：** %s" % (lab, txt))
            L.append("项目链接：%s" % r["url"])
            L.append("")
    if data.get("skills"):
        L.append("## 三、本周 Codex Skill TOP %d" % len(data["skills"]))
        for i, r in enumerate(data["skills"], 1):
            L.append("### %d. %s（%s）" % (i, r["repo"], r.get("meta") or ""))
            for lab, txt in (r.get("rows") or []):
                L.append("**%s：** %s" % (lab, txt))
            L.append("项目链接：%s" % r["url"])
            L.append("")
    th = data.get("theme") or {}
    if th.get("title"):
        L.append("## 四、本周主题：%s" % th["title"])
        if th.get("intro"):
            L.append(th["intro"])
            L.append("")
        for p in th.get("points") or []:
            L.append("### %s" % p.get("title", ""))
            L.append(p.get("body", ""))
            L.append("")
        if th.get("takeaway"):
            L.append("**结论：** " + th["takeaway"])
            L.append("")
    L.append("## 五、本周数据")
    L.append("- 应发日报：%d 期" % stats["expected"])
    L.append("- 成功送达：%d 期" % stats["success"])
    if stats["failed"]:
        L.append("- 未送达：%d 期（%s）" % (stats["failed"], "、".join(stats["missing"])))
    else:
        L.append("- 本周日报全部送达 ✅")
    if data.get("pick"):
        L.append("")
        L.append("## 🌟 本周特别推荐")
        L.append(data["pick"])
    if data.get("next_week"):
        L.append("")
        L.append("## 🔮 下周预告")
        L.append(data["next_week"])
    return "\n".join(L)


def weekly_html(data, week_start, week_end, stats):
    """周报专属视觉：深蓝 + 金色，比日报更克制、更"杂志感"。"""
    ov = data.get("overview") or {}
    news = data.get("news") or []
    repos = data.get("repos") or []
    skills = data.get("skills") or []
    th = data.get("theme") or {}
    pick = (data.get("pick") or "").strip()
    nxt = (data.get("next_week") or "").strip()
    NAVY = "#0f172a"; NAVY2 = "#1e293b"; GOLD = "#c8a24a"; INK = "#1a202c"; GRAY = "#5b6472"
    P = []
    P.append("<div style='margin:0 auto;padding:0 0 22px;background:#f7f5f0;max-width:640px;" + FONT + "'>")

    # 刊头：深蓝 + 金色细线 + 衬线感
    P.append("<div style='background:linear-gradient(160deg,#0f172a 0%,#1e293b 60%,#243043 100%);padding:26px 20px 22px;color:#fff;position:relative;'>")
    P.append("<div style='height:3px;background:linear-gradient(90deg,#c8a24a 0%,#e8d9a8 45%,#c8a24a 100%);margin:-26px -20px 20px;'></div>")
    P.append("<div style='font-size:11px;letter-spacing:3px;color:#c8a24a;font-weight:700;'>WEEKLY REVIEW</div>")
    P.append("<div style='font-size:27px;font-weight:800;letter-spacing:1px;margin-top:8px;'>AI 周报</div>")
    P.append("<div style='font-size:13px;color:#cbd5e1;margin-top:8px;'>%s &nbsp;—&nbsp; %s</div>" %
             (esc(week_start.strftime("%Y.%m.%d")), esc(week_end.strftime("%Y.%m.%d"))))
    if ov.get("keywords"):
        kw = "".join("<span style='display:inline-block;font-size:11px;color:#e8d9a8;border:1px solid rgba(200,162,74,.45);border-radius:20px;padding:2px 10px;margin:10px 6px 0 0;'>%s</span>" % esc(k) for k in ov["keywords"])
        P.append("<div>" + kw + "</div>")
    P.append("</div>")

    # 本周总览
    if ov.get("summary"):
        P.append("<div style='margin:16px 14px 0;background:#fff;border-left:3px solid #c8a24a;border-radius:3px;padding:15px 16px;box-shadow:0 1px 2px rgba(15,23,42,.06);'>")
        P.append("<div style='font-size:11px;letter-spacing:2px;color:#b08d3a;font-weight:700;margin-bottom:7px;'>本周总览</div>")
        P.append("<div style='font-size:14px;color:#334155;line-height:1.85;'>" + esc(ov["summary"]) + "</div>")
        P.append("</div>")

    def _sec_title(num, cn, en, sub=""):
        P.append("<div style='margin:20px 14px 0;'>")
        P.append("<div style='display:flex;align-items:baseline;border-bottom:2px solid #0f172a;padding-bottom:7px;'>")
        P.append("<span style='font-size:11px;color:#c8a24a;font-weight:800;letter-spacing:1px;margin-right:8px;'>%s</span>" % esc(num))
        P.append("<span style='font-size:17px;font-weight:800;color:#0f172a;'>%s</span>" % esc(cn))
        P.append("<span style='font-size:9px;color:#94a3b8;letter-spacing:1.5px;margin-left:8px;'>%s</span>" % esc(en))
        P.append("</div>")
        if sub:
            P.append("<div style='font-size:11.5px;color:#94a3b8;margin-top:6px;'>" + esc(sub) + "</div>")
        P.append("</div>")

    # 新闻榜
    if news:
        _sec_title("01", "本周 AI 要闻", "TOP STORIES", "本周最值得记住的 %d 件事" % len(news))
        P.append("<div style='margin:10px 14px 0;'>")
        for i, n in enumerate(news, 1):
            P.append("<div style='background:#fff;border-radius:4px;padding:14px 15px;margin-top:10px;box-shadow:0 1px 2px rgba(15,23,42,.05);'>")
            P.append("<div style='display:flex;'>")
            P.append("<div style='font-size:22px;font-weight:800;color:#e2e8f0;line-height:1;margin-right:11px;min-width:30px;'>%02d</div>" % i)
            P.append("<div style='flex:1;'>")
            P.append("<div style='font-size:14.5px;font-weight:700;color:" + INK + ";line-height:1.6;'>" + esc(n["title"]) + "</div>")
            if n.get("summary"):
                P.append("<div style='font-size:12.8px;color:" + GRAY + ";line-height:1.8;margin-top:5px;'>" + esc(n["summary"]) + "</div>")
            P.append("<div style='margin-top:7px;'><a href='" + esc(n["url"]) + "' style='font-size:11.5px;color:#b08d3a;text-decoration:none;'>阅读原文 →</a></div>")
            P.append("</div></div></div>")
        P.append("</div>")

    def _repo_list(title, en, sub, items):
        if not items:
            return
        _sec_title(title[0], title[1], en, sub)
        P.append("<div style='margin:10px 14px 0;'>")
        for i, r in enumerate(items, 1):
            P.append("<div style='background:#fff;border-radius:4px;padding:14px 15px;margin-top:10px;box-shadow:0 1px 2px rgba(15,23,42,.05);'>")
            P.append("<div style='font-size:14.5px;font-weight:800;color:" + INK + ";'>" + str(i) + ". " + esc(r["repo"]) + "</div>")
            if r.get("meta"):
                P.append("<div style='font-size:11px;color:#94a3b8;margin-top:4px;letter-spacing:.3px;'>" + esc(r["meta"]) + "</div>")
            if r.get("img"):
                P.append("<img src='" + esc(r["img"]) + "' style='width:100%;border-radius:3px;margin-top:9px;display:block;border:1px solid #eef1f5;' />")
            for lab, txt in (r.get("rows") or []):
                P.append("<div style='font-size:12.8px;color:#334155;line-height:1.8;margin-top:6px;'><span style='color:#b08d3a;font-weight:700;'>%s</span> %s</div>" % (esc(lab), esc(txt)))
            P.append("<div style='margin-top:8px;'><a href='" + esc(r["url"]) + "' style='font-size:11.5px;color:#b08d3a;text-decoration:none;'>项目地址 →</a></div>")
            P.append("</div>")
        P.append("</div>")

    _repo_list(("02", "本周 GitHub 精选"), "TOP REPOS", "跨天去重，按重要度排序", repos)
    _repo_list(("03", "本周 Codex Skill"), "TOP SKILLS", "给 Codex 加装的新能力", skills)

    # 主题深挖
    if th.get("title"):
        _sec_title("04", "本周主题深挖", "IN FOCUS")
        P.append("<div style='margin:10px 14px 0;background:#0f172a;border-radius:4px;padding:16px 16px 14px;color:#fff;'>")
        P.append("<div style='font-size:16px;font-weight:800;color:#e8d9a8;line-height:1.6;'>" + esc(th["title"]) + "</div>")
        if th.get("intro"):
            P.append("<div style='font-size:12.8px;color:#cbd5e1;line-height:1.85;margin-top:8px;'>" + esc(th["intro"]) + "</div>")
        for p in (th.get("points") or []):
            P.append("<div style='border-top:1px solid rgba(200,162,74,.22);margin-top:12px;padding-top:11px;'>")
            P.append("<div style='font-size:13px;font-weight:700;color:#e8d9a8;'>" + esc(p.get("title", "")) + "</div>")
            P.append("<div style='font-size:12.5px;color:#cbd5e1;line-height:1.85;margin-top:5px;'>" + esc(p.get("body", "")) + "</div>")
            P.append("</div>")
        if th.get("takeaway"):
            P.append("<div style='margin-top:13px;background:rgba(200,162,74,.14);border-left:2px solid #c8a24a;padding:9px 11px;font-size:12.5px;color:#e8d9a8;line-height:1.8;'>结论：%s</div>" % esc(th["takeaway"]))
        P.append("</div>")

    # 数据复盘
    _sec_title("05", "本周数据", "WEEKLY DATA")
    P.append("<div style='margin:10px 14px 0;display:flex;gap:8px;'>")
    for label, val, color in (("应发", str(stats["expected"]), "#0f172a"),
                              ("送达", str(stats["success"]), "#15803d"),
                              ("未送达", str(stats["failed"]), "#b91c1c" if stats["failed"] else "#94a3b8")):
        P.append("<div style='flex:1;background:#fff;border-radius:4px;padding:12px 8px;text-align:center;box-shadow:0 1px 2px rgba(15,23,42,.05);'>")
        P.append("<div style='font-size:22px;font-weight:800;color:" + color + ";'>" + val + "</div>")
        P.append("<div style='font-size:10.5px;color:#94a3b8;margin-top:3px;letter-spacing:1px;'>" + label + "</div>")
        P.append("</div>")
    P.append("</div>")
    if stats["missing"]:
        P.append("<div style='margin:8px 14px 0;font-size:11.5px;color:#b91c1c;'>缺失日期：%s</div>" % esc("、".join(stats["missing"])))
    else:
        P.append("<div style='margin:8px 14px 0;font-size:11.5px;color:#15803d;'>本周日报全部送达 ✓</div>")

    if pick:
        P.append("<div style='margin:18px 14px 0;background:linear-gradient(135deg,#fdf8ec,#f7edd4);border:1px solid #e8d9a8;border-radius:4px;padding:14px 15px;'>")
        P.append("<div style='font-size:11px;letter-spacing:2px;color:#b08d3a;font-weight:800;'>本周特别推荐</div>")
        P.append("<div style='font-size:13.5px;color:#57534e;line-height:1.85;margin-top:7px;'>" + esc(pick) + "</div>")
        P.append("</div>")
    if nxt:
        P.append("<div style='margin:10px 14px 0;background:#fff;border:1px dashed #cbd5e1;border-radius:4px;padding:12px 15px;'>")
        P.append("<div style='font-size:11px;letter-spacing:2px;color:#64748b;font-weight:800;'>下周预告</div>")
        P.append("<div style='font-size:13px;color:#475569;line-height:1.8;margin-top:6px;'>" + esc(nxt) + "</div>")
        P.append("</div>")

    P.append("<div style='margin:20px 14px 0;border-top:1px solid #e2e8f0;padding-top:13px;text-align:center;font-size:10.5px;color:#94a3b8;letter-spacing:1px;'>AI 周报 · 每周日 14:00 · 仅限内部订阅</div>")
    P.append("</div>")
    return "".join(P)


def push_weekly_targets(cfg, title, html, md):
    """周报定向推送：只发 config.channels.wxpusher.weekly_uids（不触发 auto 全量）。"""
    c = cfg.get("channels", {}).get("wxpusher", {}) or {}
    token = (c.get("app_token") or "").strip()
    if not token:
        raise RuntimeError("未配置 app_token")
    targets = [u for u in (c.get("weekly_uids") or []) if u]
    if not targets:
        raise RuntimeError("weekly_uids 未配置（周报接收人）")
    # 过滤掉已退订/不存在的 UID，避免整条推送失败
    alive = set(fetch_wxpusher_uids(token))
    valid = [u for u in targets if u in alive]
    dropped = [u for u in targets if u not in alive]
    if dropped:
        log.warning("周报接收人中有 %d 个已不在订阅列表（可能已退订）：%s", len(dropped), ", ".join(dropped))
    if not valid:
        raise RuntimeError("周报接收人全部不可用（已退订？）")
    content = html if len(html.encode("utf-8")) <= 60000 else clip(md, 45000)
    payload = {"appToken": token, "content": content, "contentType": 2,
               "summary": title[:100], "uids": valid, "verifyPayType": 0}
    r = requests.post(WXPUSHER_API + "/api/send/message", json=payload, timeout=90)
    j = safe_json(r)
    if j.get("code") != 1000:
        raise RuntimeError("WxPusher 返回: %s" % (j.get("msg") or j))
    for rec in (j.get("data") or []):
        if rec.get("code") not in (1000, None):
            log.warning("周报单条发送异常: %s", rec)
    log.info("周报已发送给 %d 人: %s", len(valid), title)
    return len(valid)


def load_weekly_state():
    if os.path.isfile(WEEKLY_STATE_PATH):
        try:
            return json.load(open(WEEKLY_STATE_PATH, encoding="utf-8"))
        except Exception:
            pass
    return {"baseline": None, "sent": {}}


def save_weekly_state(st):
    try:
        json.dump(st, open(WEEKLY_STATE_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    except Exception as ex:
        log.warning("weekly_state.json 保存失败: %s", ex)


def build_weekly(sunday, cfg, daily_state, use_llm=True):
    """生成某一周的周报（sunday 为该周周日）。"""
    ws, we = week_range(sunday)
    log.info("===== 生成周报 %s ~ %s =====", ws.isoformat(), we.isoformat())
    material = collect_week_material(ws, we)
    stats = weekly_stats(daily_state, ws, we)
    ok_days = sum(1 for d in material["days"] if d["ok"])
    if ok_days < 4:
        raise RuntimeError("该周仅 %d 天有日报存档（不足 4 天），拒绝生成周报" % ok_days)
    log.info("素材：新闻 %d / 项目 %d / Skill %d；日报 %d/%d 期",
             len(material["news"]), len(material["repos"]), len(material["skills"]),
             stats["success"], stats["expected"])
    data = None
    if use_llm and cfg.get("llm", {}).get("enabled", True):
        try:
            prompt = build_weekly_prompt(ws, we, material, stats)
            wcfg = json.loads(json.dumps(cfg))
            wcfg.setdefault("llm", {})["max_output_tokens"] = max(8000, int(cfg.get("llm", {}).get("max_output_tokens", 16000)))
            raw = call_llm_json(prompt, wcfg)
            data = normalize_weekly(raw, material)
            log.info("AI 周报生成成功（新闻 %d / 项目 %d / Skill %d）",
                     len(data["news"]), len(data["repos"]), len(data["skills"]))
        except Exception as ex:
            log.error("AI 周报生成失败，改用模板版: %s", ex)
            data = None
    if not data:
        data = {
            "overview": {"summary": "本周共收录 %d 条 AI 要闻、%d 个 GitHub 项目；日报 %d/%d 期送达。" %
                         (len(material["news"]), len(material["repos"]), stats["success"], stats["expected"]),
                         "keywords": []},
            "news": [{"title": n["title"], "summary": n.get("summary", ""), "url": n["url"], "date": n.get("date", "")}
                     for n in material["news"][:8]],
            "repos": [{"repo": r["repo"], "url": r["url"], "meta": r.get("meta", ""),
                       "rows": (r.get("rows") or [])[:3], "img": "https://opengraph.githubassets.com/1/" + r["repo"]}
                      for r in material["repos"][:6]],
            "skills": [{"repo": r["repo"], "url": r["url"], "meta": r.get("meta", ""),
                        "rows": (r.get("rows") or [])[:3], "img": "https://opengraph.githubassets.com/1/" + r["repo"]}
                       for r in material["skills"][:3]],
            "theme": {"title": "", "intro": "", "points": [], "takeaway": ""},
            "pick": "", "next_week": "",
        }
    md = weekly_markdown(data, ws, we, stats)
    html = weekly_html(data, ws, we, stats)
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    base = "weekly-%s" % we.isoformat()
    with open(os.path.join(OUTPUT_DIR, base + ".md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(OUTPUT_DIR, base + ".html"), "w", encoding="utf-8") as f:
        f.write(html)
    log.info("周报已保存: %s", os.path.join(OUTPUT_DIR, base + ".html"))
    title = "AI周报 %s~%s｜复盘+精选" % (ws.strftime("%m.%d"), we.strftime("%m.%d"))
    return title, html, md


def run_weekly(config_path, dry_run=False, sunday=None, use_llm=True, force=False):
    cfg = load_config(config_path)
    today = now8().date()
    st = load_weekly_state()
    if not st.get("baseline"):
        st["baseline"] = today.isoformat()
        if not dry_run:
            save_weekly_state(st)
    # 本周日（若今天就是周日则今天）
    target = sunday or (today - dt.timedelta(days=(today.weekday() + 1) % 7))
    pending = []
    if sunday is not None:
        if not force and not dry_run and target.isoformat() in (st.get("sent") or {}):
            log.info("AI 周报 %s 已发送过，跳过（如需重发请加 --force）", target.isoformat())
            return 0
        pending = [target]
    else:
        sent = st.get("sent") or {}
        floor = target - dt.timedelta(days=49)
        cur = target
        while cur >= floor:
            if cur.isoformat() not in sent:
                # 只补发有真实素材的周；没有日报存档的周跳过，避免发空周报
                ws_try, we_try = week_range(cur)
                day_count = sum(
                    1 for i in range(7)
                    if os.path.isfile(os.path.join(OUTPUT_DIR, (ws_try + dt.timedelta(days=i)).isoformat() + ".md")))
                has_material = day_count >= 4
                if has_material:
                    pending.append(cur)
                else:
                    log.info("跳过 %s 这一周（仅 %d 天有存档，不足 4 天）", cur.isoformat(), day_count)
                if len(pending) >= 8:
                    break
            cur -= dt.timedelta(days=7)
        pending.reverse()
        # 当天 14:00 前不提前发本周
        if pending and pending[-1] == today and now8().time() < dt.time(14, 0):
            pending = pending[:-1]
    if not pending:
        log.info("没有待发送的周报")
        return 0
    daily_state = load_state(STATE_PATH) or {}
    ok_all = True
    for sun in pending:
        try:
            title, html, md = build_weekly(sun, cfg, daily_state, use_llm)
            if dry_run:
                log.info("dry-run: 周报已生成，未推送")
                continue
            n = push_weekly_targets(cfg, title, html, md)
            st.setdefault("sent", {})[sun.isoformat()] = {
                "ts": int(time.time()), "title": title, "recipients": n}
            save_weekly_state(st)
            time.sleep(2)
        except Exception as ex:
            ok_all = False
            log.error("周报 %s 生成/发送失败: %s", sun, ex)
    return 0 if ok_all else 1

# ================================================================ DSH 插件日报
DSH_CATALOG_DIR = os.path.join(BASE_DIR, "dsh_catalog")
DSH_HISTORY_PATH = os.path.join(BASE_DIR, "dsh_plugin_history.json")
DSH_CATALOG_URLS = {
    "stars": "https://raw.githubusercontent.com/awesome-dsh-plugin/awesome-dsh-plugin/main/data/stars.json",
    "added_dates": "https://raw.githubusercontent.com/awesome-dsh-plugin/awesome-dsh-plugin/main/data/added-dates.json",
    "capabilities": "https://raw.githubusercontent.com/awesome-dsh-plugin/awesome-dsh-plugin/main/data/capabilities.json",
    "downloads": "https://raw.githubusercontent.com/awesome-dsh-plugin/awesome-dsh-plugin/main/data/downloads.json",
    "screenshots": "https://raw.githubusercontent.com/awesome-dsh-plugin/awesome-dsh-plugin/main/data/screenshots.json",
}


def _url_to_repo(url):
    m = re.match(r"https?://github\.com/([^/]+)/([^/#?]+)", url or "")
    if not m:
        return ""
    return "%s/%s" % (m.group(1), m.group(2))


def fetch_dsh_catalog(max_age_hours=24, force=False):
    """拉取 awesome-dsh-plugin 的结构化数据（带本地缓存）。"""
    os.makedirs(DSH_CATALOG_DIR, exist_ok=True)
    data = {}
    now = time.time()
    for key, url in DSH_CATALOG_URLS.items():
        path = os.path.join(DSH_CATALOG_DIR, key + ".json")
        fresh = os.path.isfile(path) and (now - os.path.getmtime(path)) < max_age_hours * 3600
        if fresh and not force:
            try:
                data[key] = json.load(open(path, encoding="utf-8"))
                continue
            except Exception:
                pass
        try:
            r = requests.get(url, headers=HEADERS, timeout=90)
            if r.status_code != 200:
                log.warning("DSH 目录 %s 拉取失败: HTTP %s", key, r.status_code)
                if os.path.isfile(path):
                    data[key] = json.load(open(path, encoding="utf-8"))
                continue
            raw = r.content
            obj = json.loads(raw.decode("utf-8"))
            open(path, "wb").write(raw)
            data[key] = obj
        except Exception as ex:
            log.warning("DSH 目录 %s 拉取异常: %s", key, ex)
            if os.path.isfile(path):
                try:
                    data[key] = json.load(open(path, encoding="utf-8"))
                except Exception:
                    pass
    return data


def load_dsh_history():
    if os.path.isfile(DSH_HISTORY_PATH):
        try:
            return json.load(open(DSH_HISTORY_PATH, encoding="utf-8")) or {}
        except Exception:
            pass
    return {}


def save_dsh_history(h):
    try:
        _atomic_json_write(DSH_HISTORY_PATH, h)
    except Exception as ex:
        log.warning("DSH 历史保存失败: %s", ex)


def _dsh_score(plugin):
    """综合分：下载量优先(真实使用)，星数次之(口碑)。"""
    star = int(plugin.get("stars") or 0)
    down = int(plugin.get("downloads") or 0)
    score = min(down, 100000) * 0.02 + min(star, 50000) * 0.08
    u = (plugin.get("_url") or "").lower()
    # 集成示例/子目录 demo 降权：不是独立可装插件
    if "/examples/" in u or "/integrations/" in u:
        score -= 150
    # 有版本号 = 正式发布
    if plugin.get("version"):
        score += 10
    # 顶层仓库加分（可直接 dsh plugin add）
    if not any(x in u for x in ("/tree/", "/blob/")):
        score += 15
    return score


def collect_dsh_plugins(cfg, count=6, history=None):
    """挑选 DSH 插件（默认排除安全红线、历史去重）。"""
    dcfg = cfg.get("dsh") or {}
    catalog = fetch_dsh_catalog(force=False)
    stars = catalog.get("stars") or {}
    added = catalog.get("added_dates") or {}
    caps = catalog.get("capabilities") or {}
    dls = catalog.get("downloads") or {}
    if not stars:
        log.warning("DSH 目录为空，跳过插件日报")
        return []

    history = history if history is not None else load_dsh_history()
    recent = set()
    days = int(dcfg.get("history_days", 45))
    cutoff = (now8() - dt.timedelta(days=days)).date()
    for k, v in history.items():
        if k.startswith("__") or not isinstance(v, dict):
            continue
        try:
            d = dt.date.fromisoformat(str(v.get("date") or "")[:10])
        except Exception:
            continue
        if d >= cutoff:
            recent.add(k.lower())

    exclude_red = dcfg.get("exclude_red_lines", True)
    min_stars = int(dcfg.get("min_stars", 0))
    candidates = []
    for url, meta in stars.items():
        repo = _url_to_repo(url)
        if not repo or repo.lower() in recent:
            continue
        info = caps.get(url) or {}
        if exclude_red and info.get("redLines"):
            continue
        star_n = int(meta.get("stars") or 0)
        if star_n < min_stars:
            continue
        sub_path = ""
        m2 = re.match(r"https?://github\.com/[^/]+/[^/]+/(tree|blob)/[^/]+/(.+)", url or "")
        if m2:
            sub_path = m2.group(2)
        shots_all = catalog.get("screenshots") or {}
        screens = []
        for su, slist in shots_all.items():
            if su.rstrip("/").lower() == url.rstrip("/").lower():
                screens = list(slist or [])[:3]
                break
        if not screens:
            for su, slist in shots_all.items():
                rp = _url_to_repo(su)
                if rp and rp.lower() == repo.lower():
                    screens = list(slist or [])[:3]
                    break
        candidates.append({
            "_url": url, "repo": repo, "stars": star_n, "screenshots": screens,
            "downloads": int((dls.get(url) or {}).get("downloads") or 0),
            "added": (added.get(url) or "")[:10],
            "spec": (info or {}).get("spec") or ("github:" + repo),
            "version": (info or {}).get("version") or "",
            "caps": (info or {}).get("capabilities") or [],
            "sub_path": sub_path,
        })
    candidates.sort(key=_dsh_score, reverse=True)
    # 先放独立仓库（可直接 dsh plugin add），再用子目录插件补齐
    top_level = [c for c in candidates if not c.get("sub_path")]
    sub_level = [c for c in candidates if c.get("sub_path")]

    picked, seen_owner = [], set()
    for pool in (top_level, sub_level):
        for c in pool:
            if len(picked) >= count:
                break
            owner = c["repo"].split("/")[0].lower()
            if owner in seen_owner:
                continue
            seen_owner.add(owner)
            picked.append(c)
    if len(picked) < count:
        for c in candidates:
            if c not in picked:
                picked.append(c)
            if len(picked) >= count:
                break
    return picked


def build_dsh_prompt(plugins, date_str):
    L = []
    L.append("你是 DeepSeek Harness（DSH）插件专家，为中文用户写一份《DSH 插件日报》。")
    L.append("严格基于素材，不得编造功能、星数、安装方式。素材不足就少写。")
    L.append("")
    L.append("只输出合法 JSON 对象（无 markdown 代码块），结构：")
    L.append('{"intro":"60-90字今日插件观察","plugins":[{"repo":"owner/name","rows":[["一句话定位","..."],["解决什么问题","..."],["怎么装","..."],["适合谁","..."],["点评","..."]]}],"pick":"今日最值得先装的一个（一句话）"}')
    L.append("")
    L.append("要求：")
    L.append("- 每个插件 rows 固定 5 项，每项不超过 55 字；")
    L.append("- 安装方式：官方 DSH 用 dsh plugin add <spec>；spec 必须来自素材；")
    L.append("- 若 capabilities 含 shell/fs-write/network/credentials，在「怎么装」里提醒一句权限；")
    L.append("- 中文简体，总字数不超过 900 字。")
    L.append("")
    L.append("===== 素材（%s）=====" % date_str)
    for i, p in enumerate(plugins, 1):
        L.append("%d. %s" % (i, p["repo"]))
        L.append("   spec: %s%s" % (p["spec"], ("  版本 " + p["version"]) if p["version"] else ""))
        L.append("   ★%d · 下载 %d · 收录 %s" % (p["stars"], p["downloads"], p.get("added") or "未知"))
        if p.get("caps"):
            L.append("   能力: " + ", ".join(p["caps"]))
        L.append("   链接: " + p["_url"])
    L.append("===== 素材结束 =====")
    L.append("直接输出 JSON。")
    return "\n".join(L)


def _dsh_image(p):
    """三层配图：官方截图 > GitHub 社交预览图 > 本地生成的占位图。"""
    for u in (p.get("screenshots") or []):
        if u and u.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
            return u
    if p.get("repo"):
        return "https://opengraph.githubassets.com/1/" + p["repo"]
    return ""


def normalize_dsh(data, plugins):
    by_repo = {p["repo"].lower(): p for p in plugins}
    out = []
    for item in (data.get("plugins") or []):
        if not isinstance(item, dict):
            continue
        repo = (item.get("repo") or "").strip()
        src = by_repo.get(repo.lower())
        if not src:
            continue
        rows = []
        for row in (item.get("rows") or []):
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                lab = clean_text(str(row[0]), 30)
                txt = clean_text(str(row[1]), 300)
                if lab and txt:
                    rows.append([lab, txt])
        out.append({
            "repo": repo, "url": src["_url"],
            "meta": "★%d · 下载 %d%s" % (src["stars"], src["downloads"], (" · " + src["version"]) if src.get("version") else ""),
            "spec": src.get("spec") or "", "caps": src.get("caps") or [], "rows": rows,
            "sub_path": src.get("sub_path") or "",
            "img": _dsh_image(src),
            "shot": (src.get("screenshots") or [None])[0],
        })
    if not out:
        for p in plugins:
            out.append({
                "repo": p["repo"], "url": p["_url"],
                "meta": "★%d · 下载 %d" % (p["stars"], p["downloads"]),
                "spec": p.get("spec") or "", "caps": p.get("caps") or [],
                "sub_path": p.get("sub_path") or "",
                "img": _dsh_image(p),
                "shot": (p.get("screenshots") or [None])[0],
                "rows": [["一句话定位", "DSH 插件"], ["怎么装", "dsh plugin add %s" % (p.get("spec") or p["repo"])]],
            })
    return {"intro": clean_text(data.get("intro") or "", 300), "plugins": out,
            "pick": clean_text(data.get("pick") or "", 200)}


def dsh_markdown(data, date_str):
    L = ["# DSH 插件日报 · %s" % date_str, ""]
    if data.get("intro"):
        L.append("> " + data["intro"])
        L.append("")
    for i, p in enumerate(data.get("plugins") or [], 1):
        L.append("### %d. %s（%s）" % (i, p["repo"], p.get("meta") or ""))
        for lab, txt in (p.get("rows") or []):
            L.append("**%s：** %s" % (lab, txt))
        L.append("项目链接：%s" % p["url"])
        L.append("")
    if data.get("pick"):
        L.append("## 今日最值得先装")
        L.append(data["pick"])
    return "\n".join(L)
def dsh_html(data, date_str):
    """DSH 插件日报专属视觉：墨绿 + 荧光青，工程感。"""
    INK = "#17201d"
    P = []
    P.append("<div style='margin:0 auto;padding:0 0 22px;background:#f2f7f5;max-width:640px;" + FONT + "'>")
    P.append("<div style='background:linear-gradient(150deg,#0b1f1a 0%,#13342b 65%,#17453a 100%);padding:24px 20px 20px;color:#fff;'>")
    P.append("<div style='height:3px;background:linear-gradient(90deg,#2dd4a7,#7ef0cf,#2dd4a7);margin:-24px -20px 18px;'></div>")
    P.append("<div style='font-size:11px;letter-spacing:3px;color:#2dd4a7;font-weight:700;'>DEEPSEEK HARNESS</div>")
    P.append("<div style='font-size:26px;font-weight:800;margin-top:7px;'>DSH 插件日报</div>")
    P.append("<div style='font-size:12.5px;color:#9fd9c8;margin-top:7px;'>" + esc(date_str) + " · 每天精选值得装的插件</div>")
    P.append("</div>")
    if data.get("intro"):
        P.append("<div style='margin:15px 14px 0;background:#fff;border-left:3px solid #2dd4a7;border-radius:4px;padding:14px 15px;box-shadow:0 1px 2px rgba(11,31,26,.06);'>")
        P.append("<div style='font-size:11px;letter-spacing:2px;color:#0f9b7a;font-weight:800;margin-bottom:6px;'>今日观察</div>")
        P.append("<div style='font-size:13.5px;color:#334155;line-height:1.85;'>" + esc(data["intro"]) + "</div>")
        P.append("</div>")
    for i, p in enumerate(data.get("plugins") or [], 1):
        P.append("<div style='margin:14px 14px 0;background:#fff;border-radius:6px;padding:15px 15px 13px;box-shadow:0 1px 3px rgba(11,31,26,.07);'>")
        P.append("<div style='display:flex;align-items:flex-start;'>")
        P.append("<div style='min-width:34px;height:34px;border-radius:8px;background:#e6faf4;color:#0f9b7a;font-size:14px;font-weight:800;display:flex;align-items:center;justify-content:center;margin-right:10px;'>" + ("%02d" % i) + "</div>")
        P.append("<div style='flex:1;'>")
        P.append("<div style='font-size:15px;font-weight:800;color:" + INK + ";line-height:1.5;'>" + esc(p["repo"]) + "</div>")
        P.append("<div style='font-size:11px;color:#94a3a0;margin-top:4px;'>" + esc(p.get("meta") or "") + "</div>")
        P.append("</div></div>")
        if p.get("img"):
            P.append("<div style='margin-top:10px;border-radius:6px;overflow:hidden;border:1px solid #e3efeb;background:#f7fbf9;'>")
            P.append("<img src='" + esc(p["img"]) + "' style='width:100%;display:block;' />")
            P.append("</div>")
            if p.get("shot"):
                P.append("<div style='font-size:9.5px;color:#a8b8b3;margin-top:4px;text-align:right;'>插件截图</div>")
        if p.get("caps"):
            tags = "".join("<span style='display:inline-block;font-size:9.5px;color:#0f9b7a;background:#eefaf6;border-radius:3px;padding:1px 6px;margin:8px 5px 0 0;'>" + esc(c) + "</span>" for c in p["caps"][:6])
            P.append("<div>" + tags + "</div>")
        for lab, txt in (p.get("rows") or []):
            P.append("<div style='font-size:12.8px;color:#334155;line-height:1.8;margin-top:7px;'><span style='color:#0f9b7a;font-weight:700;'>" + esc(lab) + "</span> " + esc(txt) + "</div>")
        if p.get("spec"):
            P.append("<div style='margin-top:9px;background:#0b1f1a;border-radius:4px;padding:8px 10px;font-size:11.5px;color:#7ef0cf;font-family:Consolas,Monaco,monospace;word-break:break-all;'>dsh plugin add " + esc(p["spec"]) + "</div>")
            if p.get("sub_path"):
                P.append("<div style='font-size:10.5px;color:#8aa8a0;margin-top:4px;'>子目录插件：%s</div>" % esc(p["sub_path"]))
        P.append("<div style='margin-top:8px;'><a href='" + esc(p["url"]) + "' style='font-size:11.5px;color:#0f9b7a;text-decoration:none;'>插件主页 →</a></div>")
        P.append("</div>")
    if data.get("pick"):
        P.append("<div style='margin:16px 14px 0;background:linear-gradient(135deg,#e6faf4,#d3f5ea);border:1px solid #a7ebd8;border-radius:6px;padding:14px 15px;'>")
        P.append("<div style='font-size:11px;letter-spacing:2px;color:#0f9b7a;font-weight:800;'>今日最值得先装</div>")
        P.append("<div style='font-size:13.5px;color:#2b4a42;line-height:1.8;margin-top:6px;'>" + esc(data["pick"]) + "</div>")
        P.append("</div>")
    P.append("<div style='margin:18px 14px 0;text-align:center;font-size:10.5px;color:#94a3a0;'>DSH 插件日报 · 每天 20:00 · 仅内部订阅</div>")
    P.append("</div>")
    return "".join(P)

def build_dsh_daily(cfg, date, history=None, use_llm=True):
    dcfg = cfg.get("dsh") or {}
    count = int(dcfg.get("count", 6))
    plugins = collect_dsh_plugins(cfg, count=count, history=history)
    if not plugins:
        raise RuntimeError("今日没有可推荐的 DSH 插件（候选为空或全部被去重）")
    date_str = date.isoformat()
    log.info("DSH 插件候选 %d 个: %s", len(plugins), ", ".join(p["repo"] for p in plugins))
    data = None
    if use_llm and cfg.get("llm", {}).get("enabled", True):
        try:
            prompt = build_dsh_prompt(plugins, date_str)
            raw = call_llm_json(prompt, cfg)
            data = normalize_dsh(raw, plugins)
        except Exception as ex:
            log.error("DSH 插件日报 AI 生成失败，用模板版: %s", ex)
            data = None
    if not data:
        data = normalize_dsh({}, plugins)
    md = dsh_markdown(data, date_str)
    html = dsh_html(data, date_str)
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    open(os.path.join(OUTPUT_DIR, "dsh-%s.md" % date_str), "w", encoding="utf-8").write(md)
    open(os.path.join(OUTPUT_DIR, "dsh-%s.html" % date_str), "w", encoding="utf-8").write(html)
    # 写入截图缓存，供周报复用真实截图
    try:
        cache_path = os.path.join(BASE_DIR, "dsh_shots_cache.json")
        cache = {}
        if os.path.isfile(cache_path):
            try:
                cache = json.load(open(cache_path, encoding="utf-8"))
            except Exception:
                cache = {}
        for p in (data.get("plugins") or []):
            if p.get("img"):
                cache[p["repo"].lower()] = p["img"]
        json.dump(cache, open(cache_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    except Exception as ex:
        log.warning("截图缓存写入失败: %s", ex)
    title = "DSH插件日报 %s｜%d 个插件推荐" % (date.strftime("%m-%d"), len(data["plugins"]))
    return title, html, md, data


def push_targeted(cfg, title, html, md, uid_key="weekly_uids"):
    """定向推送。uid_key="__all__" 表示当前全部订阅者。

    A short-lived dedupe record protects against two separate processes that
    generate the same edition at nearly the same time. The exact-content
    fingerprint is deliberate: a legitimate --force resend with changed content
    still goes through.
    """
    c = cfg.get("channels", {}).get("wxpusher", {}) or {}
    token = (c.get("app_token") or "").strip()
    alive = set(fetch_wxpusher_uids(token)) if token else set()
    if uid_key == "__all__":
        targets = list(alive)
    else:
        targets = [u for u in (c.get(uid_key) or []) if u]
    if not token or not targets:
        raise RuntimeError("推送配置缺失（app_token 或 %s）" % uid_key)
    valid = [u for u in targets if u in alive]
    if not valid:
        raise RuntimeError("接收人全部不可用")
    content = html if len(html.encode("utf-8")) <= 60000 else clip(md, 45000)
    fingerprint = hashlib.sha256((title + "\n" + content).encode("utf-8")).hexdigest()
    dedupe_path = os.path.join(DELIVERY_STATE_DIR, "push_dedupe.json")
    try:
        dedupe = json.load(open(dedupe_path, encoding="utf-8")) if os.path.isfile(dedupe_path) else {}
    except Exception:
        dedupe = {}
    now = time.time()
    previous = dedupe.get(fingerprint)
    if previous and now - float(previous.get("ts") or 0) < 1800:
        log.warning("拦截重复推送：30 分钟内已发送相同内容（%s）", previous.get("title") or title)
        return previous.get("messageContentId") or "duplicate-skipped"
    if not delivery_guard_begin(title, fingerprint, dt.date.today().isoformat()):
        return "delivery-guard-skipped"
    payload = {"appToken": token, "content": content, "contentType": 2,
               "summary": title[:100], "uids": valid, "verifyPayType": 0}
    r = requests.post(WXPUSHER_API + "/api/send/message", json=payload, timeout=90)
    j = safe_json(r)
    if j.get("code") != 1000:
        raise RuntimeError("WxPusher 返回: %s" % (j.get("msg") or j))
    records = j.get("data") or []
    if isinstance(records, dict):
        records = [records]
    ids = []
    for rec in records:
        try:
            mid = rec.get("messageContentId")
        except Exception:
            mid = None
        if mid and mid not in ids:
            ids.append(mid)
    message_id = ",".join(str(x) for x in ids) if ids else None
    try:
        dedupe = {k: v for k, v in dedupe.items() if now - float((v or {}).get("ts") or 0) < 7 * 86400}
        dedupe[fingerprint] = {"ts": now, "title": title, "messageContentId": message_id or "未返回"}
        _atomic_json_write(dedupe_path, dedupe)
    except Exception as ex:
        log.warning("推送去重记录写入失败: %s", ex)
    delivery_guard_finish(fingerprint, dt.date.today().isoformat(), message_id or "未返回")
    log.info("已定向发送给 %d 人: %s (messageContentId=%s)", len(valid), title, message_id or "未返回")
    return message_id or "未返回"


def run_dsh_weekly(config_path, dry_run=False, sunday=None, use_llm=True, force=False):
    cfg = load_config(config_path)
    target = sunday or (now8().date() - dt.timedelta(days=(now8().date().weekday() + 1) % 7))
    # 幂等：同一周已发过就跳过
    ws_path = os.path.join(BASE_DIR, "dsh_weekly_state.json")
    st = {}
    if os.path.isfile(ws_path):
        try:
            st = json.load(open(ws_path, encoding="utf-8"))
        except Exception:
            st = {}
    sent = st.get("sent") or {}
    if not force and not dry_run and target.isoformat() in sent:
        log.info("DSH 插件周报 %s 已发送过，跳过（如需重发请加 --force）", target.isoformat())
        return 0
    title, html, md, data = build_dsh_weekly(target, cfg, use_llm=use_llm)
    if dry_run:
        log.info("dry-run: DSH 插件周报已生成，未推送")
        return 0
    push_targeted(cfg, title, html, md, uid_key="__all__")
    st.setdefault("sent", {})[target.isoformat()] = {"ts": int(time.time()), "title": title}
    try:
        json.dump(st, open(ws_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    except Exception as ex:
        log.warning("DSH 周报状态保存失败: %s", ex)
    return 0


def run_dsh_daily(config_path, dry_run=False, date=None, use_llm=True, force=False):
    cfg = load_config(config_path)
    d = date or now8().date()

    # Fast path: an already-sent date is never regenerated or resent.
    history = load_dsh_history()
    sent_dates = history.get("__sent_dates__") or {}
    if not force and not dry_run and d.isoformat() in sent_dates:
        log.info("DSH 插件日报 %s 已发送过，跳过（如需重发请加 --force）", d.isoformat())
        return 0
    # 时段守卫：20:00 前不提前发（睡眠恢复等触发不应抢跑）
    if not force and date is None and now8().time() < dt.time(20, 0):
        log.info("当前 %s 未到 20:00，DSH 插件日报将在 20:00 后发送", now8().strftime("%H:%M"))
        return 0

    lock = DshDailyLock(d.isoformat())
    try:
        lock.__enter__()
    except FileExistsError:
        log.info("DSH 插件日报 %s 正在另一个进程中生成/发送，本次跳过", d.isoformat())
        return 0
    try:
        # Re-read under the lock: another process may have completed after the fast check.
        history = load_dsh_history()
        sent_dates = history.get("__sent_dates__") or {}
        if not force and not dry_run and d.isoformat() in sent_dates:
            log.info("DSH 插件日报 %s 已在并发进程发送，跳过", d.isoformat())
            return 0

        title, html, md, data = build_dsh_daily(cfg, d, history=history, use_llm=use_llm)
        if dry_run:
            log.info("dry-run: DSH 插件日报已生成，未推送")
            return 0
        message_id = push_targeted(cfg, title, html, md, uid_key="__all__")
        for p in (data.get("plugins") or []):
            history[p["repo"].lower()] = {"repo": p["repo"], "date": d.isoformat()}
        sent_dates = history.setdefault("__sent_dates__", {})
        sent_dates[d.isoformat()] = {"ts": int(time.time()), "title": title,
                                     "messageContentId": message_id}
        save_dsh_history(history)
        log.info("已记录 %s 为已发送", d.isoformat())
        return 0
    finally:
        lock.__exit__(None, None, None)

def _weekly_shot(repo):
    """周报配图：优先用日报已抓到的真实截图缓存，否则用 GitHub 社交卡片。"""
    cache_path = os.path.join(BASE_DIR, "dsh_shots_cache.json")
    if os.path.isfile(cache_path):
        try:
            cache = json.load(open(cache_path, encoding="utf-8"))
            for k, v in cache.items():
                if k.lower() == repo.lower() or repo.lower() in k.lower():
                    if v:
                        return v
        except Exception:
            pass
    return "https://opengraph.githubassets.com/1/" + repo


def build_dsh_weekly(sunday, cfg, history=None, use_llm=True):
    """DSH 插件周报：汇总本周 7 天的 DSH 日报，做去重后的 Top 榜。"""
    ws, we = week_range(sunday)
    log.info("===== 生成 DSH 插件周报 %s ~ %s =====", ws.isoformat(), we.isoformat())
    items, seen = [], set()
    for i in range(7):
        d = ws + dt.timedelta(days=i)
        p = os.path.join(OUTPUT_DIR, "dsh-%s.md" % d.isoformat())
        if not os.path.isfile(p):
            continue
        try:
            text = open(p, encoding="utf-8").read()
        except Exception:
            continue
        for m in re.finditer(r"(?ms)^### \d+\. ([^(（]+?)(?:（(.*?)）)?\s*\n(.*?)(?=^### \d+\.|\Z)", text):
            repo = m.group(1).strip()
            meta = (m.group(2) or "").strip()
            body = m.group(3)
            rows = []
            for rm in re.finditer(r"(?m)^\*\*(.+?)：\*\*\s*(.+)$", body):
                rows.append([rm.group(1).strip(), rm.group(2).strip()])
            um = re.search(r"(?m)^项目链接：\s*(https?://\S+)", body)
            if not repo or repo.lower() in seen:
                continue
            seen.add(repo.lower())
            items.append({"repo": repo, "meta": meta, "rows": rows,
                          "url": um.group(1).strip() if um else "",
                          "img": _weekly_shot(repo),
                          "date": d.isoformat()})
    if len(items) < 3:
        raise RuntimeError("本周 DSH 日报素材不足 3 个，跳过周报")
    def _weekly_rank(x):
        meta = x.get("meta") or ""
        stars = _stars_from_meta(meta)
        dm = re.search(r"下载\s*([\d,]+)", meta)
        downloads = int(dm.group(1).replace(",", "")) if dm else 0
        # Download count is the strongest usage signal; stars break ties.
        return (downloads, stars)
    items.sort(key=_weekly_rank, reverse=True)
    top = items[:10]
    data = {
        "intro": "本周共收录 %d 个 DSH 插件，以下按下载量优先、星数其次精选 Top %d。" % (len(items), len(top)),
        "plugins": top,
        "pick": "本周最值得先装：%s" % top[0]["repo"] if top else "",
        "total": len(items),
    }
    md = dsh_weekly_markdown(data, ws, we)
    html = dsh_weekly_html(data, ws, we)
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    base = "dsh-weekly-%s" % we.isoformat()
    open(os.path.join(OUTPUT_DIR, base + ".md"), "w", encoding="utf-8").write(md)
    open(os.path.join(OUTPUT_DIR, base + ".html"), "w", encoding="utf-8").write(html)
    title = "DSH插件周报 %s~%s｜本周 Top %d" % (ws.strftime("%m.%d"), we.strftime("%m.%d"), len(top))
    return title, html, md, data


def dsh_weekly_markdown(data, ws, we):
    L = ["# DSH 插件周报 · %s ~ %s" % (ws.strftime("%m.%d"), we.strftime("%m.%d")), ""]
    if data.get("intro"):
        L.append("> " + data["intro"])
        L.append("")
    for i, p in enumerate(data.get("plugins") or [], 1):
        L.append("### %d. %s（%s）" % (i, p["repo"], p.get("meta") or ""))
        for lab, txt in (p.get("rows") or []):
            L.append("**%s：** %s" % (lab, txt))
        if p.get("url"):
            L.append("项目链接：%s" % p["url"])
        L.append("")
    if data.get("pick"):
        L.append("## 本周最值得先装")
        L.append(data["pick"])
    return "\n".join(L)


def dsh_weekly_html(data, ws, we):
    """DSH 周报：深墨绿 + 金色点缀，杂志感。"""
    INK = "#17201d"
    P = []
    P.append("<div style='margin:0 auto;padding:0 0 22px;background:#f2f7f5;max-width:640px;" + FONT + "'>")
    P.append("<div style='background:linear-gradient(155deg,#07130f 0%,#0f2b22 55%,#133a2d 100%);padding:26px 20px 22px;color:#fff;'>")
    P.append("<div style='height:3px;background:linear-gradient(90deg,#c8a24a,#e8d9a8,#c8a24a);margin:-26px -20px 20px;'></div>")
    P.append("<div style='font-size:11px;letter-spacing:3px;color:#2dd4a7;font-weight:700;'>DEEPSEEK HARNESS · WEEKLY</div>")
    P.append("<div style='font-size:26px;font-weight:800;margin-top:8px;'>DSH 插件周报</div>")
    P.append("<div style='font-size:12.5px;color:#9fd9c8;margin-top:8px;'>" + esc(ws.strftime("%Y.%m.%d")) + " &nbsp;—&nbsp; " + esc(we.strftime("%Y.%m.%d")) + "</div>")
    P.append("<div style='font-size:11.5px;color:#e8d9a8;margin-top:9px;'>本周累计收录 " + str(data.get("total", 0)) + " 个插件</div>")
    P.append("</div>")
    if data.get("intro"):
        P.append("<div style='margin:15px 14px 0;background:#fff;border-left:3px solid #c8a24a;border-radius:4px;padding:14px 15px;'>")
        P.append("<div style='font-size:11px;letter-spacing:2px;color:#b08d3a;font-weight:800;margin-bottom:6px;'>本周概览</div>")
        P.append("<div style='font-size:13.5px;color:#334155;line-height:1.85;'>" + esc(data["intro"]) + "</div>")
        P.append("</div>")
    for i, p in enumerate(data.get("plugins") or [], 1):
        P.append("<div style='margin:13px 14px 0;background:#fff;border-radius:6px;padding:14px 15px;box-shadow:0 1px 3px rgba(11,31,26,.07);'>")
        P.append("<div style='display:flex;align-items:center;'>")
        P.append("<div style='font-size:20px;font-weight:800;color:#e2e8f0;margin-right:10px;min-width:32px;'>" + ("%02d" % i) + "</div>")
        P.append("<div style='flex:1;'>")
        P.append("<div style='font-size:14.5px;font-weight:800;color:" + INK + ";'>" + esc(p["repo"]) + "</div>")
        P.append("<div style='font-size:10.5px;color:#94a3a0;margin-top:3px;'>" + esc(p.get("meta") or "") + "</div>")
        P.append("</div></div>")
        if p.get("img"):
            P.append("<div style='margin-top:9px;border-radius:5px;overflow:hidden;border:1px solid #e3efeb;background:#f7fbf9;'>")
            P.append("<img src='" + esc(p["img"]) + "' style='width:100%;display:block;' />")
            P.append("</div>")
        for lab, txt in (p.get("rows") or []):
            P.append("<div style='font-size:12.5px;color:#334155;line-height:1.8;margin-top:6px;'><span style='color:#0f9b7a;font-weight:700;'>" + esc(lab) + "</span> " + esc(txt) + "</div>")
        if p.get("url"):
            P.append("<div style='margin-top:7px;'><a href='" + esc(p["url"]) + "' style='font-size:11px;color:#0f9b7a;text-decoration:none;'>插件主页 →</a></div>")
        P.append("</div>")
    if data.get("pick"):
        P.append("<div style='margin:16px 14px 0;background:linear-gradient(135deg,#fdf8ec,#f7edd4);border:1px solid #e8d9a8;border-radius:4px;padding:13px 15px;'>")
        P.append("<div style='font-size:11px;letter-spacing:2px;color:#b08d3a;font-weight:800;'>本周最值得先装</div>")
        P.append("<div style='font-size:13.5px;color:#57534e;line-height:1.8;margin-top:6px;'>" + esc(data["pick"]) + "</div>")
        P.append("</div>")
    P.append("<div style='margin:18px 14px 0;text-align:center;font-size:10.5px;color:#94a3a0;'>DSH 插件周报 · 每周日 14:00 · 仅内部订阅</div>")
    P.append("</div>")
    return "".join(P)

def process_retry_queue(config_path, dry_run=False, use_llm=True, force=False):
    """检查重试队列：到期就重试生成；超过 3 次且不是断网时发送中文提示。"""
    q = load_retry_queue()
    if not q:
        log.info("重试队列为空")
        return 0
    # 断网时不消耗重试次数，保持队列等待网络恢复
    if not check_network():
        log.warning("当前网络不可用，重试队列保留，等待网络恢复（不计入失败次数）")
        return 0
    cfg = load_config(config_path)
    now = int(time.time())
    for date_str, item in list(q.items()):
        if now < int(item.get("next_at") or 0):
            log.info("%s 未到重试时间，跳过", date_str)
            continue
        attempts = int(item.get("attempts") or 0)
        if attempts >= 3:
            if day_already_delivered(date_str):
                log.warning("%s 当天已有 AI 日报送达，跳过重复的暂缓提示", date_str)
                clear_retry(date_str)
                continue
            log.warning("%s 已重试 %d 次仍失败，发送中文提示", date_str, attempts)
            if not dry_run:
                title, md, html = render_cn_fallback(date_str)
                try:
                    # 兜底提示只发一次：用 force 绕过按日闸门，发完立刻清队列
                    ai_push_guarded(cfg, title, md, html, day=date_str, force=True)
                    clear_retry(date_str)
                    log.info("已发送中文兜底提示: %s", date_str)
                except Exception as ex:
                    log.error("发送中文提示失败: %s", ex)
                    # 发送失败时改为 24 小时后再试，避免每次运行都重发
                    fresh = load_retry_queue()
                    it = fresh.get(date_str) or item
                    it["next_at"] = int(time.time()) + 86400
                    fresh[date_str] = it
                    save_retry_queue(fresh)
            else:
                clear_retry(date_str)
            continue
        log.info("重试生成 %s（第 %d 次）…", date_str, attempts + 1)
        try:
            d = dt.date.fromisoformat(date_str)
            history = load_repo_history()
            title, md, html, md_lite, html_lite, md_path, html_path, ai_failed = build_digest_for_date(
                cfg, d, now8().date(), use_llm, dry_run, history=history)
            if ai_failed:
                mark_retry(date_str, title, attempts + 1, "AI 仍失败")
                continue
            if dry_run:
                log.info("dry-run: 重试生成成功，未推送")
                continue
            results = ai_push_guarded(cfg, title, md, html, md_lite=md_lite, html_lite=html_lite, day=date_str, force=force)
            clear_retry(date_str)
            save_repo_history(history)
            if results and all(r[1] for r in results):
                log.info("重试成功并已发送: %s", date_str)
            else:
                log.warning("重试未实际推送（已有送达或被闸门拦截）: %s", date_str)
        except Exception as ex:
            log.error("重试 %s 失败: %s", date_str, ex)
            if "网络不可用" in str(ex):
                # 断网：保持不变，稍后再试，不消耗次数
                log.warning("因网络不可用，%s 保留在队列中，稍后重试（不计数）", date_str)
                item["next_at"] = int(time.time()) + 1800
                q[date_str] = item
                save_retry_queue(q)
            else:
                mark_retry(date_str, item.get("title") or date_str, attempts + 1, str(ex))
    return 0


def main():
    ap = argparse.ArgumentParser(description="Codex 每日日报 v2（WxPusher · HTML 排版 · 补发）")
    ap.add_argument("--config", default=os.path.join(BASE_DIR, "config.json"))
    ap.add_argument("--state", default=STATE_PATH)
    ap.add_argument("--dry-run", action="store_true", help="只生成不推送")
    ap.add_argument("--test-push", action="store_true", help="发送一条测试卡片")
    ap.add_argument("--setup-wxpusher", action="store_true", help="查询关注用户并保存 UID")
    ap.add_argument("--add-topic", metavar="TOPIC_ID", help="添加主题(Topic)ID，实现多人订阅群发")
    ap.add_argument("--topic-name", default="", help="主题名称（仅记录用，可省略）")
    ap.add_argument("--show-topics", action="store_true", help="查看当前 UID 与主题配置")
    ap.add_argument("--list-subs", action="store_true", help="列出所有订阅者及其内容权限")
    ap.add_argument("--authorize-all", action="store_true", help="把当前所有订阅者加入完整版名单")
    ap.add_argument("--add-github-uid", metavar="UID_xxx", help="授权某订阅者接收 GitHub 内容")
    ap.add_argument("--remove-github-uid", metavar="UID_xxx", help="取消某订阅者的 GitHub 内容授权")
    ap.add_argument("--check-uid", metavar="UID_xxx", help="检查某 UID 是否已订阅本应用")
    ap.add_argument("--subscribe-qr", action="store_true", help="生成微信扫码订阅二维码(30天有效，自动续期)")
    ap.add_argument("--qr-days", type=int, default=30, help="二维码有效期天数(最大30)")
    ap.add_argument("--set-token", metavar="AT_xxx", help="把 WxPusher appToken 写入 config.json")
    ap.add_argument("--no-llm", action="store_true", help="不调用 AI（模板版）")
    ap.add_argument("--date", help="只生成指定日期（YYYY-MM-DD）")
    ap.add_argument("--weekly", action="store_true", help="生成并推送周报（默认本周日）")
    ap.add_argument("--weekly-sunday", help="指定周报所属周日（YYYY-MM-DD），用于补发/测试")
    ap.add_argument("--dsh-daily", action="store_true", help="生成并推送 DSH 插件日报")
    ap.add_argument("--retry-ai", action="store_true", help="处理 AI 失败重试队列")
    ap.add_argument("--force", action="store_true", help="强制重发（忽略今日已发保护）")
    ap.add_argument("--dsh-date", help="指定 DSH 插件日报日期（YYYY-MM-DD）")
    ap.add_argument("--dsh-weekly", action="store_true", help="生成并推送 DSH 插件周报")
    ap.add_argument("--dsh-sunday", help="指定 DSH 周报所属周日（YYYY-MM-DD）")
    args = ap.parse_args()
    setup_logging()
    try:
        if args.set_token:
            return set_token(args.config, args.set_token)
        if args.setup_wxpusher:
            return setup_wxpusher(args.config)
        if args.add_topic:
            return setup_topic(args.config, args.add_topic, args.topic_name)
        if args.show_topics:
            return show_topics(args.config)
        if args.list_subs:
            return list_subscribers(args.config)
        if args.authorize_all:
            return authorize_all(args.config)
        if args.add_github_uid:
            return add_github_uid(args.config, args.add_github_uid)
        if args.remove_github_uid:
            return remove_github_uid(args.config, args.remove_github_uid)
        if args.check_uid:
            return check_uid(args.config, args.check_uid)
        if args.subscribe_qr:
            return make_subscribe_qr(args.config, max(1, min(30, args.qr_days)))
        if args.test_push:
            return test_push(args.config)
        if args.retry_ai:
            return process_retry_queue(args.config, dry_run=args.dry_run, use_llm=not args.no_llm, force=args.force)
        if args.dsh_weekly or args.dsh_sunday:
            sun = dt.date.fromisoformat(args.dsh_sunday.strip()) if args.dsh_sunday else None
            return run_dsh_weekly(args.config, dry_run=args.dry_run, sunday=sun,
                                  use_llm=not args.no_llm, force=args.force)
        if args.dsh_daily:
            dsh_date = dt.date.fromisoformat(args.dsh_date.strip()) if args.dsh_date else None
            return run_dsh_daily(args.config, dry_run=args.dry_run, date=dsh_date,
                                 use_llm=not args.no_llm, force=args.force)
        if args.weekly or args.weekly_sunday:
            sun = None
            if args.weekly_sunday:
                sun = dt.date.fromisoformat(args.weekly_sunday.strip())
                if sun.weekday() != 6:
                    log.warning("指定日期 %s 不是周日，仍按该周处理", sun)
            return run_weekly(args.config, dry_run=args.dry_run, sunday=sun,
                              use_llm=not args.no_llm, force=args.force)
        only = None
        if args.date:
            only = dt.date.fromisoformat(args.date.strip())
        return run(args.config, args.state, args.dry_run, not args.no_llm, only, force=args.force)
    except Exception:
        log.error("运行失败:\n%s", traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
