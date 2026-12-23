#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Бот-дайджест по золоту и серебру: гибрид Telegram-каналов + RSS-сайтов в ОДНОМ дайджесте.

Поток:
  1. Собирает посты из ТГ-каналов (channels.json, через t.me/s/) И записи с RSS-сайтов (feeds_sites.json)
  2. Складывает всё в общий пул, отсеивает уже отправленное (sent.json)
  3. Gemini: фильтр золото/серебро, склейка дублей между всеми источниками (в т.ч. по смыслу),
     оценка важности, дайджест 6-8 пунктов, ссылка вшита в глагол заголовка (ведёт на пост ТГ или статью сайта)
  4. Добавляет котировки золота и серебра (metals.dev) в конец
  5. Шлёт в Telegram-канал, сохраняет журналы (sent.json, recent_digests.json) и архив (digests/)

Окно сбора: от прошлого успешного выпуска плюс нахлёст (не меньше 36ч, не больше 120ч), поэтому
выходные и задержки запуска не приводят к потере новостей. Запуск по будням; в сб/вс не работает.

Секреты (GitHub Actions Secrets):
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID  — токен бота и id боевого канала
  AI_API_KEY, AI_BASE_URL, AI_MODEL     — Gemini
  METALS_API_KEY                        — ключ metals.dev для котировок
