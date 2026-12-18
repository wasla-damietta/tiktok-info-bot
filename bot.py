#!/usr/bin/env python3
"""TikTok info bot for Telegram, made to run on GitHub Actions (no server).

Each run: read state.json -> poll getUpdates for a short while -> answer the
messages -> write state.json back (the workflow commits it, so the same update
is never answered twice).

Data comes from TikTok's public web pages (profile page + creator embed page)
read with a normal browser User-Agent. No API key, no login, no cookies.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

TOKEN = (os.environ.get("BOT_TOKEN") or "").strip()
API = "https://api.telegram.org/bot%s/" % TOKEN
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(HERE, "state.json")

DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")

POLL_BUDGET = 270          # seconds one run keeps polling, so replies are instant while it is alive
LONG_POLL = 30             # seconds Telegram holds an empty getUpdates call
MAX_POSTS = 5
SEEN_KEEP = 400

START_TEXT = """أهلاً 👋
أنا بوت معلومات تيك توك.
ابعتلي اسم حساب (مثال: nasa أو @nasa) أو لينك البروفايل، وأجبلك:
• الاسم والبايو
• المتابعين والإعجابات
• عدد الفيديوهات
• آخر المنشورات

/help للأوامر"""

HELP_TEXT = """الأوامر:
• /start — رسالة الترحيب
• /help — المساعدة
• أو ابعت اسم الحساب على طول

أمثلة:
nasa
@nasa
https://www.tiktok.com/@nasa

