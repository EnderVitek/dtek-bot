import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

URL = "https://www.dtek-dnem.com.ua/ua/shutdowns"
QUEUE = os.environ.get("QUEUE", "14.1")
TOKEN = os.environ["TG_TOKEN"]
CHAT_ID = os.environ["TG_CHAT_ID"]
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
TZ = ZoneInfo("Europe/Kyiv")
REMIND_MIN = 30

MONTHS = ["січня", "лютого", "березня", "квітня", "травня", "червня",
          "липня", "серпня", "вересня", "жовтня", "листопада", "грудня"]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "uk-UA,uk;q=0.9",
}

# Категорії: ключ -> (слова для пошуку, іконка, назва, слово при завершенні)
CATEGORIES = {
    "emergency": (("екстрен",), "🚨", "ЕКСТРЕНІ ВІДКЛЮЧЕННЯ", "СКАСОВАНО"),
    "accident": (("аварій",), "⚠️", "АВАРІЙНІ ВІДКЛЮЧЕННЯ", "ЗАВЕРШЕНО"),
    "repair": (("ремонт",), "🔧", "РЕМОНТНІ РОБОТИ", "ЗАВЕРШЕНО"),
}
GENERAL_WORDS = ("відключен", "вимкнен", "знеструмлен")


def pretty(ts):
    d = datetime.fromtimestamp(ts, TZ)
    return f"{d.day} {MONTHS[d.month - 1]} {d.year}"


def tg(text):
    for chat in CHAT_ID.split(","):
        chat = chat.strip()
        if not chat:
            continue
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                json={"chat_id": chat, "text": text, "parse_mode": "HTML"},
                timeout=30,
            )
            r.raise_for_status()
        except Exception as e:
            print(f"send to {chat} failed:", e, file=sys.stderr)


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


def classify(text):
    """Розкладає текст плашки на загальне повідомлення і категорії."""
    sentences = re.split(r"(?<=[.!?])\s+", text)
    cats = {k: [] for k in CATEGORIES}
    general = []
    for s in sentences:
        low = s.lower()
        hit = False
        for k, (words, _, _, _) in CATEGORIES.items():
            if any(w in low for w in words):
                cats[k].append(s)
                hit = True
        if not hit and any(w in low for w in GENERAL_WORDS):
            general.append(s)
    general_text = " ".join(general).replace(" електроенергії", "").strip()
    return general_text, {k: " ".join(v).strip() for k, v in cats.items()}


def pick_queue(groups):
    for key, val in groups.items():
        if re.search(rf"(?<!\d){re.escape(QUEUE)}$", key):
            return val
    return None


def merge(iv):
    out = []
    for a, b in sorted(iv):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def parse_day(hours):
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
    return merge(off), merge(maybe)


def summarize(off, maybe):
    def fmt(m):
        return f"{m // 60:02d}:{m % 60:02d}"

    lines = [f"🔴 {fmt(a)}–{fmt(b)}" for a, b in off]
    lines += [f"🟡 {fmt(a)}–{fmt(b)} (можливо)" for a, b in maybe]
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
    events = []
    horizon = None
    for ts, groups in data.items():
        q = pick_queue(groups) if isinstance(groups, dict) else None
        if q is None:
            continue
        off, maybe = parse_day(q)
        if ts.isdigit():
            label = pretty(int(ts))
            base = datetime.fromtimestamp(int(ts), TZ).replace(
                hour=0, minute=0, second=0, microsecond=0)
            for a, b in off:
                events.append((base + timedelta(minutes=a),
                               base + timedelta(minutes=b)))
            end = base + timedelta(days=1)
            horizon = end if horizon is None else max(horizon, end)
        else:
            label = ts
        days[label] = summarize(off, maybe)
    if not days:
        raise RuntimeError(f"очередь {QUEUE} не найдена в данных")
    return days, extract_banner(html), merge(events), horizon


def main():
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}

    try:
        days, banner_raw, events, horizon = fetch()
    except Exception as e:
        state["fails"] = state.get("fails", 0) + 1
        print("ERROR:", e, file=sys.stderr)
        if state["fails"] == 3:
            tg(f"⚠️ Бот не може отримати графік ДТЕК вже 3 рази поспіль:\n{escape(str(e))}")
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1))
        return

    if state.get("fails", 0) >= 3:
        tg("✅ Зв'язок з сайтом ДТЕК відновлено.")
    state["fails"] = 0

    # Зміни в графіку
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

    # Плашка на сайті: загальне повідомлення + екстрені / аварійні / ремонтні
    general, cats = classify(banner_raw)

    g_hash = hashlib.md5(general.encode()).hexdigest() if general else ""
    if g_hash and g_hash != state.get("banner"):
        tg(f"🚨 <b>Повідомлення на сайті ДТЕК:</b>\n{escape(general[:1500])}")
    state["banner"] = g_hash

    old_cats = state.get("cats", {})
    for key, text in cats.items():
        old = old_cats.get(key, "")
        _, icon, title, done = CATEGORIES[key]
        if text and text != old:
            tg(f"{icon} <b>ДТЕК: {title}</b>\n\n{escape(text[:1500])}")
        elif old and not text:
            tg(f"✅ <b>ДТЕК: {title} {done}</b>\n\n"
               f"Слідкуйте за актуальними графіками відключень.")
    state["cats"] = cats

    # Нагадування і «світло вимкнули»
    now = datetime.now(TZ)
    sent = [k for k in state.get("sent", [])
            if datetime.fromisoformat(k.split("|", 1)[1]) > now - timedelta(days=1)]

    def hm(t):
        return "24:00" if (t.hour == 0 and t.minute == 0) else t.strftime("%H:%M")

    for start, end in events:
        since = (now - start).total_seconds() / 60
        key = f"start|{start.isoformat()}"
        if 0 <= since <= 20 and now < end and key not in sent:
            tg(f"🪫 ЕнергоВася вкрав світло (з {hm(start)} до {hm(end)})")
            sent.append(key)

        for kind, t in (("off", start), ("on", end)):
            if kind == "on" and horizon and end >= horizon:
                continue
            minutes = (t - now).total_seconds() / 60
            key = f"{kind}|{t.isoformat()}"
            if 0 < minutes <= REMIND_MIN and key not in sent:
                n = max(1, round(minutes))
                if kind == "off":
                    tg(f"⏳ Через ~{n} хв відключення світла (о {t.strftime('%H:%M')})")
                else:
                    tg(f"💡 Через ~{n} хв світло має з'явитися (о {t.strftime('%H:%M')})")
                sent.append(key)
    state["sent"] = sent

    state["days"] = days
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
