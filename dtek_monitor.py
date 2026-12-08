#!/usr/bin/env python3
"""Моніторинг відключень ДТЕК (Дніпровські електромережі) -> Telegram.

Що надсилає:
  * поточне відключення за адресою (аварійне / стабілізаційне) і зміну його стану;
  * погодинний графік черги на сьогодні й завтра — щоразу, коли ДТЕК його змінює.

Змінні середовища (GitHub Secrets):
  TELEGRAM_TOKEN, TELEGRAM_CHAT_ID   — бот і ваш chat_id
  ADDRESSES                          — JSON-список адрес (див. нижче)
  STATE_URL, STATE_KEY               — веб-додаток Google Apps Script, де зберігається стан
                                       (якщо не задані — стан у файлі state.json поруч)
  MAX_GUESTS                         — скільки гостей може підключитися через /start (за замовч. 1)

ADDRESSES, у кожному об'єкті:
  label, city, street, house           — обов'язково
  to: "owner" | "guest" | "all"        — кому слати (за замовчуванням owner)
  guest_label                          — підпис для гостя (якщо відрізняється)
  group                                — черга, напр. "GPV2.1" (необов'язково: бот визначає сам)
"""
import argparse
import hashlib
import json
import re
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

BASE = "https://www.dtek-dnem.com.ua"
PAGE_URL = f"{BASE}/ua/shutdowns"
AJAX_URL = f"{BASE}/ua/ajax"
STATE_FILE = Path(__file__).with_name("state.json")
STATE_URL = os.environ.get("STATE_URL", "").strip()
STATE_KEY = os.environ.get("STATE_KEY", "").strip()
# Запит «поточний стан» від користувачів (chat_id через кому) — передає Apps Script.
STATUS_FOR = [c.strip() for c in os.environ.get("STATUS_FOR", "").split(",") if c.strip()]
KYIV = ZoneInfo("Europe/Kyiv")

JS_POST = """
async ({url, body, token}) => {
  const r = await fetch(url, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
      'X-Requested-With': 'XMLHttpRequest',
      'X-CSRF-Token': token,
    },
    body,
  });
  return await r.json();
}
"""

# Графік погодинних відключень, який сайт вбудовує у сторінку.
JS_FACT = """
() => {
  try {
    if (typeof DisconSchedule !== 'undefined' && DisconSchedule && DisconSchedule.fact) {
      return DisconSchedule.fact;
    }
  } catch (e) {}
  return null;
}
"""

# Значення клітинки графіка -> (світло в 1-й половині години, світло в 2-й половині)
HALF = {
    "yes": (1, 1),
    "no": (0, 0),
    "first": (0, 1),     # світла не буде перші 30 хв
    "second": (1, 0),    # світла не буде другі 30 хв
    "maybe": (0, 0),
    "mfirst": (0, 1),
    "msecond": (1, 0),
}


# ---------- Telegram ----------

def tg_api(method: str, params: dict | None = None, timeout: int = 30) -> dict:
    token = os.environ["TELEGRAM_TOKEN"]
    data = urllib.parse.urlencode(params or {}).encode()
    with urllib.request.urlopen(
        f"https://api.telegram.org/bot{token}/{method}", data=data, timeout=timeout
    ) as r:
        return json.loads(r.read().decode())


def tg_send(chat_id: str, text: str, html: bool = False) -> None:
    params = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": "true"}
    if html:
        params["parse_mode"] = "HTML"
    tg_api("sendMessage", params)


def poll_start(state: dict, owner: str) -> None:
    """Реєструє людей, які натиснули Start у боті (гості)."""
    guests = state.setdefault("_guests", {})
    max_guests = int(os.environ.get("MAX_GUESTS", "1"))
    params = {"timeout": 0, "allowed_updates": json.dumps(["message"])}
    if state.get("_tg_offset"):
        params["offset"] = state["_tg_offset"]
    res = tg_api("getUpdates", params)
    for u in res.get("result", []):
        state["_tg_offset"] = max(state.get("_tg_offset", 0), u["update_id"] + 1)
        m = u.get("message") or {}
        text = (m.get("text") or "").strip()
        cid = str((m.get("chat") or {}).get("id", ""))
        if not cid or cid == owner or not text.startswith("/start") or cid in guests:
            continue
        name = (m.get("from") or {}).get("first_name") or cid
        if len(guests) < max_guests:
            guests[cid] = {"name": name}
            try:
                tg_send(owner, f"👤 До бота підключився користувач: {name} (id {cid})")
            except Exception:
                pass
        else:
            try:
                tg_send(cid, "Цей бот приватний.")
            except Exception:
                pass


def recipients(a: dict, owner: str, guests: dict) -> list:
    to = a.get("to", "owner")
    r = []
    if to in ("owner", "all"):
        r.append(owner)
    if to in ("guest", "all"):
        r.extend(guests.keys())
    return r


# ---------- DTEK ----------

def ajax(page, token: str, fields: dict) -> dict:
    body = urllib.parse.urlencode(fields)
    return page.evaluate(JS_POST, {"url": AJAX_URL, "body": body, "token": token})


