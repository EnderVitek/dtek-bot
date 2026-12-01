import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

URL = "https://www.dtek-dnem.com.ua/ua/shutdowns"
QUEUE = os.environ.get("QUEUE", "14.1")
TOKEN = os.environ["TG_TOKEN"]
CHAT_ID = os.environ["TG_CHAT_ID"]
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
TZ = ZoneInfo("Europe/Kyiv")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "uk-UA,uk;q=0.9",
}


def tg(text):
    r = requests.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        json={"chat_id": CHAT_ID, "text": text},
        timeout=30,
    )
    r.raise_for_status()


def extract_json(html, marker):
    i = html.find(marker)
    if i < 0:
        return None
    j = html.find("{", i)
    obj, _ = json.JSONDecoder().raw_decode(html[j:])
    return obj


def extract_banner(html):
    parts = re.findall(
        r'class="[^"]*(?:attention|alert|warning|emergency)[^"]*"[^>]*>(.*?)</div>',
        html, flags=re.S | re.I,
    )
    text = " ".join(re.sub(r"<[^>]+>", " ", p) for p in parts)
    return re.sub(r"\s+", " ", text).strip()


def pick_queue(groups):
    for key, val in groups.items():
        if re.search(rf"(?<!\d){re.escape(QUEUE)}$", key):
            return val
    return None


def summarize_day(hours):
    off, maybe = [], []
    for h in range(1, 25):
        v = hours.get(str(h), "yes")
        s = (h - 1) * 60
        if v == "no":
            off.append((s, s + 60))
        elif v == "first":
            off.append((s, s + 30))
        elif v == "second":
            off.append((s + 30, s + 60))
        elif v in ("maybe", "mfirst", "msecond"):
            maybe.append((s, s + 60))

    def merge(iv):
        out = []
        for a, b in sorted(iv):
            if out and a <= out[-1][1]:
                out[-1] = (out[-1][0], max(out[-1][1], b))
            else:
                out.append((a, b))
        return out

    def fmt(m):
        return f"{m // 60:02d}:{m % 60:02d}"

    lines = [f"🔴 {fmt(a)}–{fmt(b)}" for a, b in merge(off)]
    lines += [f"🟡 {fmt(a)}–{fmt(b)} (можливо)" for a, b in merge(maybe)]
    return "\n".join(lines) if lines else "🟢 відключень немає"


def fetch():
    r = requests.get(URL, headers=HEADERS, timeout=40)
    r.raise_for_status()
    html = r.text
    data = None
    for marker in ("DisconSchedule.fact", "DisconSchedule.preset"):
        obj = extract_json(html, marker)
        if obj and obj.get("data"):
            data = obj["data"]
            break
    if not data:
        raise RuntimeError("не нашёл график в HTML (сайт изменился или блокирует запрос)")

    days = {}
    for ts, groups in data.items():
        q = pick_queue(groups) if isinstance(groups, dict) else None
        if q is None:
            continue
        label = (datetime.fromtimestamp(int(ts), TZ).strftime("%d.%m")
                 if ts.isdigit() else ts)
        days[label] = summarize_day(q)
    if not days:
        raise RuntimeError(f"очередь {QUEUE} не найдена в данных")
    return days, extract_banner(html)


def main():
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}

    try:
        days, banner = fetch()
    except Exception as e:
        state["fails"] = state.get("fails", 0) + 1
        print("ERROR:", e, file=sys.stderr)
        if state["fails"] == 3:
            tg(f"⚠️ Бот не може отримати графік ДТЕК вже 3 рази поспіль:\n{e}")
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1))
        return

    if state.get("fails", 0) >= 3:
        tg("✅ Зв'язок з сайтом ДТЕК відновлено.")
    state["fails"] = 0

    old_days = state.get("days")
    for day, text in days.items():
        before = (old_days or {}).get(day)
        if old_days is None:
            tg(f"📋 Черга {QUEUE}, {day}:\n{text}")
        elif before is None:
            tg(f"🆕 Черга {QUEUE}: з'явився графік на {day}:\n{text}")
        elif before != text:
            tg(f"🔄 Черга {QUEUE}: ЗМІНА графіка на {day}\n\n"
               f"Було:\n{before}\n\nСтало:\n{text}")

    b_hash = hashlib.md5(banner.encode()).hexdigest() if banner else ""
    if b_hash and b_hash != state.get("banner"):
        tg(f"🚨 Повідомлення на сайті ДТЕК (екстрені/аварійні):\n{banner[:1500]}")
    state["banner"] = b_hash

    state["days"] = days
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