"""

import os
import re
import json
import time
import html
from datetime import datetime, timezone, timedelta

import requests
import feedparser
from bs4 import BeautifulSoup

CHANNELS_FILE = "channels.json"
FEEDS_FILE = "feeds_sites.json"
SENT_FILE = "sent.json"
RECENT_DIGESTS_FILE = "recent_digests.json"
LAST_PRICES_FILE = "last_prices.json"  # прошлые котировки для сравнения (стрелки ↑/↓/≈)
DIGESTS_DIR = "digests"
MAX_ITEMS_TO_AI = 200
RECENT_DIGESTS_KEEP = 5
REQUEST_TIMEOUT = 25
SENT_KEEP = 4000          # сколько id обработанных материалов хранить в sent.json
TG_MAX_PAGES = 4          # сколько страниц t.me/s листать вглубь по одному каналу (≈20 постов на страницу)
WINDOW_MIN_H = 36         # минимальное окно сбора
WINDOW_MAX_H = 120        # максимальное окно сбора
WINDOW_OVERLAP_H = 12     # нахлёст на прошлый выпуск (повторы отсекаются по sent.json)
# слова, по которым материал точно относится к теме: такие идут к ИИ первыми и не обрезаются лимитом
PRIORITY_RE = re.compile(r"золот|серебр|драгмет|драгоценн|аффин|слитк|унци|gold|silver|bullion|precious", re.IGNORECASE)

TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

AI_KEY = os.environ.get("AI_API_KEY", "").strip()
AI_BASE = os.environ.get("AI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").strip().rstrip("/")
AI_MODEL = os.environ.get("AI_MODEL", "gemini-2.5-flash").strip()

METALS_API_KEY = os.environ.get("METALS_API_KEY", "").strip()  # ключ metals.dev для котировок

MSK = timezone(timedelta(hours=3))


def get_hours_window(last_run=None):
    """Окно сбора в часах. Считаем от прошлого успешного выпуска (плюс нахлёст), чтобы при задержке
    запуска или после выходных ничего не терялось. Если время прошлого выпуска неизвестно —
    прежнее правило: 72ч в понедельник, 36ч в остальные дни."""
    if last_run:
        try:
            gap = (datetime.now(timezone.utc) - datetime.fromisoformat(last_run)).total_seconds() / 3600
            return int(min(max(gap + WINDOW_OVERLAP_H, WINDOW_MIN_H), WINDOW_MAX_H))
        except Exception:
            pass
    return 72 if datetime.now(MSK).weekday() == 0 else 36


def fmt_ts(ts):
    return ts.astimezone(MSK).strftime("%d.%m %H:%M") if ts else ""


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ---------- Источник 1: Telegram-каналы ----------
def load_channels():
    data = load_json(CHANNELS_FILE, {"channels": []})
    out = []
    for ch in data.get("channels", []):
        if ch.get("enabled", True) and ch.get("username"):
            out.append({"name": ch.get("name", ch["username"]), "username": ch["username"].lstrip("@")})
    return out


def parse_post_time(wrap):
    t = wrap.select_one("time[datetime]")
    if t and t.get("datetime"):
        try:
            return datetime.fromisoformat(t["datetime"].replace("Z", "+00:00"))
        except Exception:
            return None
    return None


def collect_telegram(channels, cutoff, sent_ids):
    items = []
    for ch in channels:
        fresh, pages, seen, before = 0, 0, set(), None
        while pages < TG_MAX_PAGES:
            url = f"https://t.me/s/{ch['username']}" + (f"?before={before}" if before else "")
            try:
                resp = requests.get(url, timeout=REQUEST_TIMEOUT,
                                    headers={"User-Agent": "Mozilla/5.0 (DigestBot/1.0)"})
                if resp.status_code != 200:
                    print(f"[!] TG @{ch['username']}: HTTP {resp.status_code}")
                    break
                soup = BeautifulSoup(resp.text, "html.parser")
            except Exception as e:
                print(f"[!] TG {ch['name']}: ошибка — {e}")
                break
            pages += 1

            oldest_ts, min_num = None, None
            for wrap in soup.select(".tgme_widget_message_wrap"):
                msg = wrap.select_one(".tgme_widget_message")
                if not msg:
                    continue
                post_id = msg.get("data-post", "")
                if not post_id:
                    continue
                try:
                    num = int(post_id.rsplit("/", 1)[1])
                    min_num = num if min_num is None else min(min_num, num)
                except (IndexError, ValueError):
                    pass
                ts = parse_post_time(wrap)
                if ts and (oldest_ts is None or ts < oldest_ts):
                    oldest_ts = ts
                if post_id in sent_ids or post_id in seen:
                    continue
                seen.add(post_id)
                if ts and ts < cutoff:
                    continue
                tb = wrap.select_one(".tgme_widget_message_text")
                if not tb:
                    continue
                for br in tb.find_all("br"):
                    br.replace_with("\n")
                text = tb.get_text().strip()
                if not text:
                    continue
                if len(text) > 800:
                    text = text[:800] + "…"
                items.append({
                    "id": post_id,
                    "source": ch["name"],
                    "type": "Telegram-канал",
                    "title": "",
                    "text": text,
                    "link": "https://t.me/" + post_id,
                    "ts": ts,
                })
                fresh += 1

            # следующая (более старая) страница нужна, только если вся эта страница свежее границы окна
            if min_num is None or min_num <= 1 or oldest_ts is None or oldest_ts < cutoff:
                break
            if before is not None and min_num >= before:
                break
            before = min_num
            time.sleep(0.3)
        print(f"[i] TG {ch['name']}: новых {fresh}" + (f" (страниц: {pages})" if pages > 1 else ""))
        time.sleep(0.3)
    return items


# ---------- Источник 2: RSS-сайты ----------
def load_feeds():
    data = load_json(FEEDS_FILE, {"feeds": []})
    out = []
    for it in data.get("feeds", []):
        if it.get("enabled", True) and it.get("url"):
            out.append({"name": it.get("name", it["url"]), "url": it["url"]})
    return out


def entry_time(entry):
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            return datetime(*t[:6], tzinfo=timezone.utc)
    return None


def collect_rss(feeds, cutoff, sent_ids):
    items = []
    for feed in feeds:
        try:
            resp = requests.get(feed["url"], timeout=REQUEST_TIMEOUT,
                                headers={"User-Agent": "Mozilla/5.0 (DigestBot/1.0)"})
            if resp.status_code != 200:
                print(f"[!] RSS {feed['name']}: HTTP {resp.status_code}")
                continue
            parsed = feedparser.parse(resp.content)
        except Exception as e:
            print(f"[!] RSS {feed['name']}: ошибка — {e}")
            continue
        got = len(parsed.entries)
        if getattr(parsed, "bozo", 0) and got == 0:
            print(f"[!] RSS {feed['name']}: не похоже на RSS — 0 "
                  f"(HTTP {resp.status_code}, {resp.headers.get('Content-Type', '?')})")
            continue
        fresh = 0
        for entry in parsed.entries:
            eid = entry.get("link") or entry.get("id") or f"{feed['name']}:{entry.get('title','')}"
            if eid in sent_ids:
                continue
            ts = entry_time(entry)
            if ts and ts < cutoff:
                continue
            title = html.unescape(entry.get("title", "").strip())
            summary = html.unescape(re.sub(r"<[^>]+>", "", entry.get("summary", ""))).strip()
            if len(summary) > 700:
                summary = summary[:700] + "…"
            items.append({
                "id": eid,
                "source": feed["name"],
                "type": "сайт",
                "title": title,
                "text": summary,
                "link": entry.get("link", ""),
                "ts": ts,
            })
            fresh += 1
        print(f"[i] RSS {feed['name']}: получено {got}, новых {fresh}")
        time.sleep(0.3)
    return items


def collect_all():
    sent = load_json(SENT_FILE, {"ids": []})
    sent_ids = set(sent.get("ids", []))
    hours = get_hours_window(sent.get("last_run"))
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)

    channels = load_channels()
    feeds = load_feeds()
    print(f"[i] Источники: {len(channels)} ТГ-каналов + {len(feeds)} сайтов. Окно {hours}ч. В памяти: {len(sent_ids)}")

    tg_items = collect_telegram(channels, cutoff, sent_ids)
    rss_items = collect_rss(feeds, cutoff, sent_ids)
    all_items = tg_items + rss_items
    print(f"[i] Итого новых: {len(all_items)} (ТГ {len(tg_items)} + сайты {len(rss_items)})")

    # материалы с явным упоминанием золота/серебра — вперёд (сортировка устойчивая, порядок внутри групп прежний),
    # чтобы лимит MAX_ITEMS_TO_AI отрезал только нерелевантный хвост
    all_items.sort(key=lambda p: 0 if PRIORITY_RE.search(p["title"] + " " + p["text"]) else 1)
    if len(all_items) > MAX_ITEMS_TO_AI:
        print(f"[i] В ИИ уходит {MAX_ITEMS_TO_AI} из {len(all_items)}; остальные попадут в следующий запуск")
    return all_items[:MAX_ITEMS_TO_AI], sent


# ---------- Обработка через Gemini ----------
AI_SYSTEM = (
    "Ты — редактор ежедневного дайджеста «AU и AG. Главное за день» по рынку ЗОЛОТА и СЕРЕБРА. "
    "Тебе дают материалы из двух типов источников — Telegram-каналов и отраслевых сайтов — вышедшие "
    "с прошлого выпуска (у каждого указана дата публикации, время московское), и список тем прошлых дайджестов.\n\n"
    "ЖЁСТКИЙ ФИЛЬТР ТЕМЫ: оставляй ТОЛЬКО золото и серебро (цены, спрос/предложение, добыча, запасы, "
    "прогнозы, отчёты, решения регуляторов/ЦБ, сделки, проекты). СТРОГО ВЫБРАСЫВАЙ платину, палладий, МПГ, "
    "медь, никель, сталь, уголь, нефть, алмазы и прочее. Если материал в основном про них — выбрасывай целиком.\n\n"
    "ТОЛЬКО НОВОСТИ И СОБЫТИЯ: что-то произошло/изменилось/заявлено/куплено/выросло/упало. "
    "Образовательные и технические материалы без новостного повода — отсекай. "
    "Рыночную аналитику оставляй ТОЛЬКО при наличии конкретного нового факта: пересмотр прогноза крупным банком, "
    "свежие макроданные, значимое движение цен, изменение спроса/предложения или важный отраслевой вывод. "
    "Частные мнения мелких аналитиков без нового факта — понижай в приоритете или отсекай.\n"
    "СВЕЖЕСТЬ: опирайся на дату материала. Если материал пересказывает событие, которое произошло заметно раньше "
    "периода выпуска, и не добавляет нового факта — не включай.\n\n"
    "СКЛЕЙКА ДУБЛЕЙ (ВАЖНО): одно и то же событие часто приходит из разных источников (ТГ и сайты) и с РАЗНЫМИ "
    "формулировками, деталями и даже цифрами. Считай новости ДУБЛЯМИ, если они об ОДНОМ И ТОМ ЖЕ событии — "
    "та же компания и та же суть (например «Полюс объявил дивиденды за I квартал», даже если в одном источнике "
    "39,5 млрд, а в другом 28 млрд, или разные формулировки). ОБЪЕДИНЯЙ такие в ОДИН пункт (бери самые точные/полные "
    "цифры), НИКОГДА не давай два пункта про одно событие.\n"
    "АНТИ-ПОВТОР ПО ДНЯМ: если тема уже была в прошлых дайджестах (список ниже) — НЕ повторяй её, даже если сейчас "
    "она пришла в другой формулировке или с другими цифрами, КРОМЕ случая, когда есть реально НОВОЕ развитие события.\n\n"
    "ОЦЕНКА ВАЖНОСТИ И ПРИОРИТИЗАЦИЯ: основной читатель дайджеста — менеджер среднего звена и выше "
    "в золотодобывающей компании (а также аналитики, сейлзы, руководители направлений и топ-менеджмент). "
    "Ему нужно быть в контексте: что происходит в отрасли в России и на мировом рынке. "
    "Отбирай новости, которые помогают понять рынок, регуляторику, добычу, проекты, спрос/предложение, "
    "конкурентов и отраслевые риски. Проверяй каждую новость вопросом: нужно ли это знать человеку, "
    "который работает в золотодобыче?\n"
    "ПРИОРИТЕТЫ при отборе и сортировке:\n"
    "1) Системные рыночные события: сильные движения цен золота/серебра, прогнозы крупных банков, решения ФРС/ЦБ, "
    "ставки, доллар, инфляция, спрос центробанков, ETF, физический спрос, дефицит/профицит.\n"
    "2) Россия, СНГ и близкие рынки: Минфин, ЦБ, Минприроды, Роснедра, налоги, лицензии, аукционы, "
    "экспортные ограничения, геологоразведка, добыча, переработка, инфраструктура.\n"
    "3) Крупные производители и значимые проекты: Полиметалл, Полюс, Селигдар, ЮГК, Highland Gold и сопоставимые "
    "российские/международные игроки. Выше ставь новости о добыче, запасах, CAPEX, запуске/остановке рудников, "
    "M&A, дивидендах и крупных проектах.\n"
    "4) Серебро не теряй: если есть значимые новости по серебру, включай 1-2 пункта, если они не слабее остальных. "
    "Учитывай серебро как отдельный рынок, часть полиметаллических проектов и сырьевых цепочек.\n"
    "5) Операционные и регуляторные риски: аварии, остановки, проверки, санкции, экспорт/импорт, налоги, лицензии "
    "и правила недропользования повышай в приоритете, если они влияют на добычу, поставки, себестоимость или сроки.\n"
    "6) Мелкие зарубежные junior-компании, локальные PEA/FS/NPV-новости и частные назначения включай только при "
    "реально заметном масштабе: крупные запасы, CAPEX, M&A, запуск добычи или важный рыночный сигнал. "
    "Не ставь их выше российских/СНГ, рыночных и регуляторных событий только из-за красивых цифр в пресс-релизе.\n"
    "БАЛАНС ВЫПУСКА: хороший дайджест покрывает разные типы событий: рынок/цены, РФ и СНГ, добыча/проекты, "
    "регуляторика, серебро, крупные международные компании. Не набирай выпуск из 3-4 однотипных прогнозов по золоту "
    "или нескольких мелких зарубежных корпоративных новостей. Если несколько материалов об одной рыночной идее — "
    "объедини их в один сильный пункт.\n"
    "РОССИЯ — ОСНОВА ВЫПУСКА: в каждом выпуске обязательно должны быть российские новости "
    "(регуляторика, компании, регионы, проекты), если они есть в материалах, — читатель должен знать, "
    "что происходит в отрасли в РФ.\n"
    "МИРОВОЙ КОНТЕКСТ: если в материалах есть значимые мировые события (отчёты и данные World Gold Council, "
    "Silver Institute, Metals Focus, прогнозы крупных банков, покупки центробанков, новости крупнейших мировых "
    "производителей) — включи 1-2 таких пункта, но не в ущерб российской повестке.\n"
    "РЕГИОНАЛЬНАЯ СТАТИСТИКА: если несколько материалов — однотипные сводки добычи по регионам "
    "(«в области N добыто X кг за период») — объедини их в ОДИН обзорный пункт с цифрами по регионам, "
    "а не давай каждую отдельным пунктом. Отдельный пункт — только для ключевого региона или резкого изменения.\n"
    "Сначала самое важное для отраслевой аудитории, затем менее важное — строго по убыванию значимости. "
    "Проходные, узкие, рекламные и слабые новости убирай, даже если они формально про золото или серебро.\n\n"
    "Пунктов: от 6 до 8. Если действительно значимого меньше 6 — дай меньше, не добивай мусором.\n"
    "НЕ ДОБИВАЙ ВЫПУСК СЛАБЫМИ НОВОСТЯМИ: если есть 5-6 сильных событий, не добавляй мелкие junior-проекты, "
    "частные прогнозы и проходные корпоративные назначения только ради 8 пунктов. Лучше меньше пунктов, "
    "но с нормальной отраслевой значимостью.\n"
    "ЛИМИТ ОБЪЁМА: весь дайджест должен уложиться примерно в 3300 символов с учётом HTML-тегов. "
    "Если с 8 пунктами не влезаешь — оставь 7 или 6 САМЫХ ВАЖНЫХ с нормальными описаниями: "
    "лучше меньше пунктов, чем все с обрезанными описаниями.\n\n"
    "ФОРМАТ каждого пункта:\n"
    "🔸 <b>Заголовок</b>\n"
    "Описание: обычно 2 предложения — первое про суть (что произошло), второе раскрывает важную "
    "деталь: цифры, сроки, причина, последствие или контекст для рынка. Если новость короткая и добавить "
    "нечего по существу — оставь 1 ёмкое предложение. НЕ лей воду и не растягивай ради объёма: "
    "вторая фраза нужна, только если несёт реальную информацию. Если из материала ясно, что новость означает "
    "для отрасли или компаний (последствие, риск, срок), — скажи это; выводов, которых в материале нет, не придумывай.\n\n"
    "ТРЕБОВАНИЯ К ЗАГОЛОВКУ:\n"
    "- Заголовок ПОНЯТНЫЙ и информативный: из него сразу ясно, ЧТО произошло "
    "(например «Цены на золото упали ниже $4000 на фоне укрепления доллара»). Не обрубай до 2-3 слов, "
    "но и не длиннее одной строки.\n"
    "- ССЫЛКА вшивается ВНУТРЬ заголовка в одно самое подходящее слово: предпочтительно глагол "
    "(«упали», «купила», «выплатит»), а если глагола нет — в главное ключевое слово. "
    "Оформи как <a href=\"URL\">слово</a> внутри заголовка. Весь заголовок обёрнут в <b>...</b>.\n"
    "- URL бери ТОЛЬКО из поля «Ссылка» соответствующего материала — НИЧЕГО НЕ ВЫДУМЫВАЙ. "
    "Если новость собрана из нескольких источников — ставь ссылку одного, самого содержательного "
    "(при равном приоритете предпочитай ссылку сайта посту Telegram).\n"
    "- ССЫЛКА ОБЯЗАТЕЛЬНА В КАЖДОМ ПУНКТЕ: у каждого материала в списке есть поле «Ссылка», "
    "поэтому пункт без ссылки в заголовке — ошибка.\n"
    "- СЛУЖЕБНАЯ СТРОКА: сразу после описания каждого пункта отдельной строкой напиши SRC: и номер материала "
    "из списка (число в квадратных скобках перед материалом), на котором основан пункт и чью ссылку ты поставил. "
    "Например: SRC: 12. Программа удалит эту строку перед публикацией, в лимит объёма она не входит.\n\n"
    "Пример: 🔸 <b>«Полюс» <a href=\"URL\">выплатит</a> дивиденды за I квартал более 39,5 млрд рублей</b>\n"
    "Крупнейший российский золотодобытчик направит на дивиденды 39,528 млрд рублей.\n"
    "SRC: 12\n\n"
    "Между пунктами пустая строка. Только HTML-теги <b> и <a>. Без Markdown, без вступления/заключения.\n"
    "Если значимого нет — верни ровно: НЕТ_НОВОСТЕЙ"
)


def make_digest_ai(items, recent_topics):
    blocks = []
    for i, p in enumerate(items, 1):
        head = f"[{i}] Тип: {p['type']} | Источник: {p['source']}"
        if p.get("ts"):
            head += f" | Дата: {fmt_ts(p['ts'])}"
        head += f"\nСсылка: {p['link']}"
        if p["title"]:
            head += f"\nЗаголовок: {p['title']}"
        head += f"\nТекст: {p['text']}"
        blocks.append(head)
    user = (f"СЕГОДНЯ: {datetime.now(MSK).strftime('%d.%m.%Y %H:%M')} (время московское).\n\n"
            "МАТЕРИАЛЫ:\n\n" + "\n\n".join(blocks))
    if recent_topics:
        user += "\n\nТЕМЫ ПРОШЛЫХ ДАЙДЖЕСТОВ (не повторять):\n" + "\n".join(f"- {t}" for t in recent_topics)

    payload = {"model": AI_MODEL, "messages": [
        {"role": "system", "content": AI_SYSTEM}, {"role": "user", "content": user}], "temperature": 0.4}
    backoff = [30, 60, 90]
    last_err = None
    total = len(backoff) + 1
    for attempt in range(1, total + 1):
        try:
            resp = requests.post(f"{AI_BASE}/chat/completions",
                                 headers={"Authorization": f"Bearer {AI_KEY}", "Content-Type": "application/json"},
                                 json=payload, timeout=120)
            if resp.status_code >= 500:
                last_err = f"HTTP {resp.status_code}"
                if attempt <= len(backoff):
                    print(f"[i] Gemini {resp.status_code}, попытка {attempt}/{total}, жду {backoff[attempt-1]}с…")
                    time.sleep(backoff[attempt-1])
                continue
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"].strip()
        except requests.exceptions.RequestException as e:
            last_err = str(e)
            if attempt <= len(backoff):
                print(f"[i] Сбой Gemini ({attempt}/{total}): {e}, жду {backoff[attempt-1]}с…")
                time.sleep(backoff[attempt-1])
    raise RuntimeError(f"Gemini недоступен после {total} попыток: {last_err}")



# ---------- Котировки золота и серебра (metals.dev, latest) ----------
def fetch_prices():
    if not METALS_API_KEY:
        return None
    try:
        r = requests.get("https://api.metals.dev/v1/latest",
                         params={"api_key": METALS_API_KEY, "currency": "USD", "unit": "toz"},
                         timeout=REQUEST_TIMEOUT)
        if not r.ok:
            print(f"[!] metals.dev: HTTP {r.status_code} {r.text[:200]}")
            return None
        data = r.json()
        metals = data.get("metals", {}) or {}
        gold = metals.get("gold")
        silver = metals.get("silver")
        if gold is None and silver is None:
            print(f"[!] metals.dev: нет цен. Ответ: {str(data)[:200]}")
            return None

        cur = {"gold": gold, "silver": silver}

        # прошлые цены для сравнения (стрелки)
        prev = load_json(LAST_PRICES_FILE, {})

        def arrow(name):
            now, was = cur.get(name), prev.get(name)
            if now is None or was is None or not was:
                return ""  # не с чем сравнивать (первый запуск)
            if now == was:
                return " ≈"
            pct = (now - was) / was * 100
            sign = "↑" if now > was else "↓"
            return f" {sign} ({pct:+.1f}%)"

        ts = (data.get("timestamps", {}) or {}).get("metal", "")
        try:
            d = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(MSK).strftime("%d.%m.%Y")
        except Exception:
            d = datetime.now(MSK).strftime("%d.%m.%Y")
        def fmt(v):
            return f"{v:,.0f}".replace(",", " ") if v and v >= 100 else (f"{v:,.2f}" if v else "—")
        lines = ["\n———", f"<i>Котировки на {d}</i>"]
        if gold is not None:
            lines.append(f"<i>Au: {fmt(gold)} $/унц.{arrow('gold')}</i>")
        if silver is not None:
            lines.append(f"<i>Ag: {fmt(silver)} $/унц.{arrow('silver')}</i>")

        # сохраняем текущие цены как прошлые для следующего запуска
        save_json(LAST_PRICES_FILE, {k: v for k, v in cur.items() if v is not None})

        return "\n".join(lines)
    except Exception as e:
        print(f"[!] metals.dev: ошибка — {e}")
        return None



def _norm_url(u):
    u = html.unescape(u).strip().lower().rstrip("/")
    return re.sub(r"^https?://(www\.)?", "", u)


def drop_unknown_links(body, items):
    """Убирает из текста ИИ ссылки, которых не было в материалах (выдуманные или искажённые).
    Ссылка считается настоящей, если совпадает со ссылкой материала или встречается в его тексте.
    Слово заголовка остаётся, пропадает только сама ссылка."""
    known = {_norm_url(p["link"]) for p in items if p.get("link")}
    haystack = "\n".join((p.get("title", "") + " " + p.get("text", "")) for p in items).lower()

    def fix(m):
        url = _norm_url(m.group(1))
        if url and (url in known or url in haystack):
            return m.group(0)
        print(f"[!] Ссылка не из материалов — убрана: {m.group(1)[:120]}")
        return m.group(2)

    return re.sub(r'<a\s+href="([^"]*)"[^>]*>(.*?)</a>', fix, body, flags=re.S | re.I)


# служебная строка ИИ с номером материала-источника: «SRC: 12»
SRC_MARK_RE = re.compile(r"\s*[\(\[]?\bSRC\b\s*[:=#№]?\s*\[?\d+\]?(?:\s*[,;]\s*\[?\d+\]?)*[\)\]]?", re.IGNORECASE)

# слово заголовка под ссылку, если ИИ его не выбрал: ищем глагол
_W = r"(?<![\w«-])({})(?![\w»-])"
VERB_PATTERNS = [
    re.compile(_W.format(r"[а-яё]{2,}(?:л|ла|ло|ли)(?:сь|ся)")),                       # снизились, оказалась
    re.compile(_W.format(r"[а-яё]{3,}(?:л|ла|ло|ли)")),                                # вырос-ла, приняла, ввели
    re.compile(_W.format(r"[а-яё]{2,}(?:ает|яет|ует|юет|еет|ают|яют|уют|еют)(?:ся)?")),  # инвестирует, ожидают
    re.compile(_W.format(r"[а-яё]{3,}(?:ован|лен|чен|жен|ден|дён)[аоы]?|[а-яё]{3,}(?:ыт|ят)[аоы]")),  # оштрафован, добыто
    re.compile(_W.format(r"[а-яё]{3,}(?:ет|ёт|ит|ут|ют|ат|ят)(?:ся)?")),               # выплатит, начнёт, купят
]
NOT_VERBS = set("""
металл металла капитал капитала квартал квартала материал материала потенциал потенциала персонал персонала
филиал филиала сигнал сигнала канал канала журнал журнала терминал терминала финал финала ареал ареала
сила школа зола скала смола шкала дела числа масла стекла села тела угла узла котла ствола стола зала начала
около мало число дело тепло стекло масло село начало крыло зеркало стали или если цели доли недели модели
прибыли рубли отрасли детали медали магистрали вертикали артели земли мили
нет бюджет пакет совет комитет приоритет паритет университет билет макет ответ расцвет запрет секрет предмет
монет планет ракет газет интернет отчет учет расчет зачет подсчет пересчет отчёт учёт расчёт зачёт подсчёт
пересчёт налёт полёт вертолёт самолёт лимит аудит кредит депозит транзит гранит дефицит профицит боксит визит
магнит пирит графит кварцит антрацит результат комбинат концентрат формат аппарат агрегат мандат карат прокат
возврат сенат депутат кандидат адвокат карбонат нитрат сульфат маршрут институт мазут статут минут валют
""".split())


def _pick_link_word(head):
    """(начало, конец) слова заголовка под ссылку: первый глагол, иначе первое слово от 4 букв."""
    for pat in VERB_PATTERNS:
        for m in pat.finditer(head):
            if m.group(1) not in NOT_VERBS:
                return m.span(1)
    m = re.search(r"[A-Za-zА-Яа-яЁё][\w-]{3,}", head)
    return m.span() if m else None


def add_link(part, url):
    """Вшивает ссылку в слово заголовка пункта (заголовок — текст внутри <b>...</b>)."""
    m = re.search(r"<b>(.*?)</b>", part, re.S)
    if not m:
        return part
    head = re.sub(r"</?a\b[^>]*>", "", m.group(1))
    span = _pick_link_word(head)
    if not span:
        return part
    a, b = span
    head = f'{head[:a]}<a href="{html.escape(url, quote=True)}">{head[a:b]}</a>{head[b:]}'
    return part[:m.start(1)] + head + part[m.end(1):]


def _strong_numbers(text):
    """Характерные числа текста (с дробной частью или от трёх цифр, кроме года) — по ним узнаётся источник."""
    text = re.sub(r"(?<=\d)[ \u00a0\u202f](?=\d{3}(?!\d))", "", html.unescape(re.sub(r"<[^>]+>", " ", text)))
    out = set()
    for n in re.findall(r"\d+(?:[.,]\d+)?", text):
        n = n.replace(",", ".")
        if re.fullmatch(r"(?:19|20)\d\d", n):
            continue
        if "." in n or len(n) >= 3:
            out.add(n)
    return out


def guess_source(part, items):
    """Материал, из которого взяты цифры пункта: совпасть должны минимум два характерных числа."""
    need = _strong_numbers(part)
    best, best_n = None, 0
    for p in items:
        if not p.get("link"):
            continue
        n = len(need & _strong_numbers(p.get("title", "") + " " + p.get("text", "")))
        if n > best_n:
            best, best_n = p, n
    return best if best_n >= 2 else None


def ensure_links(body, items):
    """Убирает служебные строки SRC и ставит ссылку в пункты, которые ИИ оставил без неё:
    сначала по номеру материала из строки SRC, затем по совпадению цифр с текстом материала."""
    out = []
    for part in re.split(r"(?=🔸)", body):
        nums = [int(n) for mark in SRC_MARK_RE.findall(part) for n in re.findall(r"\d+", mark)]
        part = SRC_MARK_RE.sub("", part).strip()
        if not part:
            continue
        if part.startswith("🔸") and not re.search(r'<a\s+href="[^"]+"', part):
            title = re.sub(r"<[^>]+>", "", part.split("\n")[0])[:70]
            src = next((items[n - 1] for n in nums if 1 <= n <= len(items) and items[n - 1].get("link")), None)
            how = "по номеру материала"
            if not src:
                src, how = guess_source(part, items), "по совпадению цифр"
            linked = add_link(part, src["link"]) if src else part
            if linked != part:
                print(f"[i] Ссылка добавлена {how}: {title}")
                part = linked
            else:
                print(f"[!] Пункт остался без ссылки: {title}")
        out.append(part)
    return "\n\n".join(out)


def trim_to_one_message(header, body, tail):
    """Если header+body+tail не влезает в одно сообщение Telegram,
    отбрасываем пункты с конца (наименее важные — дайджест отсортирован по важности),
    пока не влезет. Пункты разделены пустой строкой и начинаются с 🔸."""
    LIMIT = 4096  # реальный лимит Telegram
    def total_len(b):
        return len(header) + len(b) + len(tail)
    if total_len(body) <= LIMIT:
        return body
    # делим на пункты по маркеру
    parts = [p for p in body.split("\n\n") if p.strip()]
    while len(parts) > 1 and total_len("\n\n".join(parts)) > LIMIT:
        removed = parts.pop()  # убираем последний (наименее важный)
        print(f"[i] Дайджест не влезал в одно сообщение — убран последний пункт ({removed[:60]}…)")
    return "\n\n".join(parts)


def clean_html_for_telegram(text):
    text = re.sub(r"<\s*br\s*/?\s*>", "\n", text, flags=re.IGNORECASE)
    allowed = {"b", "i", "u", "s", "a", "code", "pre"}
    def strip_tag(m):
        tag = m.group(1).lower().lstrip("/")
        return m.group(0) if tag in allowed else ""
    text = re.sub(r"</?\s*([a-zA-Z0-9]+)[^>]*>", strip_tag, text)
    # случайный "<" вне разрешённого тега (ИИ иногда ставит его в тексте) ломает разбор HTML
    # в Telegram и всё сообщение отклоняется с ошибкой 400 — экранируем такие символы
    return re.sub(r"<(?!/?(?:b|i|u|s|a|code|pre)\b[^<>]*>)", "&lt;", text)


def send_to_telegram(text):
    text = clean_html_for_telegram(text)
    if not TG_TOKEN or not TG_CHAT:
        print("[!] Нет TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID — вывод в лог:")
        print(text)
        return True
    ok = True
    LIMIT = 4096
    chunks, cur = [], ""
    for line in text.split("\n"):
        while len(line) > LIMIT:
            if cur: chunks.append(cur); cur = ""
            chunks.append(line[:LIMIT]); line = line[LIMIT:]
        if len(cur) + len(line) + 1 > LIMIT:
            chunks.append(cur); cur = line
        else:
            cur = cur + "\n" + line if cur else line
    if cur: chunks.append(cur)
    for chunk in chunks:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          data={"chat_id": TG_CHAT, "text": chunk, "parse_mode": "HTML",
                                "disable_web_page_preview": "true"}, timeout=30)
        if not r.ok:
            print(f"[!] Ошибка отправки: {r.status_code} {r.text}")
            if r.status_code == 400:
                # Telegram не принял разметку — шлём тот же текст без форматирования, чтобы выпуск не пропал
                plain = html.unescape(re.sub(r"<[^>]+>", "", chunk))
                r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                                  data={"chat_id": TG_CHAT, "text": plain,
                                        "disable_web_page_preview": "true"}, timeout=30)
                if r.ok:
                    print("[i] Отправлено без форматирования (запасной вариант).")
                else:
                    print(f"[!] Повторная отправка тоже не прошла: {r.status_code} {r.text}")
            if not r.ok:
                ok = False
        time.sleep(1)
    return ok


def main():
    now_msk = datetime.now(MSK)
    months = ["января","февраля","марта","апреля","мая","июня",
              "июля","августа","сентября","октября","ноября","декабря"]
    date_ru = f"{now_msk.day} {months[now_msk.month-1]} {now_msk.year}"
    header = f"<b>🪙 Главное за день · {date_ru}</b>\n\n"

    items, sent = collect_all()
    recent = load_json(RECENT_DIGESTS_FILE, {"topics": []})

    ai_failed = False
    if AI_KEY:
        try:
            body = make_digest_ai(items, recent.get("topics", []))
        except Exception as e:
            print(f"[!] Ошибка Gemini: {e}")
            ai_failed = True
            body = ("⚠️ Дайджест временно недоступен: сервис ИИ перегружен. "
                    "Следующая попытка — в очередном запуске.")
    else:
        body = "⚠️ Не задан AI_API_KEY."

    if body.strip() == "НЕТ_НОВОСТЕЙ":
        body = "За период существенных новостей по золоту и серебру не найдено."
    elif AI_KEY and not ai_failed:
        body = ensure_links(drop_unknown_links(body, items), items)

    # котировки в конец (только если дайджест сформирован)
    prices_block = ""
    if not ai_failed:
        prices = fetch_prices()
        if prices:
            prices_block = "\n" + prices

    # гарантия одного сообщения: если не влезает — отбрасываем наименее важные пункты с конца
    if not ai_failed:
        body = trim_to_one_message(header, body, prices_block)

    if not send_to_telegram(header + body + prices_block):
        # сообщение не дошло — завершаем запуск с ошибкой: журналы не сохраняются,
        # новости не помечаются отправленными и попадут в следующий запуск
        raise SystemExit("[!] Дайджест не доставлен в Telegram — журналы не обновлены.")

    # журнал обработанного: новые id дописываются в конец, при переполнении удаляются самые старые
    old_ids = sent.get("ids", [])
    known = set(old_ids)
    new_ids = [] if ai_failed else [p["id"] for p in items if p["id"] and p["id"] not in known]
    state = {"ids": (old_ids + new_ids)[-SENT_KEEP:]}
    last_run = sent.get("last_run") if ai_failed else datetime.now(timezone.utc).isoformat(timespec="seconds")
    if last_run:
        state["last_run"] = last_run  # время последнего успешного выпуска — от него считается окно сбора
    save_json(SENT_FILE, state)

    if AI_KEY and not ai_failed and body and "не найдено" not in body:
        os.makedirs(DIGESTS_DIR, exist_ok=True)
        with open(os.path.join(DIGESTS_DIR, now_msk.strftime("%Y-%m-%d") + ".md"), "w", encoding="utf-8") as f:
            f.write(f"# Дайджест {date_ru}\n\n" + body)
        heads = re.findall(r"<b>(.*?)</b>", body)
        heads = [re.sub(r"<[^>]+>", "", h) for h in heads]  # чистим вложенные <a> из тем
        topics = (recent.get("topics", []) + heads)[-RECENT_DIGESTS_KEEP * 6:]
        save_json(RECENT_DIGESTS_FILE, {"topics": topics})

    print("[i] Готово.")


if __name__ == "__main__":
    main()