def open_site(p):
    """Відкриває сторінку й бере CSRF-токен. Сайт може перенаправляти під час
    перевірки захисту, тому читання токена повторюється кілька разів."""
    browser = p.chromium.launch(headless=True)
    ctx = browser.new_context(
        locale="uk-UA",
        timezone_id="Europe/Kyiv",
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
    )
    page = ctx.new_page()
    last_err = None
    for _attempt in range(3):
        try:
            page.goto(PAGE_URL, wait_until="load", timeout=60000)
        except Exception as e:  # noqa: BLE001
            last_err = e
            page.wait_for_timeout(3000)
            continue
        for _ in range(8):
            try:
                page.wait_for_load_state("load", timeout=15000)
                token = page.evaluate(
                    "document.querySelector('meta[name=\"csrf-token\"]')?.content || ''"
                )
            except Exception as e:  # noqa: BLE001  (навігація під час перевірки захисту)
                last_err = e
                page.wait_for_timeout(2000)
                continue
            if token:
                return browser, page, token
            page.wait_for_timeout(2000)
        page.wait_for_timeout(3000)
    browser.close()
    raise RuntimeError(f"Не вдалося отримати доступ до сайту: {str(last_err)[:200]}")


def get_house(page, token, city, street):
    return ajax(
        page,
        token,
        {
            "method": "getHomeNum",
            "data[0][name]": "city",
            "data[0][value]": city,
            "data[1][name]": "street",
            "data[1][value]": street,
        },
    )


def get_fact(page):
    try:
        fact = page.evaluate(JS_FACT)
    except Exception:  # noqa: BLE001
        return None
    return fact if isinstance(fact, dict) and fact.get("data") else None


def parse_dt(s: str):
    """Формат сайту: '19:10 03.12.2026'."""
    try:
        return datetime.strptime(s.strip(), "%H:%M %d.%m.%Y").replace(tzinfo=KYIV)
    except Exception:
        return None


def fmt_time(dt: datetime, now: datetime) -> str:
    t = dt.strftime("%H:%M")
    return t if dt.date() == now.date() else f"{t} ({dt.strftime('%d.%m')})"


def humanize(resp: dict, house: str, label: str) -> str:
    info = (resp.get("data") or {}).get(house)
    if not info:
        return f"❔ {label}\nБудинок не знайдено у відповіді сайту (перевірте назву вулиці/номер)."

    kind = str(info.get("sub_type") or info.get("type") or "").strip()
    start = parse_dt(str(info.get("start_date") or ""))
    end = parse_dt(str(info.get("end_date") or ""))

    if not kind and not start:
        return f"🟢 {label}\nЗараз відключень немає."

    now = datetime.now(KYIV)
    lines = []
    if start and end:
        period = f"з {fmt_time(start, now)} до {fmt_time(end, now)}"
        if now < start:
            head, what = "🟡", "Заплановано відключення"
        elif now <= end:
            head, what = "🔴", "Світла немає"
        else:
            head, what = "🟢", "Відключення завершилось"
        lines.append(f"{head} {label}")
        lines.append(f"{what}: {period}")
    else:
        lines.append(f"🔴 {label}")
        lines.append("Відключення (час уточнюється)")
    if kind:
        lines.append(f"Причина: {kind}")
    return "\n".join(lines)


