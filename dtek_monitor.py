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
    return t if dt.date() == now.date() else f"{t} ({day_word(dt.date(), now)})"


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
            for cid in STATUS_FOR:
                parts = []
                for a in addresses:
                    if cid not in recipients(a, owner, guests):
                        continue
                    lbl = a.get("label") if cid == owner else (a.get("guest_label") or a.get("label"))
                    lbl = lbl or f'{a["street"]}, {a["house"]}'
                    try:
                        resp = get_house(page, token, a["city"], a["street"])
                        if not resp.get("result", True):
                            raise RuntimeError("сайт відповів помилкою")
                        key = f'{a["city"]}|{a["street"]}|{a["house"]}'
                        group = a.get("group") or find_group(resp, a["house"]) or \
                            (state.get(key) or {}).get("group")
                        text = address_block(resp, a["house"], lbl, fact, group, datetime.now(KYIV))
                    except Exception as e:  # noqa: BLE001
                        text = f"⚠️ <b>{esc(lbl)}</b>: не вдалося отримати дані ({esc(str(e)[:150])})"
                    parts.append(text)
                if parts:
                    try:
                        tg_send(cid, "📍 Поточний стан\n\n" + "\n\n— — —\n\n".join(parts), html=True)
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

                # --- стан за графіком: повідомляємо одразу, не чекаючи оновлення сайту ---
                info = (resp.get("data") or {}).get(a["house"]) or {}
                s0 = parse_dt(str(info.get("start_date") or ""))
                e0 = parse_dt(str(info.get("end_date") or ""))
                site_off = bool(s0 and e0 and s0 <= now <= e0)
                sched_seen = st.setdefault("sched_seen", {})
                sched_notified = st.setdefault("sched_notified", {})
                if fact and group:
                    cur = next(((s, e) for s, e in schedule_intervals(fact, group, now) if s <= now < e), None)
                    cur_key = f"off|{cur[0].isoformat()}|{cur[1].isoformat()}" if cur else "on"
                    for cid in recipients(a, owner, guests):
                        prev = sched_seen.get(cid)
                        sched_seen[cid] = cur_key
                        if prev is None or prev == cur_key:
                            continue
                        lbl = label if cid == owner else (a.get("guest_label") or label)
                        text = None
                        if cur and not site_off:
                            text = ("⏰ Відключення за графіком (сайт ДТЕК ще не оновився)\n\n"
                                    + address_block(resp, a["house"], lbl, fact, group, now))
                            sched_notified[cid] = "off"
                        elif not cur and prev.startswith("off|") and site_off:
                            e_prev = datetime.fromisoformat(prev.split("|")[2])
                            text = (f"🟢 <b>{esc(lbl)}</b>\nЗа графіком світло мало з'явитися о {hhmm(e_prev, now)}.\n"
                                    f"Чекаю підтвердження з сайту ДТЕК.")
                            sched_notified[cid] = "on"
                        if text:
                            try:
                                tg_send(cid, text, html=True)
                                if cid == owner:
                                    log.append([stamp(), label, text.replace("\n", " | ")])
                            except Exception as e2:  # noqa: BLE001
                                print(f"[{label}] графік-стан не надіслано {cid}: {e2}", file=sys.stderr)

                # --- поточне відключення (дані сайту) ---
                fp = fingerprint(resp, a["house"])
                guest_fp = st.setdefault("guest_fp", {})
                for cid in recipients(a, owner, guests):
                    is_owner = cid == owner
                    prev_fp = st.get("fp") if is_owner else guest_fp.get(cid)
                    if prev_fp == fp:
                        continue
                    lbl = label if is_owner else (a.get("guest_label") or label)
                    text = address_block(resp, a["house"], lbl, fact, group, now)
                    if prev_fp is None:
                        text = "🔌 Моніторинг запущено\n\n" + text
                    elif sched_notified.get(cid) == "off" and site_off:
                        text = "✅ Сайт ДТЕК підтвердив відключення\n\n" + text
                        sched_notified.pop(cid, None)
                    elif sched_notified.get(cid) == "on" and not site_off:
                        text = "✅ Сайт ДТЕК підтвердив: світло є\n\n" + text
                        sched_notified.pop(cid, None)
                    try:
                        tg_send(cid, text, html=True)
                        if is_owner:
                            st["fp"] = fp
                            log.append([stamp(), label, humanize(resp, a["house"], label).replace("\n", " | ")])
                        else:
                            guest_fp[cid] = fp
                    except Exception as e:  # noqa: BLE001
                        print(f"[{label}] не вдалося надіслати {cid}: {e}", file=sys.stderr)
                        if is_owner:
                            failed.append(label)

                # --- погодинний графік черги ---
                if fact and group:
                    smap = schedule_map(fact, group, now)
                    sched = st.setdefault("sched", {})
                    for cid in recipients(a, owner, guests):
                        prev = sched.get(cid) or {}
                        if not smap or all(prev.get(d) == v for d, v in smap.items()):
                            continue
                        lbl = label if cid == owner else (a.get("guest_label") or label)
                        text = schedule_text(smap, lbl, group, fact, now)
                        try:
                            tg_send(cid, text, html=True)
                            sched[cid] = smap
                            if cid == owner:
                                log.append([stamp(), label, text.replace("\n", " | ")])
                        except Exception as e:  # noqa: BLE001
                            print(f"[{label}] графік не надіслано {cid}: {e}", file=sys.stderr)

                    # --- нагадування перед наступним відключенням за графіком ---
                    upcoming = [(s, e) for s, e in schedule_intervals(fact, group, now)
                                if 0 < (s - now).total_seconds() <= REMIND_MIN * 60]
                    if upcoming:
                        s, e = upcoming[0]
                        reminded = st.setdefault("reminded", {})
                        for cid in recipients(a, owner, guests):
                            if reminded.get(cid) == s.isoformat():
                                continue
                            lbl = label if cid == owner else (a.get("guest_label") or label)
                            text = (f"⚠️ <b>{esc(lbl)}</b>\n"
                                    f"Через <b>{dur((s - now).total_seconds() / 60)}</b> відключення за графіком: "
                                    f"о {s:%H:%M} на <b>{dur((e - s).total_seconds() / 60)}</b> до {hhmm(e, now)}")
                            try:
                                tg_send(cid, text, html=True)
                                reminded[cid] = s.isoformat()
                            except Exception as e2:  # noqa: BLE001
                                print(f"[{label}] нагадування не надіслано {cid}: {e2}", file=sys.stderr)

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

        browser.close()

    try:
        save_state(state, log)
    except Exception as e:  # noqa: BLE001
        print(f"[стан] не вдалося зберегти: {e}", file=sys.stderr)
        return 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