ملاحظة: البلد مش بيظهر للعامة من غير تسجيل دخول."""


class TikTokError(Exception):
    pass


class NotFound(TikTokError):
    pass


def log(msg):
    # Workflow logs on a public repo are public: counts and status only, never
    # usernames, chat ids or message text.
    print("[bot] %s" % msg, flush=True)


# ------------------------------------------------------------------ telegram

def tg(method, **params):
    data = json.dumps(params).encode("utf-8")
    req = urllib.request.Request(API + method, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:200]
        log("telegram %s -> http %s" % (method, e.code))
        raise TikTokError("telegram %s: %s" % (method, body))


def send_message(chat_id, text):
    res = tg("sendMessage", chat_id=chat_id, text=text[:4096],
             disable_web_page_preview=True)
    return bool(res.get("ok"))


# --------------------------------------------------------------------- state

def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        st = {}
    if not isinstance(st, dict):
        st = {}
    st["last_update_id"] = int(st.get("last_update_id") or 0)
    if not isinstance(st.get("seen"), list):
        st["seen"] = []
    return st


def save_state(st):
    # Heartbeat: a commit at least every ~20 days keeps the scheduled workflow
    # from being disabled for repository inactivity.
    now = int(time.time())
    if now - int(st.get("heartbeat") or 0) > 20 * 86400:
        st["heartbeat"] = now
    st["seen"] = [str(x) for x in st["seen"][-SEEN_KEEP:]]
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")


# -------------------------------------------------------------------- tiktok

def http_get(url, ua=DESKTOP_UA, timeout=25):
    req = urllib.request.Request(url, headers={
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "identity",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def script_json(html, script_id):
    m = re.search(r'<script id="%s"[^>]*>(.*?)</script>' % re.escape(script_id), html, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


def normalize_username(text):
    t = (text or "").strip()
    m = re.search(r'tiktok\.com/@([A-Za-z0-9._]+)', t, re.I)
    if m:
        t = m.group(1)
    t = t.lstrip("@").strip()
    if not re.fullmatch(r"[A-Za-z0-9._]{1,24}", t):
        return None
    return t


def fetch_profile(username):
    url = "https://www.tiktok.com/@%s?lang=en" % urllib.parse.quote(username)
    html = http_get(url)
    data = script_json(html, "__UNIVERSAL_DATA_FOR_REHYDRATION__")
    if not data:
        # No payload: TikTok served a bot/captcha page or an error page.
        raise TikTokError("blocked")
    detail = (data.get("__DEFAULT_SCOPE__") or {}).get("webapp.user-detail") or {}
    code = detail.get("statusCode")
    info = detail.get("userInfo") or {}
    user = info.get("user") or {}
    if code == 10221 or not user:
        raise NotFound("not_found")
    stats = info.get("stats") or {}
    return {
        "username": user.get("uniqueId") or username,
        "nickname": user.get("nickname") or "",
        "bio": (user.get("signature") or "").strip(),
        "verified": bool(user.get("verified")),
        "private": bool(user.get("privateAccount")),
        "followers": int(stats.get("followerCount") or 0),
        "following": int(stats.get("followingCount") or 0),
        "likes": int(stats.get("heartCount") or stats.get("heart") or 0),
        "videos": int(stats.get("videoCount") or 0),
        "link": (user.get("bioLink") or {}).get("link") or "",
        "url": "https://www.tiktok.com/@%s" % (user.get("uniqueId") or username),
        "language": user.get("language") or "",
        "created": int(user.get("createTime") or 0),
        "download": user.get("downloadSetting"),
        "duet": user.get("duetSetting"),
        "stitch": user.get("stitchSetting"),
        "comment": user.get("commentSetting"),
        "shop": bool((user.get("commerceUserInfo") or {}).get("commerceUser")) or bool(user.get("ttSeller")),
    }


def fetch_posts(username):
    """Latest public videos from the creator embed page (no login needed)."""
    url = "https://www.tiktok.com/embed/@%s" % urllib.parse.quote(username)
    try:
        html = http_get(url, ua=MOBILE_UA)
    except Exception:
        return []
    data = script_json(html, "__FRONTITY_CONNECT_STATE__")
    if not data:
        return []
    found = []

    def walk(node):
        if len(found) >= MAX_POSTS:
            return
        if isinstance(node, dict):
            if "authorUniqueId" in node and "playCount" in node and node.get("id"):
                found.append(node)
                return
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    posts = []
    for p in found[:MAX_POSTS]:
        desc = " ".join((p.get("desc") or "").split())
        posts.append({
            "id": p.get("id"),
            "desc": desc,
            "views": int(p.get("playCount") or 0),
            "url": "https://www.tiktok.com/@%s/video/%s" % (username, p.get("id")),
        })
    return posts


COUNTRY_AR = {
    "EG": "مصر", "SA": "السعودية", "AE": "الإمارات", "KW": "الكويت", "QA": "قطر",
    "BH": "البحرين", "OM": "عمان", "JO": "الأردن", "LB": "لبنان", "SY": "سوريا",
    "IQ": "العراق", "MA": "المغرب", "DZ": "الجزائر", "TN": "تونس", "LY": "ليبيا",
    "SD": "السودان", "YE": "اليمن", "PS": "فلسطين", "US": "أمريكا", "GB": "بريطانيا",
    "DE": "ألمانيا", "FR": "فرنسا", "IT": "إيطاليا", "ES": "إسبانيا", "TR": "تركيا",
    "IN": "الهند", "CA": "كندا", "AU": "أستراليا", "BR": "البرازيل", "JP": "اليابان",
    "KR": "كوريا الجنوبية", "CN": "الصين", "RU": "روسيا", "NL": "هولندا",
    "SE": "السويد", "ID": "إندونيسيا", "PK": "باكستان", "NG": "نيجيريا",
    "KE": "كينيا", "MX": "المكسيك", "AR": "الأرجنتين", "PT": "البرتغال",
}


def flag(code):
    code = (code or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", code):
        return ""
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in code)


def created_date(ts):
    try:
        return datetime.utcfromtimestamp(int(ts)).strftime("%Y-%m-%d")
    except Exception:
        return ""


def setting_label(v):
    """TikTok's own flags: 0 = everyone, 1 = friends, anything else = off."""
    if v is None:
        return "مش معروف"
    if v == 0:
        return "مسموح للكل"
    if v == 1:
        return "الأصدقاء بس"
    return "مقفول (%s)" % v