def fingerprint(resp: dict, house: str) -> str:
    """Відбиток = дані сайту + обчислений стан (🟡/🔴/🟢), щоб бот повідомляв і тоді,
    коли запис на сайті той самий, але відключення вже почалось чи закінчилось."""
    info = (resp.get("data") or {}).get(house)
    status = humanize(resp, house, "").split("\n")[0]
    return hashlib.sha256(
        json.dumps([info, status], sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def find_group(resp: dict, house: str):
    info = (resp.get("data") or {}).get(house) or {}
    for g in info.get("sub_type_reason") or []:
        if str(g).startswith("GPV"):
            return str(g)
    return None


def outage_intervals(day: dict) -> list:
    """Клітинки графіка (ключі '1'..'24' = години 00-01..23-24) -> інтервали без світла."""
    slots = []
    for h in range(1, 25):
        v = str(day.get(str(h), day.get(h, "yes")))
        slots.extend(HALF.get(v, (0, 0)))
    res, i = [], 0
    while i < 48:
        if slots[i] == 0:
            j = i
            while j < 48 and slots[j] == 0:
                j += 1
            res.append((i * 30, j * 30))
            i = j
        else:
            i += 1
    return res


def hm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def schedule_map(fact: dict, group: str, now: datetime) -> dict:
    """{'2026-12-05': '07:00–10:30, 16:00–20:30' або ''} для сьогодні й наступних днів."""
    out = {}
    for k, groups in (fact.get("data") or {}).items():
        try:
            d = datetime.fromtimestamp(int(k), KYIV).date()
        except Exception:  # noqa: BLE001
            continue
        if d < now.date() or not isinstance(groups, dict) or group not in groups:
            continue
        iv = outage_intervals(groups[group] or {})
        out[d.isoformat()] = ", ".join(f"{hm(a)}–{hm(b)}" for a, b in iv)
    return dict(sorted(out.items()))


def schedule_text(smap: dict, label: str, group: str, fact: dict, now: datetime) -> str:
    lines = [f"📅 <b>{esc(label)}</b> — графік змінився, черга {group.replace('GPV', '')}"]
    for iso, iv in smap.items():
        d = datetime.fromisoformat(iso).date()
        name = day_word(d, now)
        name = name[0].upper() + name[1:]
        if iv:
            lines.append(f"{name}: без світла {iv}")
        else:
            lines.append(f"{name}: відключень за графіком немає 🟢")
    if fact.get("update"):
        lines.append(f"Оновлено ДТЕК: {esc(fact['update'])}")
    return "\n".join(lines)


# ---------- повідомлення у форматі «поточний стан» ----------

MONTHS = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня",
          "серпня", "вересня", "жовтня", "листопада", "грудня"]
SEND_IMAGES = os.environ.get("SEND_IMAGES", "0") == "1"  # картинка дня вимкнена
REMIND_MIN = int(os.environ.get("REMIND_MIN", "30"))  # за скільки хв попереджати


def esc(s) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def day_word(d, now: datetime) -> str:
    delta = (d - now.date()).days
    word = "сьогодні" if delta == 0 else "завтра" if delta == 1 else ""
    return f"{word} {d.day:02d} {MONTHS[d.month - 1]}".strip()


def dur(minutes: float) -> str:
    m = max(0, int(round(minutes)))
    h, m = divmod(m, 60)
    if h and m:
        return f"{h} год {m} хв"
    return f"{h} год" if h else f"{m} хв"


def hhmm(dt: datetime, now: datetime) -> str:
    t = dt.strftime("%H:%M")
    if dt.date() == now.date() or (t == "00:00" and (dt.date() - now.date()).days == 1):
        return t
    return f"{t} ({day_word(dt.date(), now)})"


def schedule_intervals(fact: dict, group: str, now: datetime) -> list:
    """Інтервали без світла за графіком як (початок, кінець), злиті через північ."""
    ivs = []
    for k, groups in (fact.get("data") or {}).items():
        try:
            d = datetime.fromtimestamp(int(k), KYIV)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(groups, dict) or group not in groups:
            continue
        base = datetime(d.year, d.month, d.day, tzinfo=KYIV)
        for a, b in outage_intervals(groups[group] or {}):
            ivs.append([base + timedelta(minutes=a), base + timedelta(minutes=b)])
    ivs.sort()
    merged = []
    for s, e in ivs:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(s, e) for s, e in merged if e > now]


def address_block(resp: dict, house: str, label: str, fact, group, now: datetime) -> str:
    info = (resp.get("data") or {}).get(house)
    title = f"<b>{esc(label)}</b>"
    if info is None:
        return f"❔ {title}\nБудинок не знайдено у відповіді сайту (перевірте назву вулиці/номер)."

    start = parse_dt(str(info.get("start_date") or ""))
    end = parse_dt(str(info.get("end_date") or ""))
    kind = str(info.get("sub_type") or "").strip()
    ivs = schedule_intervals(fact, group, now) if (fact and group) else []

    lines = []
    off_until = None
    if start and end and start <= now <= end:            # сайт: світла немає зараз
        off_until = end
        lines += [f"🔴 {title}", "Зараз світла <b>НЕМАЄ</b>."]
        if kind:
            lines.append(f"Причина: {esc(kind)}")
    else:
        sched_now = next(((s, e) for s, e in ivs if s <= now < e), None)
        if sched_now:                                     # графік: зараз має бути відключення
            off_until = sched_now[1]
            lines += [f"🔴 {title}", "За графіком зараз світла <b>НЕМАЄ</b>."]
        else:
            lines += [f"🟢 {title}", "Зараз відключень <b>НЕМАЄ</b>."]

    if off_until:
        lines.append(f"Світло має з'явитися о {hhmm(off_until, now)} — ще <b>{dur((off_until - now).total_seconds() / 60)}</b>")
        after = off_until
    else:
        after = now

    # наступне відключення: найближче з графіка або запланованого на сайті
    candidates = [(s, e) for s, e in ivs if s > after]
    if start and end and start > after:
        candidates.append((start, end))
    nxt = min(candidates) if candidates else None

    if nxt:
        s, e = nxt
        if not off_until:
            lines.append(f"Світло має бути ще <b>{dur((s - now).total_seconds() / 60)}</b> до {s:%H:%M}")
        lines.append(
            f"Наступне відключення {day_word(s.date(), now)}: о {s:%H:%M} "
            f"на <b>{dur((e - s).total_seconds() / 60)}</b> до {hhmm(e, now)}"
        )
    elif fact and group:
        lines.append("Наступних відключень за графіком немає.")

    if fact and group:
        smap = schedule_map(fact, group, now)
        if smap:
            lines += ["", f"📅 графік, черга {group.replace('GPV', '')}"]
            for iso, iv in smap.items():
                d = datetime.fromisoformat(iso).date()
                name = day_word(d, now)
                name = name[0].upper() + name[1:]
                lines.append(f"Графік відключень — {name}: " + (f"без світла {iv}" if iv else "відключень немає 🟢"))
            if fact.get("update"):
                lines.append(f"Оновлено ДТЕК: {esc(fact['update'])}")
    return "\n".join(lines)


# ---------- повідомлення v2: короткі події + картинка дня ----------

def label_for(a: dict, cid: str, owner: str) -> str:
    lbl = a.get("label") if cid == owner else (a.get("guest_label") or a.get("label"))
    return lbl or f'{a["street"]}, {a["house"]}'


