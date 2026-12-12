"""Builds the Top Goals & Skills rankings from the official YouTube Data API v3.

For each category (goals, skills) and each period (week, month, year, all)
it searches YouTube, reads real view/like counts, and keeps the 10 best
videos. Videos with Arabic commentary (Al Jazeera / beIN commentators such as
Essam Chaouali, Hafid Derradji, Raouf Khlif ...) get a ranking boost, since the
app is made first for Arabic-speaking football fans.

Output: rankings.json (consumed by the Android app). The API key is read from
the YOUTUBE_API_KEY environment variable and never written to disk.
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

API = "https://www.googleapis.com/youtube/v3/"
KEYS = [k for k in (os.environ.get("YOUTUBE_API_KEY", "").strip(), os.environ.get("YOUTUBE_API_KEY_2", "").strip())
        if re.fullmatch(r"AIza[0-9A-Za-z_\-]{35}", k)]
_key_index = 0

QUERIES = {
    "goals": [
        "أجمل الأهداف تعليق عصام الشوالي",
        "أهداف تعليق حفيظ دراجي",
        "أهداف مجنونة تعليق رؤوف خليف",
        "أجمل الأهداف بتعليق عربي جنون المعلقين",
        "best football goals",
    ],
    "skills": [
        "مهارات خرافية تعليق عصام الشوالي",
        "أجمل المراوغات والمهارات تعليق عربي",
        "best football skills dribbles",
    ],
    "freekicks": [
        "أجمل الضربات الحرة تعليق عربي",
        "best free kick goals",
    ],
    "commentary": [
        "جنون المعلقين العرب",
        "أقوى صرخات المعلقين الشوالي دراجي",
        "تعليق جنوني رؤوف خليف فارس عوض",
    ],
}

# Canonical commentator names and the spellings that identify them.
COMMENTATOR_NAMES = {
    "عصام الشوالي": ["الشوالي", "عصام", "chaouali", "chawali"],
    "حفيظ دراجي": ["دراجي", "حفيظ", "derradji", "draji"],
    "رؤوف خليف": ["رؤوف خليف", "خليف", "khlif"],
    "فارس عوض": ["فارس عوض", "fares awad"],
    "علي محمد علي": ["علي محمد علي"],
    "جواد بده": ["جواد بده"],
    "يوسف سيف": ["يوسف سيف"],
}

PERIOD_DAYS = {"week": 7, "month": 31, "year": 365, "all": None}

COMMENTATORS = [
    "الشوالي", "عصام", "دراجي", "حفيظ", "رؤوف خليف", "خليف", "فارس عوض",
    "علي محمد علي", "جواد بده", "يوسف سيف", "الخوذيري", "محمد بركات",
    "العيدروس", "الكعبي", "الجزيرة", "bein", "chaouali", "derradji",
]
ARABIC_COMMENTARY = re.compile(r"تعليق|المعلق|معلق|بصوت|" + "|".join(map(re.escape, COMMENTATORS)), re.I)
FOOTBALL_GOALS = re.compile(r"هدف|أهداف|اهداف|جول|goal|golazo|\bgol\b|\bbut\b", re.I)
FREEKICKS = re.compile(r"ضربة حرة|ضربات حرة|ضربه حره|free ?kick|tiro libre|coup franc|punizion", re.I)
FOOTBALL_SKILLS = re.compile(r"مهار|مراوغ|skill|dribbl|trick|نيمار|ميسي|رونالدو|يامال|messi|neymar|ronaldo|yamal", re.I)
EXCLUDE = re.compile(r"fifa\s?\d|efootball|pes\s?20|\bfc\s?2[4-9]\b|gameplay|roblox|minecraft|tutorial|"
                     r"how to|تعلم|شرح|بيس|فيفا|بلايستيشن|worst|fail|funny|useless|kids|children|reaction|training|"
                     r"goalkeeper|saves|freestyle|table tennis|ping pong|basketball|handball|futsal game|"
                     r"اسوأ|أسوأ|مضحك|أطفال|تمارين|حارس|تصديات", re.I)


_rate_failures = 0


def call(endpoint, **params):
    global _key_index, _rate_failures
    if _rate_failures >= 2:
        raise RuntimeError(f"{endpoint} skipped: API keys are rate limited or out of quota")
    for attempt in range(6):
        params["key"] = KEYS[_key_index]
        url = API + endpoint + "?" + urllib.parse.urlencode(params)
        try:
            with urllib.request.urlopen(url, timeout=30) as resp:
                data = json.load(resp)
            _rate_failures = 0
            return data
        except urllib.error.HTTPError as exc:
            if exc.code == 403 and _key_index + 1 < len(KEYS):
                _key_index += 1  # daily quota of this project used up: switch to the backup key
                print("switching to backup API key", file=sys.stderr)
                continue
            if exc.code == 429 and _key_index + 1 < len(KEYS):
                _key_index += 1
                print("rate limited: switching to backup API key", file=sys.stderr)
                continue
            if exc.code == 429 and attempt < 2:
                time.sleep(30 * (attempt + 1))  # per-minute rate limit: back off and retry
                continue
            if exc.code == 429:
                _rate_failures += 1  # several failures in a row: stop wasting the run, keep old lists
                raise RuntimeError(f"{endpoint} HTTP 429") from None
            if exc.code in (400, 403) or attempt == 5:
                raise RuntimeError(f"{endpoint} HTTP {exc.code}") from None
        except RuntimeError:
            raise
        except Exception as exc:  # network blips
            if attempt == 3:
                raise
            print(f"retry {endpoint}: {exc}", file=sys.stderr)
        time.sleep(3 * (attempt + 1))


def iso_duration_seconds(value):
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value or "")
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def search_ids(query, published_after):
    params = dict(part="id", q=query, type="video", order="viewCount", maxResults=50,
                  videoEmbeddable="true", safeSearch="strict", videoCategoryId="17")
    if published_after:
        params["publishedAfter"] = published_after
    if re.search(r"[\u0600-\u06FF]", query):
        params["relevanceLanguage"] = "ar"
    data = call("search", **params)
    time.sleep(1.5)  # stay well under the per-minute rate limit
    return [it["id"]["videoId"] for it in data.get("items", []) if it.get("id", {}).get("videoId")]


def video_details(ids):
    out = {}
    for i in range(0, len(ids), 50):
        chunk = ids[i:i + 50]
        data = call("videos", part="snippet,statistics,contentDetails,status", id=",".join(chunk), maxResults=50)
        for v in data.get("items", []):
            out[v["id"]] = v
    return out


def best_thumb(video_id):
    # hqdefault exists for every public video and is 480x360.
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"


def build_item(v):
    sn, st = v["snippet"], v.get("statistics", {})
    text = " ".join([sn.get("title", ""), sn.get("description", "")[:800], " ".join(sn.get("tags", [])[:30])])
    return {
        "id": v["id"],
        "title": sn.get("title", ""),
        "channel": sn.get("channelTitle", ""),
        "published": sn.get("publishedAt", ""),
        "views": int(st.get("viewCount", 0) or 0),
        "likes": int(st.get("likeCount", 0) or 0),
        "duration": iso_duration_seconds(v.get("contentDetails", {}).get("duration")),
        "thumb": best_thumb(v["id"]),
        "arabic": bool(ARABIC_COMMENTARY.search(text)),
        "commentator": detect_commentator(text),
        "_text": text,
    }


def detect_commentator(text):
    low = text.lower()
    for name, keys in COMMENTATOR_NAMES.items():
        if any(k.lower() in low for k in keys):
            return name
    return None


# Official league / broadcaster channels usually block playback in third-party apps.
BLOCKED_CHANNELS = re.compile(r"laliga|premier league|uefa|serie a|bundesliga|ligue 1|\bfifa\b|dazn|"
                              r"espn|sky sports|tnt sports|canal\+|movistar|nbc sports|cbs sports", re.I)


def relevant(item, category):
    if item["duration"] < 15 or EXCLUDE.search(item["_text"]) or BLOCKED_CHANNELS.search(item["channel"]):
        return False
    t = item["_text"]
    if category == "goals":
        return bool(FOOTBALL_GOALS.search(t))
    if category == "skills":
        return bool(FOOTBALL_SKILLS.search(t))
    if category == "freekicks":
        return bool(FREEKICKS.search(t))
    if category == "commentary":
        return item["arabic"] and bool(FOOTBALL_GOALS.search(t) or FOOTBALL_SKILLS.search(t) or item["commentator"])
    return False


def score(item):
    s = item["views"] + 20 * item["likes"]
    # Strong boost for Arabic commentary (Al Jazeera / beIN voices), without letting
    # a tiny upload outrank a world-famous clip.
    return s * 10 if item["arabic"] else s


def main():
    if not KEYS:
        sys.exit("YOUTUBE_API_KEY missing or malformed")
    now = dt.datetime.now(dt.timezone.utc)
    result = {"updated": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "source": "YouTube Data API v3", "categories": {}}
    # Raise minVersionCode in config.json to force every installed app below it to update.
    try:
        with open("config.json", encoding="utf-8") as f:
            result["minVersionCode"] = int(json.load(f).get("minVersionCode", 0))
    except Exception:
        result["minVersionCode"] = 0
    previous = {}
    if os.path.exists("rankings.json"):
        try:
            with open("rankings.json", encoding="utf-8") as f:
                previous = json.load(f).get("categories", {})
        except Exception:
            previous = {}
    only = [p for p in os.environ.get("RANK_PERIODS", "").split(",") if p]
    for category, queries in QUERIES.items():
        result["categories"][category] = {}
        for period, days in PERIOD_DAYS.items():
            if only and period not in only:
                result["categories"][category][period] = previous.get(category, {}).get(period, [])
                continue
            after = (now - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ") if days else None
            try:
                ids = []
                for q in queries:
                    for vid in search_ids(q, after):
                        if vid not in ids:
                            ids.append(vid)
                details = video_details(ids)
                items = [build_item(v) for v in details.values()
                         if v.get("status", {}).get("embeddable", True)
                         and v.get("status", {}).get("privacyStatus", "public") == "public"]
                if after:
                    items = [i for i in items if i["published"] >= after]
                items = [i for i in items if relevant(i, category)]
                items.sort(key=score, reverse=True)
                old_ranks = {v["id"]: v.get("rank", i + 1) for i, v in enumerate(previous.get(category, {}).get(period, []))}
                top = []
                for i, it in enumerate(items[:10]):
                    it.pop("_text", None)
                    it["rank"] = i + 1
                    if it["id"] in old_ranks:
                        it["prevRank"] = old_ranks[it["id"]]
                    if not it.get("commentator"):
                        it.pop("commentator", None)
                    top.append(it)
                if len(top) < 3 and previous.get(category, {}).get(period):
                    top = previous[category][period]  # keep the last good list on a thin result
                result["categories"][category][period] = top
                print(f"{category}/{period}: {len(top)} videos from {len(ids)} candidates")
            except Exception as exc:
                print(f"{category}/{period} failed: {exc}", file=sys.stderr)
                result["categories"][category][period] = previous.get(category, {}).get(period, [])
    total = sum(len(p) for c in result["categories"].values() for p in c.values())
    if total == 0:
        sys.exit("No videos ranked; keeping previous rankings.json")
    with open("rankings.json", "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    print("rankings.json written,", total, "entries")


if __name__ == "__main__":
    main()