def email_from(text):
    m = re.search(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", text or "")
    return m.group(0) if m else ""


def country_label(code):
    code = (code or "").strip().upper()
    if not code:
        return None
    name = COUNTRY_AR.get(code)
    return "%s (%s)" % (code, name) if name else code


def fetch_region(username, video_id):
    """TikTok's recorded region for the account, from a public video page.

    The profile page only carries the *viewer's* region, and /api/user/detail
    answers empty without a browser signature, so this reads the newest video's
    itemStruct.locationCreated: the region TikTok itself stores for the account.
    """
    if not video_id:
        return None
    url = "https://www.tiktok.com/@%s/video/%s?lang=en" % (
        urllib.parse.quote(username), urllib.parse.quote(str(video_id)))
    try:
        html = http_get(url)
    except Exception:
        return None
    data = script_json(html, "__UNIVERSAL_DATA_FOR_REHYDRATION__")
    if not data:
        return None
    scope = data.get("__DEFAULT_SCOPE__") or {}
    item = ((scope.get("webapp.video-detail") or {}).get("itemInfo") or {}).get("itemStruct") or {}
    code = item.get("locationCreated")
    if isinstance(code, str) and re.fullmatch(r"[A-Za-z]{2}", code.strip()):
        return code.strip().upper()
    return None


def human(n):
    n = int(n or 0)
    if n >= 1_000_000_000:
        return "%.1fB" % (n / 1_000_000_000)
    if n >= 1_000_000:
        return "%.1fM" % (n / 1_000_000)
    if n >= 1_000:
        return "%.1fK" % (n / 1_000)
    return str(n)


def profile_message(p, posts, region=None):
    lines = []
    code = (region or "").strip().upper()
    country = country_label(code)
    if country:
        name_ar = COUNTRY_AR.get(code)
        lines.append("🌍 البلد: %s" % (
            "%s %s (%s)" % (name_ar, flag(code), code) if name_ar else "%s %s" % (code, flag(code))))
    else:
        lines.append("🌍 البلد: مش ظاهر من الصفحة العامة")
    title = "📊 @%s" % p["username"]
    if p["verified"]:
        title += " ✅"
    lines.append(title)
    if p["nickname"] and p["nickname"].lower() != p["username"].lower():
        lines.append("👤 الاسم: %s" % p["nickname"])
    if p["bio"]:
        bio = p["bio"]
        if len(bio) > 220:
            bio = bio[:217] + "..."
        lines.append("📝 البايو: %s" % bio)
    mail = email_from(p["bio"])
    if mail:
        lines.append("📧 الإيميل في البايو: %s" % mail)
    if p.get("language"):
        lines.append("🗣 اللغة: %s" % p["language"])
    if p.get("created"):
        lines.append("📅 الحساب اتعمل: %s" % created_date(p["created"]))
    lines.append("👥 المتابعين: %s" % human(p["followers"]))
    lines.append("❤️ الإعجابات: %s" % human(p["likes"]))
    lines.append("🎬 الفيديوهات: %s" % human(p["videos"]))
    if p["following"]:
        lines.append("➡️ بيتابع: %s" % human(p["following"]))
    lines.append("🔒 الحساب: %s" % ("خاص" if p["private"] else "عام"))
    lines.append("⬇️ التحميل: %s" % setting_label(p.get("download")))
    lines.append("🎭 الدويتو: %s" % setting_label(p.get("duet")))
    lines.append("✂️ الستيتش: %s" % setting_label(p.get("stitch")))
    lines.append("💬 التعليقات: %s" % setting_label(p.get("comment")))
    lines.append("🛒 متجر/بائع: %s" % ("آه" if p.get("shop") else "لأ"))
    if p["link"]:
        lines.append("🔗 لينك في البايو: %s" % p["link"])
    lines.append("🔗 الحساب: %s" % p["url"])
    if posts:
        lines.append("")
        lines.append("آخر المنشورات:")
        for i, v in enumerate(posts, 1):
            desc = v["desc"] or "(من غير وصف)"
            if len(desc) > 90:
                desc = desc[:87] + "..."
            lines.append("%d) %s\n   👁 %s مشاهدة — %s" % (i, desc, human(v["views"]), v["url"]))
    else:
        lines.append("")
        lines.append("آخر المنشورات: مش ظاهرة دلوقتي")
    return "\n".join(lines)


# -------------------------------------------------------------------- update

def handle_text(chat_id, text):
    t = (text or "").strip()
    low = t.lower()
    if low.startswith("/start"):
        send_message(chat_id, START_TEXT)
        return
    if low.startswith("/help"):
        send_message(chat_id, HELP_TEXT)
        return
    if low.startswith("/"):
        send_message(chat_id, "الأمر ده مش موجود. ابعت /help.")
        return
    username = normalize_username(t)
    if not username:
        send_message(chat_id, "ابعتلي اسم حساب تيك توك صح، مثال: nasa")
        return
    send_message(chat_id, "ثانية، بجيب بيانات @%s ..." % username)
    try:
        profile = fetch_profile(username)
    except NotFound:
        send_message(chat_id, "الحساب @%s مش موجود على تيك توك." % username)
        return
    except Exception as e:
        log("profile fetch failed: %s" % type(e).__name__)
        send_message(chat_id, "تيك توك مردّش دلوقتي. جرّب تاني بعد شوية.")
        return
    posts = fetch_posts(profile["username"])
    region = fetch_region(profile["username"], posts[0]["id"] if posts else None)
    send_message(chat_id, profile_message(profile, posts, region))
    log("answered one profile lookup (posts=%d)" % len(posts))


def process(update, st):
    uid = update.get("update_id")
    msg = update.get("message") or update.get("edited_message") or {}
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    text = msg.get("text") or ""
    if chat_id and text:
        try:
            handle_text(chat_id, text)
        except Exception as e:
            log("handler error: %s" % type(e).__name__)
    st["last_update_id"] = max(st["last_update_id"], int(uid or 0))
    if uid is not None:
        st["seen"].append(str(uid))


def probe_alt_sources(username):
    """Log which public TikTok sources answer from this machine (Actions runner)."""
    u = urllib.parse.quote(username)
    for name, url in [
        ("tikwm", "https://tikwm.com/api/user/info?unique_id=%s" % u),
        ("oembed", "https://www.tiktok.com/oembed?url=https://www.tiktok.com/@%s" % u),
    ]:
        try:
            body = http_get(url)
        except Exception as e:
            log("probe %s: failed %s" % (name, type(e).__name__))
            continue
        keys = [k for k in ("region", "language", "createTime", "verified", "uniqueId", "followerCount")
                if '"%s"' % k in body]
        log("probe %s: len=%d keys=%s" % (name, len(body), ",".join(keys) or "none"))


def selftest(username):
    """Fetch one profile and log counts only (no usernames, no chat), then stop."""
    probe_alt_sources(username)
    profile = fetch_profile(username)
    posts = fetch_posts(profile["username"])
    region = fetch_region(profile["username"], posts[0]["id"] if posts else None)
    log("selftest ok: followers=%d videos=%d posts=%d region=%s lang=%s created=%s shop=%s"
        % (profile["followers"], profile["videos"], len(posts), region or "none",
           profile.get("language") or "-", created_date(profile.get("created")) or "-",
           profile.get("shop")))
    return 0


def main():
    if os.environ.get("SELFTEST"):
        return selftest(os.environ["SELFTEST"].strip())
    if not TOKEN:
        print("BOT_TOKEN is missing", file=sys.stderr)
        return 2
    try:
        me = tg("getMe")
        if not me.get("ok"):
            print("getMe failed", file=sys.stderr)
            return 3
    except Exception as e:
        print("getMe error: %s" % type(e).__name__, file=sys.stderr)
        return 3
    log("token ok")

    st = load_state()
    started = time.time()
    answered = 0
    while time.time() - started < POLL_BUDGET:
        try:
            res = tg("getUpdates", offset=st["last_update_id"] + 1,
                     timeout=LONG_POLL, limit=50,
                     allowed_updates=["message", "edited_message"])
        except Exception as e:
            log("getUpdates error: %s" % type(e).__name__)
            time.sleep(3)
            continue
        updates = res.get("result") or []
        if not updates:
            # Nothing waiting: keep the run alive and listening until the budget
            # is spent, so a reply never waits for the next run to start.
            continue
        for update in updates:
            uid = str(update.get("update_id"))
            if uid in st["seen"]:
                st["last_update_id"] = max(st["last_update_id"], int(update.get("update_id") or 0))
                continue
            process(update, st)
            answered += 1
        save_state(st)
    save_state(st)
    log("run done, handled=%d" % answered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