def t24(dt: datetime) -> str:
    return dt.strftime("%H:%M")


def light_state(resp: dict, house: str, fact, group, now: datetime) -> dict:
    """Зведений стан: чи є світло, до якої пори і яке наступне відключення."""
    info = (resp.get("data") or {}).get(house) or {}
    s0 = parse_dt(str(info.get("start_date") or ""))
    e0 = parse_dt(str(info.get("end_date") or ""))
    ivs = schedule_intervals(fact, group, now) if (fact and group) else []
    site_off = bool(s0 and e0 and s0 <= now <= e0)
    cur = next(((s, e) for s, e in ivs if s <= now < e), None)
    off = site_off or bool(cur)
    until = e0 if site_off else (cur[1] if cur else None)
    after = until if (off and until) else now
    cands = [(s, e) for s, e in ivs if s > after]
    if s0 and e0 and s0 > after:
        cands.append((s0, e0))
    return {
        "off": off, "until": until, "site_off": site_off, "site_start": s0,
        "next": min(cands) if cands else None, "has_schedule": bool(fact and group),
        "kind": str(info.get("sub_type") or "").strip(),
    }


def next_line(nxt, now: datetime, prefix: str = "Далі відключення", with_in: bool = True) -> str:
    s, e = nxt
    when = "" if s.date() == now.date() else f"{day_word(s.date(), now)} "
    head = f"{prefix} через <b>{dur((s - now).total_seconds() / 60)}</b>" if with_in else prefix
    return f"{head}: {when}з {t24(s)} до {t24(e)}, на <b>{dur((e - s).total_seconds() / 60)}</b>"


def light_left_lines(nxt, now: datetime) -> list:
    s = nxt[0]
    return [f"Світло має бути ще <b>{dur((s - now).total_seconds() / 60)}</b>",
            next_line(nxt, now, with_in=False)]


def msg_off(lbl, lt, now, updated=False) -> str:
    head = "світла немає, час оновлено" if updated else "світло вимкнули"
    lines = [f"🔴 <b>{esc(lbl)}</b> — {head}"]
    if lt["until"]:
        lines.append(f"Повернеться о <b>{hhmm(lt['until'], now)}</b> · через <b>{dur((lt['until'] - now).total_seconds() / 60)}</b>")
    else:
        lines.append("Час повернення поки невідомий")
    if lt["next"]:
        lines.append(next_line(lt["next"], now))
    elif lt["has_schedule"]:
        lines.append("Наступних відключень за графіком немає")
    return "\n".join(lines)


def msg_on(lbl, lt, now) -> str:
    lines = [f"🟢 <b>{esc(lbl)}</b> — світло є"]
    if lt["next"]:
        lines += light_left_lines(lt["next"], now)
    elif lt["has_schedule"]:
        lines.append("Наступних відключень за графіком немає")
    return "\n".join(lines)


def msg_back_soon(lbl, lt, now) -> str:
    u = lt["until"]
    line2 = f"о {hhmm(u, now)}"
    if lt["next"]:
        s = lt["next"][0]
        line2 += f" · далі світло буде <b>{dur((s - u).total_seconds() / 60)}</b>, до {hhmm(s, now)}"
    return f"🟢 <b>{esc(lbl)}</b> — світло повертається через <b>{dur((u - now).total_seconds() / 60)}</b>\n{line2}"


def msg_soon_off(lbl, nxt, now) -> str:
    s, e = nxt
    return (f"⚠️ <b>{esc(lbl)}</b> — відключення через <b>{dur((s - now).total_seconds() / 60)}</b>\n"
            f"о {hhmm(s, now)} на <b>{dur((e - s).total_seconds() / 60)}</b>, до {hhmm(e, now)}")


def status_lines(lbl, lt, now) -> str:
    if lt["off"]:
        lines = [f"🔴 <b>{esc(lbl)}</b> — світла немає"]
        if lt["until"]:
            lines.append(f"Повернеться о <b>{hhmm(lt['until'], now)}</b> · через <b>{dur((lt['until'] - now).total_seconds() / 60)}</b>")
        if lt["next"]:
            lines.append(next_line(lt["next"], now))
    else:
        lines = [f"🟢 <b>{esc(lbl)}</b> — світло є"]
        if lt["next"]:
            lines += light_left_lines(lt["next"], now)
        elif lt["has_schedule"]:
            lines.append("Наступних відключень за графіком немає")
    return "\n".join(lines)


def day_schedule_text(fact, group, now) -> str:
    smap = schedule_map(fact, group, now)
    lines = [f"📅 <b>Графік</b>, черга {group.replace('GPV', '')}"]
    for iso, iv in smap.items():
        d = datetime.fromisoformat(iso).date()
        name = day_word(d, now)
        lines.append(f"<b>{name[0].upper() + name[1:]}</b>")
        if not iv:
            lines.append("🟢 відключень немає")
            continue
        total = 0
        for part in iv.split(", "):
            a, b = part.split("–")
            lines.append(f"🔴 {a}–{'00:00' if b == '24:00' else b}")
            ha, ma = map(int, a.split(":"))
            hb, mb = map(int, b.split(":"))
            total += (hb * 60 + mb) - (ha * 60 + ma)
        lines.append(f"Без світла: <b>{dur(total)}</b>")
    if fact.get("update"):
        lines.append(f"Оновлено ДТЕК: {esc(fact['update'])}")
    return "\n".join(lines)


def msg_schedule(group, smap, fact, now) -> str:
    lines = [f"📅 <b>Графік змінився</b> · черга {group.replace('GPV', '')}"]
    for iso, iv in smap.items():
        d = datetime.fromisoformat(iso).date()
        name = "Сьогодні" if d == now.date() else "Завтра" if (d - now.date()).days == 1 else ""
        body = " · ".join(f"🔴 {p.replace('24:00', '00:00')}" for p in iv.split(", ")) if iv else "🟢 відключень немає"
        lines.append(f"{name} {d:%d.%m}: {body}".strip())
    if fact.get("update"):
        lines.append(f"Оновлено ДТЕК: {esc(fact['update'])}")
    return "\n".join(lines)


# ---------- картинка: смуга доби ----------

FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
]


def _font(size):
    from PIL import ImageFont
    for p in FONT_PATHS:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def day_image(fact, group, now):
    """PNG зі смугою доби (сьогодні, і завтра — якщо графік уже є)."""
    try:
        from PIL import Image, ImageDraw
    except Exception:  # noqa: BLE001
        return None
    days = []
    for k, groups in (fact.get("data") or {}).items():
        try:
            d = datetime.fromtimestamp(int(k), KYIV).date()
        except Exception:  # noqa: BLE001
            continue
        if d >= now.date() and isinstance(groups, dict) and group in groups:
            days.append((d, groups[group] or {}))
    days.sort(key=lambda x: x[0])
    days = days[:2]
    if not days:
        return None

    W, PAD, BAR_H, ROW_H = 1000, 40, 56, 150
    H = 70 + ROW_H * len(days) + 40
    green, red, grid, text, muted = (46, 160, 90), (214, 69, 65), (225, 228, 232), (30, 33, 38), (110, 116, 124)
    img = Image.new("RGB", (W, H), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    f_title, f_day, f_hr = _font(30), _font(24), _font(18)
    dr.text((PAD, 22), f"Черга {group.replace('GPV', '')} · графік відключень", fill=text, font=f_title)
    bar_w = W - 2 * PAD
    for row, (d, cells) in enumerate(days):
        y0 = 80 + row * ROW_H
        name = day_word(d, now)
        dr.text((PAD, y0), name[0].upper() + name[1:], fill=text, font=f_day)
        by = y0 + 40
        slots = []
        for h in range(1, 25):
            v = str(cells.get(str(h), cells.get(h, "yes")))
            slots.extend(HALF.get(v, (0, 0)))
        sw = bar_w / 48
        for i, on in enumerate(slots):
            x = PAD + i * sw
            dr.rectangle([x, by, x + sw + 1, by + BAR_H], fill=green if on else red)
        for h in range(0, 25):
            x = PAD + h * 2 * sw
            dr.line([x, by, x, by + BAR_H], fill=(255, 255, 255) if 0 < h < 24 else grid, width=1)
            if h % 3 == 0:
                lbl = f"{h:02d}"
                tw = dr.textlength(lbl, font=f_hr)
                dr.text((x - tw / 2, by + BAR_H + 6), lbl, fill=muted, font=f_hr)
        if d == now.date():
            x = PAD + (now.hour * 60 + now.minute) / 1440 * bar_w
            dr.rectangle([x - 2, by - 10, x + 2, by + BAR_H + 4], fill=text)
            dr.polygon([(x - 9, by - 16), (x + 9, by - 16), (x, by - 4)], fill=text)
    ly = H - 34
    dr.rectangle([PAD, ly, PAD + 22, ly + 22], fill=green)
    dr.text((PAD + 30, ly), "світло є", fill=muted, font=f_hr)
    dr.rectangle([PAD + 140, ly, PAD + 162, ly + 22], fill=red)
    dr.text((PAD + 170, ly), "світла немає", fill=muted, font=f_hr)
    import io
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def tg_photo(chat_id: str, png: bytes, caption: str) -> None:
    import uuid
    token = os.environ["TELEGRAM_TOKEN"]
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in (("chat_id", chat_id), ("caption", caption[:1024]), ("parse_mode", "HTML")):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="day.png"\r\n'
        f'Content-Type: image/png\r\n\r\n'.encode() + png + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendPhoto", data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        res = json.loads(r.read().decode())
    if not res.get("ok"):
        raise RuntimeError(f"sendPhoto: {res}")



MARK = "\x00"


def to_template(text: str, lbl: str) -> str:
    return text.replace(f"<b>{esc(lbl)}</b>", f"<b>{MARK}</b>")


def merge_items(items: list) -> list:
    """items: [(key, template, label)] -> [(key, text, labels)] — однакові повідомлення об'єднуються."""
    order, groups = [], {}
    for key, tpl, lbl in items:
        k = (key, tpl)
        if k not in groups:
            groups[k] = []
            order.append(k)
        if lbl not in groups[k]:
            groups[k].append(lbl)
    out = []
    for k in order:
        labels = groups[k]
        joined = " і ".join(esc(x) for x in labels)
        out.append((k[0], k[1].replace(MARK, joined), labels))
    return out

# ---------- state ----------

def _http_json(url: str, data: bytes | None = None) -> dict:
    headers = {"Content-Type": "application/json"} if data else {}
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def _state_url() -> str:
    return f"{STATE_URL}?{urllib.parse.urlencode({'key': STATE_KEY})}"


def load_state() -> dict:
    if STATE_URL:
        res = _http_json(_state_url())
        if not res.get("ok"):
            raise RuntimeError(f"Google Таблиця: {res.get('error')}")
        return res.get("state") or {}
    try:
        return json.loads(STATE_FILE.read_text("utf-8"))
    except Exception:
        return {}


def save_state(state: dict, log: list) -> None:
    if STATE_URL:
        body = json.dumps({"state": state, "log": log}, ensure_ascii=False).encode()
        res = _http_json(_state_url(), data=body)
        if not res.get("ok"):
            raise RuntimeError(f"Google Таблиця: {res.get('error')}")
        return
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")


# ---------- main ----------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list-streets", nargs="+", metavar=("CITY", "FILTER"))
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()

    owner = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    try:
        state = load_state()
    except Exception as e:  # noqa: BLE001
        # Без стану не працюємо: інакше бот надішле все повторно всім.
        print(f"[стан] не вдалося прочитати: {e}", file=sys.stderr)
        return 1
    log = []

    def stamp() -> str:
        return datetime.now(KYIV).strftime("%d.%m.%Y %H:%M")

    with sync_playwright() as p:
        try:
            browser, page, token = open_site(p)
        except Exception as e:  # noqa: BLE001
            print(f"[сайт] помилка: {e}", file=sys.stderr)
            if owner and not args.list_streets and not state.get("_site_failing"):
                try:
                    tg_send(
                        owner,
                        f"⚠️ ДТЕК-монітор: сайт ДТЕК зараз недоступний для бота.\n{str(e)[:300]}\n"
                        "Спробую знову за розкладом.",
                    )
                    state["_site_failing"] = True
                    save_state(state, [[stamp(), "—", "Сайт ДТЕК недоступний"]])
                except Exception as e2:  # noqa: BLE001
                    print(f"[сайт] Telegram/таблиця не відповіли: {e2}", file=sys.stderr)
            return 1
        state.pop("_site_failing", None)

        if args.list_streets:
            city = args.list_streets[0]
            flt = args.list_streets[1].lower() if len(args.list_streets) > 1 else ""
            resp = ajax(
                page,
                token,
                {"method": "getStreets", "data[0][name]": "city", "data[0][value]": city},
            )
            streets = resp.get("streets") or {}
            names = streets.get(city) if isinstance(streets, dict) else streets
            for s in names or []:
                if flt in s.lower():
                    print(s)
            browser.close()
            return 0

        fact = get_fact(page)
        if args.debug:
            print("[fact]", json.dumps(fact, ensure_ascii=False)[:3000])
        if fact is None:
            if not state.get("_no_fact"):
                try:
                    tg_send(owner, "⚠️ ДТЕК-монітор: не вдалося прочитати погодинний графік на сайті. "
                                   "Поточні відключення відстежуються як і раніше.")
                except Exception:  # noqa: BLE001
                    pass
                log.append([stamp(), "—", "Графік на сайті не знайдено"])
            state["_no_fact"] = True
        else:
            state.pop("_no_fact", None)

        addresses = json.loads(os.environ["ADDRESSES"])
        now = datetime.now(KYIV)

        # --- режим «поточний стан на запит»: лише відповідь, стан не змінюємо ---
        if STATUS_FOR:
            guests = state.get("_guests") or {}
            houses = {}
            for a in addresses:
                key = f'{a["city"]}|{a["street"]}|{a["house"]}'
                try:
                    resp = get_house(page, token, a["city"], a["street"])
                    if not resp.get("result", True):
                        raise RuntimeError("сайт відповів помилкою")
                    group = a.get("group") or find_group(resp, a["house"]) or (state.get(key) or {}).get("group")
                    houses[key] = (resp, group, None)
                except Exception as e:  # noqa: BLE001
                    houses[key] = (None, None, e)
            tnow = datetime.now(KYIV)
            for cid in STATUS_FOR:
                parts, groups = [], []
                for a in addresses:
                    if cid not in recipients(a, owner, guests):
                        continue
                    lbl = label_for(a, cid, owner)
                    key = f'{a["city"]}|{a["street"]}|{a["house"]}'
                    resp, group, err = houses[key]
                    if err is not None:
                        parts.append(f"⚠️ <b>{esc(lbl)}</b>: не вдалося отримати дані ({esc(str(err)[:150])})")
                        continue
                    lt = light_state(resp, a["house"], fact, group, tnow)
                    parts.append((None, to_template(status_lines(lbl, lt, tnow), lbl), lbl))
                    if fact and group and group not in groups:
                        groups.append(group)
                if not parts:
                    continue
                parts = [p if isinstance(p, str) else p for p in parts]
                merged = merge_items([p for p in parts if not isinstance(p, str)])
                blocks = [p for p in parts if isinstance(p, str)] + [t for _, t, _ in merged]
                text = f"📍 <b>Поточний стан</b> · {tnow:%H:%M}\n\n" + "\n\n".join(blocks)
                for g in groups:
                    text += "\n\n" + day_schedule_text(fact, g, tnow)
                try:
                    tg_send(cid, text, html=True)
                except Exception as e:  # noqa: BLE001
                    print(f"[стан на запит] не надіслано {cid}: {e}", file=sys.stderr)
            browser.close()
            return 0

        if not STATE_URL:  # без Apps Script підписників реєструє сам бот
            try:
                poll_start(state, owner)
            except Exception as e:  # noqa: BLE001
                print(f"[getUpdates] помилка: {e}", file=sys.stderr)
        guests = state.setdefault("_guests", {})
        failed = []
        images = {}

        def picture(group):
            if group not in images:
                images[group] = day_image(fact, group, now) if (fact and group) else None
            return images[group]

        outbox = []  # (cid, template, label, display_label)

        def notify(cid, text, group=None, label="", lbl=None):
            outbox.append((cid, to_template(text, lbl) if lbl else text, lbl or label, label))
            return True

        def flush_outbox():
            for cid, text, labels in merge_items([(c, t, l) for c, t, l, _ in outbox]):
                try:
                    tg_send(cid, text, html=True)
                    if cid == owner:
                        log.append([stamp(), " і ".join(labels), re.sub(r"<[^>]+>", "", text).replace("\n", " | ")])
                except Exception as e:  # noqa: BLE001
                    print(f"не надіслано {cid}: {e}", file=sys.stderr)

        sched_sent = state.setdefault("_sched_seen", {})  # графік: група -> {cid: smap}
        plan = []  # нагадування для Apps Script

        for a in addresses:
            key = f'{a["city"]}|{a["street"]}|{a["house"]}'
            label = a.get("label") or f'{a["street"]}, {a["house"]}'
            try:
                resp = get_house(page, token, a["city"], a["street"])
                if args.debug:
                    info = (resp.get("data") or {}).get(a["house"])
                    print(f"[{label}]", json.dumps(info, ensure_ascii=False))
                if not resp.get("result", True):
                    raise RuntimeError(f"result=false: {str(resp)[:200]}")
                st = state.setdefault(key, {})
                group = a.get("group") or find_group(resp, a["house"]) or st.get("group")
                if group:
                    st["group"] = group
                lt = light_state(resp, a["house"], fact, group, now)
                ivs = schedule_intervals(fact, group, now) if (fact and group) else []
                cur_iv = next(((s0_, e0_) for s0_, e0_ in ivs if s0_ <= now < e0_), None)
                cur_key = f"off|{lt['until'].isoformat()}" if lt["off"] and lt["until"] else ("off|?" if lt["off"] else "on")
                light = st.setdefault("light", {})
                confirmed = st.setdefault("confirmed", {})
                remind_off = st.setdefault("remind_off", {})
                remind_on = st.setdefault("remind_on", {})
                migrated = "fp" in st  # стан зі старої версії бота: без привітань

                for cid in recipients(a, owner, guests):
                    lbl = label_for(a, cid, owner)
                    prev = light.get(cid)

                    # 2/4. нагадування рівно за 30 і 15 хв — надсилає Apps Script щохвилини
                    for mins in (30, 15):
                        if lt["off"] and lt["until"]:
                            u = lt["until"]
                            at = u - timedelta(minutes=mins)
                            if at > now - timedelta(minutes=5):
                                line2 = f"о {hhmm(u, now)}"
                                if lt["next"]:
                                    s1 = lt["next"][0]
                                    line2 += f" · далі світло буде <b>{dur((s1 - u).total_seconds() / 60)}</b>, до {hhmm(s1, now)}"
                                plan.append({"id": f"{cid}|on|{u.isoformat()}|{mins}", "at": int(at.timestamp() * 1000),
                                             "chat": cid, "lbl": lbl, "text": f"🟢 <b>{esc(lbl)}</b> — світло з'явиться через <b>{mins} хв</b>\n{line2}"})
                        nxt = lt["next"]
                        if nxt:
                            s1, e1 = nxt
                            at = s1 - timedelta(minutes=mins)
                            if at > now - timedelta(minutes=5):
                                plan.append({"id": f"{cid}|off|{s1.isoformat()}|{mins}", "at": int(at.timestamp() * 1000),
                                             "chat": cid, "lbl": lbl, "text": (f"⚠️ <b>{esc(lbl)}</b> — відключення через <b>{mins} хв</b>\n"
                                                                   f"о {hhmm(s1, now)} на <b>{dur((e1 - s1).total_seconds() / 60)}</b>, до {hhmm(e1, now)}")})


                    # точні події за графіком: «світло вимкнули» о початку, «світло є» о кінці відключення
                    planned = st.setdefault("planned", {}).setdefault(cid, [])
                    for s1, e1 in ivs[:4]:
                        after = [iv for iv in ivs if iv[0] > e1]
                        if s1 > now - timedelta(minutes=5):
                            fake = {"until": e1, "next": after[0] if after else None, "has_schedule": True}
                            plan.append({"id": f"{cid}|ev_off|{s1.isoformat()}", "at": int(s1.timestamp() * 1000),
                                         "chat": cid, "lbl": lbl, "text": msg_off(lbl, fake, s1)})
                            if s1.isoformat() not in planned:
                                planned.append(s1.isoformat())
                        site_overrides = (lt["site_off"] and lt["until"] and s1 <= now < e1
                                          and abs((lt["until"] - e1).total_seconds()) >= 600)
                        if e1 > now - timedelta(minutes=5) and not site_overrides:
                            fake = {"next": after[0] if after else None, "has_schedule": True}
                            plan.append({"id": f"{cid}|ev_on|{e1.isoformat()}", "at": int(e1.timestamp() * 1000),
                                         "chat": cid, "lbl": lbl, "text": msg_on(lbl, fake, e1)})
                            if e1.isoformat() not in planned:
                                planned.append(e1.isoformat())
                    del planned[:-30]


                    # перший раз для цього отримувача
                    if prev is None:
                        light[cid] = cur_key
                        if lt["site_off"]:
                            confirmed[cid] = lt["site_start"].isoformat()
                        known = migrated and (cid == owner or cid in (st.get("guest_fp") or {}))
                        if not known:
                            notify(cid, "🔌 Моніторинг запущено\n\n" + status_lines(lbl, lt, now), None, label, lbl)
                        continue

                    was_off = prev.startswith("off")
                    # 1. світло вимкнули
                    pl = (st.get("planned") or {}).get(cid) or []
                    by_schedule_off = bool(cur_iv) and cur_iv[0].isoformat() in pl and \
                        (not lt["until"] or abs((lt["until"] - cur_iv[1]).total_seconds()) < 600)
                    by_schedule_on = was_off and prev.split("|", 1)[1] in pl
                    if lt["off"] and not was_off and by_schedule_off:
                        light[cid] = cur_key  # уже надіслано рівно за графіком
                    elif not lt["off"] and was_off and by_schedule_on:
                        light[cid] = cur_key
                    elif lt["off"] and not was_off:
                        already = bool(cur_iv) and cur_iv[0].isoformat() in pl  # «вимкнули» вже пішло за графіком
                        if notify(cid, msg_off(lbl, lt, now, updated=already), group, label, lbl):
                            light[cid] = cur_key
                            if lt["site_off"]:
                                confirmed[cid] = lt["site_start"].isoformat()
                            if lt["until"]:  # коротке відключення: окреме «скоро повернеться» не потрібне
                                if (lt["until"] - now).total_seconds() <= REMIND_MIN * 60:
                                    remind_on[cid] = lt["until"].isoformat()
                    # 3. світло з'явилося
                    elif not lt["off"] and was_off:
                        if notify(cid, msg_on(lbl, lt, now), group, label, lbl):
                            light[cid] = cur_key
                    # світла немає, але змінився час повернення
                    elif lt["off"] and prev != cur_key and lt["until"]:
                        old = prev.split("|", 1)[1]
                        try:
                            changed = abs((datetime.fromisoformat(old) - lt["until"]).total_seconds()) >= 600
                        except ValueError:
                            changed = True
                        if not changed or notify(cid, msg_off(lbl, lt, now, updated=True), None, label, lbl):
                            light[cid] = cur_key

                # 6. графік змінився (один раз на чергу для кожного отримувача)
                if fact and group:
                    smap = schedule_map(fact, group, now)
                    seen = sched_sent.setdefault(group, {})
                    old_sched = st.get("sched") or {}
                    for cid in recipients(a, owner, guests):
                        prev_map = seen.get(cid)
                        if prev_map is None:
                            prev_map = old_sched.get(cid)  # з попередньої версії
                            if prev_map is None:
                                seen[cid] = smap
                                continue
                        if not smap or all(prev_map.get(d) == v for d, v in smap.items()):
                            seen[cid] = {**prev_map, **smap} if prev_map else smap
                            continue
                        if notify(cid, msg_schedule(group, smap, fact, now), None, label, lbl):
                            seen[cid] = smap
                    st.pop("sched", None)

                st.pop("fp", None)
                st.pop("guest_fp", None)
                st["failing"] = False
            except Exception as e:  # noqa: BLE001
                print(f"[{label}] помилка: {e}", file=sys.stderr)
                failed.append(label)
                if not state.get(key, {}).get("failing"):
                    try:
                        tg_send(owner, f"⚠️ ДТЕК-монітор: не вдалося отримати дані для «{label}»\n{e}")
                    except Exception as e2:  # noqa: BLE001
                        print(f"[{label}] Telegram теж не відповів: {e2}", file=sys.stderr)
                    log.append([stamp(), label, f"Помилка: {str(e)[:200]}"])
                state.setdefault(key, {})["failing"] = True

        flush_outbox()
        merged_plan = []
        for (chat, at), tpl_text, labels in merge_items(
                [((it["chat"], it["at"]), to_template(it["text"], it["lbl"]), it["lbl"]) for it in plan]):
            ids = "+".join(it["id"] for it in plan if it["chat"] == chat and it["at"] == at and it["lbl"] in labels)
            merged_plan.append({"id": ids, "at": at, "chat": chat, "text": tpl_text})
        state["_plan"] = merged_plan
        browser.close()

    try:
        save_state(state, log)
    except Exception as e:  # noqa: BLE001
        print(f"[стан] не вдалося зберегти: {e}", file=sys.stderr)
        return 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
