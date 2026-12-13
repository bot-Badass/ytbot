#!/usr/bin/env python3
"""Офлайн-прогін усіх екранів прикорму на тимчасовій базі.

Підміняє Telegram-обʼєкти качиними двійниками і проходить сценарій:
онбординг → конструктор тарілки → бібліотека → реакція → тарілки → рецепти →
щоденник → зростання → налаштування → нагадування.
Запуск: python3 tools/feed_smoke.py
"""
from __future__ import annotations

import asyncio
import calendar
import html.parser
import json
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from feed import db  # noqa: E402

db.DB_PATH = Path(tempfile.mkdtemp()) / "smoke.sqlite3"

from feed import catalog, feedback, growth, handlers, reminders, rich, search, suggest, ui  # noqa: E402
from telegram import InlineKeyboardMarkup as M  # noqa: E402
from telegram.ext import ApplicationHandlerStop  # noqa: E402

ALLOWED_TAGS = {"b", "i", "u", "s", "code", "pre", "a", "tg-spoiler", "br", "blockquote"}
RICH_TAGS = ALLOWED_TAGS | {"strong", "em", "h1", "h2", "h3", "h4", "h5", "h6", "p", "ul", "ol", "li",
                            "table", "tr", "td", "th", "details", "summary", "footer", "hr", "mark"}
VOID_TAGS = {"br", "hr"}
errors: list[str] = []
screens = 0


class Checker(html.parser.HTMLParser):
    def __init__(self, where: str, allowed: set[str] = ALLOWED_TAGS):
        super().__init__()
        self.where = where
        self.allowed = allowed
        self.stack: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in self.allowed:
            errors.append(f"{self.where}: тег <{tag}> Telegram не приймає")
        elif tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in VOID_TAGS:
            return
        if not self.stack or self.stack.pop() != tag:
            errors.append(f"{self.where}: незакритий/зайвий </{tag}>")


def check_text(where: str, text: str, allowed: set[str] = ALLOWED_TAGS, limit: int = 4096) -> None:
    global screens
    screens += 1
    if len(text) > limit:
        errors.append(f"{where}: {len(text)} символів, ліміт Telegram {limit}")
    p = Checker(where, allowed)
    p.feed(text)
    if p.stack:
        errors.append(f"{where}: не закрито {p.stack}")


def check_rich(where: str, html_: str) -> str:
    """Rich-екран і його запасний звичайний варіант. Повертає запасний текст для асертів."""
    check_text(f"{where}:rich", html_, RICH_TAGS, rich.RICH_LIMIT)
    screens_before = screens
    plain = rich.to_tg(html_)
    check_text(f"{where}:plain", plain)
    globals()["screens"] = screens_before
    return plain


widest = ("", 0, 0)


def check_kb(where: str, kb) -> None:
    global widest
    if kb is None or not hasattr(kb, "inline_keyboard"):
        return
    buttons = 0
    for row in kb.inline_keyboard:
        for btn in row:
            buttons += 1
            if btn.callback_data and len(btn.callback_data.encode()) > 64:
                errors.append(f"{where}: callback_data завелика: {btn.callback_data}")
    size = len(json.dumps(kb.to_dict(), ensure_ascii=False).encode())
    if buttons > widest[1]:
        widest = (where, buttons, size)
    if buttons > 100:
        errors.append(f"{where}: {buttons} кнопок, Telegram стільки не намалює")
    if size > 8000:
        errors.append(f"{where}: клавіатура {size} байт, ліміт близько 8 КБ")


def callbacks(kb) -> list[str]:
    """Усі callback_data останньої клавіатури (rich - json-рядок, звичайна - обʼєкт)."""
    if not kb:
        return []
    if isinstance(kb, str):
        kb = json.loads(kb)
    if isinstance(kb, dict):
        return [b.get("callback_data", "") for row in kb["inline_keyboard"] for b in row]
    return [b.callback_data for row in kb.inline_keyboard for b in row]


class Sent(list):
    """Екрани по черзі. Повідомлення про досягнення йдуть окремо (ach), бо приходять
    після екрана дії, і тоді sent[-1] перестав би бути цим екраном."""
    def __init__(self):
        super().__init__()
        self.ach: list[str] = []

    def append(self, text):
        (self.ach if "досягнення!</b>" in str(text) else super()).append(text)


class Bot:
    def __init__(self):
        self.sent: list[str] = Sent()
        self.photos: list[tuple[int, str]] = []
        self.to: list[tuple[int, str]] = []   # кому пішло через send_message
        self.next_id = 1
        self.last_kb = ""

    async def do_api_request(self, endpoint, api_kwargs=None, **kw):
        a = api_kwargs or {}
        where = f"{endpoint}"
        text = check_rich(where, a["rich_message"]["html"])
        check_kb(where, M.de_json(a["reply_markup"], None) if a.get("reply_markup") else None)
        self.last_kb = a.get("reply_markup") or ""
        self.sent.append(text)
        self.next_id += 1
        return {"message_id": self.next_id}

    async def edit_message_text(self, text, **kw):
        check_text("bot.edit", text)
        check_kb("bot.edit", kw.get("reply_markup"))
        self.sent.append(text)

    async def send_photo(self, chat_id, photo, caption="", **kw):
        check_text("bot.photo", caption)
        check_kb("bot.photo", kw.get("reply_markup"))
        self.photos.append((chat_id, caption))
        self.sent.append(caption)

    async def send_message(self, chat_id, text, **kw):
        check_text("bot.send", text)
        check_kb("bot.send", kw.get("reply_markup"))
        self.sent.append(text)
        self.to.append((chat_id, text))
        self.next_id += 1
        return _Msg(self.next_id)


class Chat:
    def __init__(self, bot, cid):
        self.bot, self.id = bot, cid

    async def send_message(self, text, **kw):
        check_text("chat.send", text)
        check_kb("chat.send", kw.get("reply_markup"))
        self.bot.sent.append(text)


class Message:
    def __init__(self, bot, text=""):
        self.bot, self.text = bot, text

    async def reply_text(self, text, **kw):
        check_text("reply", text)
        check_kb("reply", kw.get("reply_markup"))
        self.bot.last_kb = kw.get("reply_markup") or ""
        self.bot.sent.append(text)


class _Msg:
    def __init__(self, message_id=1):
        self.message_id = message_id


class Query:
    def __init__(self, bot, data):
        self.bot, self.data = bot, data
        self.message = _Msg()
        self.last = ""
        self.answered = False

    async def answer(self, text=None, show_alert=False):
        # Telegram приймає одну відповідь на натискання; другу (з алертом) губить мовчки
        assert not self.answered, f"подвійний answer() на {self.data}"
        self.answered = True

    async def edit_message_text(self, text, **kw):
        check_text(f"edit[{self.data}]", text)
        check_kb(f"edit[{self.data}]", kw.get("reply_markup"))
        self.last = text
        self.bot.sent.append(text)


class User:
    def __init__(self, uid, name):
        self.id, self.first_name, self.username = uid, name, name.lower()


class Update:
    def __init__(self, bot, user, *, data=None, text=None):
        self.callback_query = Query(bot, data) if data else None
        self.message = Message(bot, text) if text is not None else None
        self.effective_user = user
        self.effective_chat = Chat(bot, user.id)
        self._bot = bot

    def get_bot(self):
        return self._bot


class _Job:
    def __init__(self, jq, name, at, data):
        self.jq, self.name, self.at, self.data = jq, name, at, data

    def schedule_removal(self):
        self.jq.jobs.remove(self)


class JobQueue:
    """Лише облік: які щоденні задачі стоять і на котру."""
    def __init__(self):
        self.jobs: list[_Job] = []

    def run_daily(self, callback, time, name=None, data=None):
        self.jobs.append(_Job(self, name, time, data))

    def get_jobs_by_name(self, name):
        return [j for j in self.jobs if j.name == name]


class Context:
    jq = JobQueue()   # одна черга на всіх, як у справжньому застосунку

    def __init__(self, bot, args=None):
        self.bot = bot
        self.args = args or []
        self.user_data: dict = {}
        self.job_queue = Context.jq


async def main() -> None:
    bot = Bot()
    max_u = User(101, "Max")
    wife = User(202, "Olia")
    ctx = Context(bot)
    ctx_wife = Context(bot)

    async def press(data, user=max_u, c=None):
        await handlers.on_button(Update(bot, user, data=data), c or ctx)

    async def say(text, user=max_u, c=None):
        try:
            await handlers.on_text(Update(bot, user, text=text), c or ctx)
        except ApplicationHandlerStop:
            pass

    # ── інструкція доступна ще до профілю ──
    await handlers.cmd_start(Update(bot, max_u, text="/start"), ctx)
    await press("f:guide")
    for key in ui.GUIDE_ORDER:
        await press(f"f:guide:{key}")
    await handlers.cmd_help(Update(bot, max_u, text="/help"), ctx)
    assert db.q1("SELECT user_id FROM subscriber WHERE user_id=?", (max_u.id,)), \
        "підписник не потрапив у базу"

    # ── онбординг ──
    await press("f:setup")
    await say("Аліса")
    await say("15.01.2026")
    await press("f:sex:girls")
    child = db.child_of(max_u.id)
    assert child and child["name"] == "Аліса", "профіль не створився"
    # старі родини стилю не мають: картка новинок на головній, поки не натиснуть
    await press("f:home")
    assert "Два оновлення" in bot.sent[-1], "картки новинок немає"
    await press("f:news:later")
    assert "Два оновлення" not in bot.sent[-1] and db.get_kv(child["family_id"], "style") == ""
    db.run("DELETE FROM kv WHERE key=?", (ui.NEWS_KEY,))
    await press("f:home")
    await press("f:news:blw")
    assert db.get_kv(child["family_id"], "style") == "blw", "вибір з картки не збережено"
    await press("f:home")
    assert "Два оновлення" not in bot.sent[-1]
    print("картка новинок: показ, «Пізніше», вибір подачі")
    print(f"профіль: {child['name']}, {growth.age_text(ui.birth_date(child))}, {child['sex']}")

    # ── конструктор тарілки ──
    await press("f:new")
    for group in ["fav"] + catalog.GROUP_ORDER:
        await press(f"f:grp:{group}")
    for code in ["garbuz", "grechka", "indychka", "oliia"]:
        await press(f"f:sel:{code}")
    await press("f:sel:oliia")   # зняти
    await press("f:sel:oliia")   # повернути
    await press("f:save")
    await press("f:save:lunch")
    meals = db.meals_between(child["id"], 0, db.now() + 1)
    assert len(meals) == 1, f"прийомів {len(meals)}, очікував 1"
    record = next((s for s in bot.sent if s.startswith("✅ <b>")), None)
    assert record, "запис про прийом їжі не потрапив у чат"
    await press("f:home")
    assert record in bot.sent, "запис зник після навігації"
    assert not any(s.startswith("✅ <b>") and "Головна" in s for s in bot.sent)
    print("запис у чаті:", record.replace("<b>", "").replace("</b>", "").split(chr(10))[0])
    assert set(db.meal_codes(meals[0]["id"])) == {"garbuz", "grechka", "indychka", "oliia"}
    assert len(db.intro_map(child["id"])) == 4
    nudges = db.due_nudges(db.now() + 10 * 86400)
    assert len(nudges) == 8, f"нагадувань {len(nudges)}, очікував 8 (4 продукти × 2)"
    print(f"прийом записано, введено {len(db.intro_map(child['id']))} продуктів, "
          f"нагадувань {len(nudges)}")

    # ── ліміт тарілки: зайвий продукт не додається, а алерт іде єдиною відповіддю ──
    from feed.handlers import MAX_PLATE
    await press("f:new")
    for code in list(catalog.products())[:MAX_PLATE + 2]:
        await press(f"f:sel:{code}")
    assert len(ctx.user_data["draft"]) == MAX_PLATE, ctx.user_data["draft"]
    await press("f:home")
    assert ctx.user_data["draft"] == []
    print(f"ліміт тарілки {MAX_PLATE} продуктів працює")

    # ── бібліотека: кожна група і КОЖНА картка ──
    await press("f:lib")
    for group in catalog.GROUP_ORDER:
        await press(f"f:lg:{group}")
    for code in catalog.products():
        await press(f"f:p:{code}")
    print(f"картки продуктів: {len(catalog.products())} перевірено")

    # ── реакції ──
    await press("f:react:garbuz")
    for kind, _ in catalog.REACTIONS:
        await press(f"f:rx:garbuz:{kind}")
    assert db.intro_map(child["id"])["garbuz"]["status"] == "watch"
    await press("f:rxnote:garbuz")
    await say("зʼявився невеликий висип на щоках")
    rx = db.reactions(child["id"])
    assert rx and rx[0]["note"], "нотатка до реакції не збереглася"
    await press("f:st:garbuz:ok")
    assert db.intro_map(child["id"])["garbuz"]["status"] == "ok"
    await press("f:rxlog")
    print(f"реакцій записано: {len(rx)}, статуси перемикаються")

    # ── тарілки і рецепти ──
    for band, _, _, _ in catalog.AGE_BANDS:
        await press(f"f:plates:{band}")
    for p in catalog.plates():
        await press(f"f:pl:{p['id']}")
    await press("f:plu:p01")
    assert ctx.user_data["draft"] == catalog.plate("p01")["items"]
    await press("f:save:dinner")
    await press("f:rec")
    await press("f:rec:all")
    await press("f:rec:all:p1")                  # друга сторінка списку рецептів
    await press("f:rec:all:p99")                 # завеликий номер не ламає
    for r in catalog.recipes():
        await press(f"f:r:{r['id']}")
    await press("f:rfridge")
    await press("f:rfind")
    await say("курка")
    assert "🔍" in bot.sent[-1] and "Рецептів" in bot.sent[-1], bot.sent[-1]
    await press("f:rfind")
    await say("гарбузовий суп")                  # пошук за НАЗВОЮ страви
    assert "Гарбуз" in bot.sent[-1], bot.sent[-1]
    await press("f:rfind")
    await say("хтозна що")                       # має попросити ще раз
    ctx.user_data.pop("await", None)
    from feed import search
    named = search.recipes_by_name("сирники")
    assert named and "ирник" in named[0]["title"], named
    assert not search.find("хтозна що")["recipes"]
    print(f"пошук за назвою страви: «сирники» -> {named[0]['title']}, "
          f"«гарбузовий суп» -> {search.find('гарбузовий суп')['recipes'][0]['title']}")
    found = catalog.recipes_with(["kurka"])
    assert found, "пошук рецептів за продуктом нічого не знайшов"
    covered = {c for r in catalog.recipes() for c in r["products"]}
    print(f"рецепти: {len(catalog.recipes())} штук, покрито {len(covered)} продуктів, "
          f"пошук «курка» -> {len(found)}")
    await press("f:ru:r02")
    await press("f:save:snack")
    print(f"тарілок {len(catalog.plates())}, рецептів {len(catalog.recipes())} перевірено")

    # ── генератор варіантів і «у мене вже є» ──
    from feed import suggest
    await press("f:gen")
    gen = suggest.generate(ui.months_of(child), db.intro_map(child["id"]), 6)
    assert gen, "генератор не зібрав жодної тарілки"
    for pl in gen:
        await press(f"f:gp:{suggest.encode(pl)}")
    await press(f"f:gu:{suggest.encode(gen[0])}")
    await press("f:save:dinner")
    await press("f:have")
    await say("морква і курка")
    await say("хтозна що")                       # має попросити ще раз
    await say("яблуко, йогурт")
    # найдовша можлива callback_data для згенерованої тарілки
    longest = max((suggest.encode(pl) for pl in suggest.generate(24, {}, 120)), key=len)
    payload = len(f"f:gu:{longest}".encode())
    assert payload <= 64, f"callback_data {payload} байт: {longest}"
    print(f"генератор: {len(gen)} варіантів, найдовша callback_data {payload}/64 байт")
    # вільний текст веде в пошук, а не на головну
    upd = Update(bot, max_u, text="у нас є гречка та індичка")
    await handlers.on_free_text(upd, ctx)
    assert "🔍" in bot.sent[-1] and "Продукти в запиті" in bot.sent[-1], bot.sent[-1]
    await press("f:hv")
    assert "У тебе вже є" in bot.sent[-1], bot.sent[-1]
    upd = Update(bot, max_u, text="сирники")
    await handlers.on_free_text(upd, ctx)
    assert "ирник" in bot.sent[-1], bot.sent[-1]
    print("вільний текст: «гречка та індичка» -> продукти + тарілка, «сирники» -> рецепт")

    # ── холодильник ──
    fid = db.member(max_u.id)["family_id"]
    await press("f:fr")
    await press("f:frbuy")            # порожній холодильник: список покупок з нуля
    assert ctx.user_data["buy"], "список покупок порожній"
    await press("f:frbuyall")
    assert db.pantry_codes(fid), "покупки не потрапили в холодильник"
    await press("f:fradd")
    for key in catalog.nav_keys():
        await press(f"f:fradd:{key}")
    was = "kabachok" in db.pantry_codes(fid)
    await press("f:frt:kabachok")
    assert ("kabachok" in db.pantry_codes(fid)) is not was, "тап не перемкнув продукт"
    await press("f:frt:kabachok")
    assert ("kabachok" in db.pantry_codes(fid)) is was, "повторний тап не повернув як було"
    await press("f:frtext")
    await say("морква, гречка, індичка, олія, йогурт")
    assert {"morkva", "grechka", "indychka", "oliia", "yogurt"} <= set(db.pantry_codes(fid))
    await say("хтозна що", )                 # має попросити ще раз
    ctx.user_data.pop("await", None)
    stock = db.pantry_codes(fid)
    fr_plates = suggest.stock_plates(ui.months_of(child), db.intro_map(child["id"]), stock, 6)
    assert fr_plates, "з повного холодильника не зібралась жодна тарілка"
    assert all(set(pl) <= set(stock) for pl in fr_plates), "тарілка взяла те, чого немає вдома"
    await press("f:frgen")
    for pl in fr_plates:
        await press(f"f:gp:{suggest.encode(pl)}")
    await press("f:frbuy")
    await press("f:frdel")
    await press("f:frx:morkva")
    assert "morkva" not in db.pantry_codes(fid)
    await press("f:have")
    await say("банан і кефір")
    await press("f:frput")
    assert "banan" in db.pantry_codes(fid), "«у мене вже є» не поклало в холодильник"
    print(f"холодильник: {len(db.pantry_codes(fid))} продуктів, тарілок з нього {len(fr_plates)}, "
          f"список покупок працює")
    await press("f:frclear")
    assert not db.pantry_codes(fid)
    await press("f:frtext")
    await say("гарбуз, кіноа, лосось, авокадо")

    # ── рідкісні продукти ──
    rare_codes = [c for c in catalog.products() if catalog.is_rare(c)]
    assert rare_codes, "жоден продукт не позначений як рідкісний"
    assert all(not catalog.is_rare(p["code"]) for p in catalog.by_key("veg", rare=False))
    gen_rare = suggest.generate(24, {}, 40)
    assert not any(catalog.is_rare(c) for pl in gen_rare for c in pl), \
        "генератор пропонує екзотику"
    buy = suggest.shopping(24, {}, [])
    assert not any(catalog.is_rare(c) for c, _ in buy), "список покупок пропонує екзотику"
    await press("f:lib")
    await press("f:lg:veg")
    await press("f:rare:lg:veg")                 # показати
    assert db.get_kv(fid, "rare") == "1"
    await press("f:rare:lg:veg")                 # сховати
    assert db.get_kv(fid, "rare") == "0"
    await press("f:rare:lib")
    await press("f:rare:set")
    await press("f:new")
    await press("f:rare:grp:veg")
    await press("f:fradd:veg")
    await press("f:rare:fradd:veg")
    await press("f:set")
    print(f"рідкісні: {len(rare_codes)} позицій сховано, генератор і покупки їх не беруть")

    # ── тарілка з холодильника: перша вкладка запису ──
    await press("f:frtext")
    await say("морква, гречка, індичка, олія")
    await press("f:new")
    assert ctx.user_data["grp"] == "fridge", ctx.user_data.get("grp")
    assert "З холодильника" in bot.sent[-1], bot.sent[-1]
    await press("f:sel:morkva")
    assert ctx.user_data["grp"] == "fridge", "вибір продукту зіскочив з вкладки"
    assert "З холодильника" in bot.sent[-1], bot.sent[-1]
    await press("f:grp:fav")
    await press("f:sel:grechka")
    assert ctx.user_data["grp"] == "fav", "вибір продукту зіскочив з «Часте»"
    print("запис їжі: перша вкладка це холодильник, вибір не стрибає між полицями")

    # ── запис заднім числом ──
    await press("f:new")
    await press("f:sel:morkva")
    await press("f:save")
    await press("f:day:1")                       # вчора
    await press("f:save:lunch")
    last = db.q1("SELECT ts FROM meal ORDER BY id DESC LIMIT 1")["ts"]
    y_from, y_to, _ = ui.day_bounds(-1)
    assert y_from <= last < y_to, "запис не потрапив у вчорашній день"
    assert "day" not in ctx.user_data, "обраний день не скинувся після запису"
    record = bot.sent[-2] if bot.sent[-2].startswith("✅") else bot.sent[-1]
    assert "," in record.split("·")[1], f"у записі за вчора немає дати: {record}"
    await press("f:new")
    await press("f:sel:banan")
    await press("f:save")
    await press("f:day:ask")
    from datetime import date as _date, timedelta as _td
    old = _date.today() - _td(days=5)
    await say(old.strftime("%d.%m.%Y"))
    await press("f:save:dinner")
    last = db.q1("SELECT ts FROM meal ORDER BY id DESC LIMIT 1")["ts"]
    o_from, o_to, _ = ui.bounds_of(old)
    assert o_from <= last < o_to, "запис не потрапив у вказану дату"
    await press("f:day:0")
    print(f"запис заднім числом: вчора і {old.strftime('%d.%m')} лягли у свої дні")

    # ── 11.12: дата і час до вибору продуктів, з щоденника і з вільного тексту ──
    from datetime import datetime as _dt
    kyiv_today = _dt.now(ui.TZ).date()
    await press("f:diary:-1")
    assert "f:day:1" in callbacks(bot.last_kb), "у вчорашньому щоденнику немає «Записати за вчора»"
    await press("f:day:1")                       # спершу день, потім продукти
    assert "📅 вчора" in bot.sent[-1], f"конструктор не показує дату: {bot.sent[-1][:80]}"
    await press("f:sel:kabachok")
    assert "📅 вчора" in bot.sent[-1], "дата загубилась після вибору продукту"
    await press("f:save")
    assert "вчора" in bot.sent[-1]
    await press("f:save:breakfast")
    last = db.q1("SELECT id, ts FROM meal ORDER BY id DESC LIMIT 1")
    y_from, y_to, _ = ui.day_bounds(-1)
    assert y_from <= last["ts"] < y_to, "запис з вчорашнього щоденника ліг не у вчора"
    await press("f:diary:-1")
    assert "Кабачок" in bot.sent[-1], "вчорашній запис не видно у вчорашньому щоденнику"
    await press("f:new")                          # «Записати» з головної - знову сьогодні
    assert "📅" not in bot.sent[-1].split(chr(10))[0], "дата не скинулась на сьогодні"
    await press("f:home")
    # час: «📅 Інша дата/час» → «вчора 11:30»
    await press("f:new")
    await press("f:sel:banan")
    await press("f:save")
    await press("f:day:ask")
    await say("вчора 11:30")
    assert "вчора, 11:30" in bot.sent[-1], bot.sent[-1][:120]
    await press("f:save:lunch")
    ts = db.q1("SELECT ts FROM meal ORDER BY id DESC LIMIT 1")["ts"]
    assert ui.local(ts).strftime("%d %H:%M") == (kyiv_today - _td(days=1)).strftime("%d") + " 11:30", \
        f"час не той: {ui.local(ts)}"
    # дата без продуктів у запиті → одразу конструктор з датою
    await press("f:new")
    await press("f:day:ask")
    await say("22.06")
    assert "📅" in bot.sent[-1] and "Нова тарілка" in bot.sent[-1], bot.sent[-1][:80]
    await press("f:home")
    # backdated запис не відкочує last_ts і не робить продукт «новим» удруге
    banan = db.intro_map(child["id"])["banan"]
    assert banan["last_ts"] >= banan["first_ts"]
    # живі фрази з пошуку ведуть на кнопку запису за потрібний день
    for q, want in [("Як вести продукт за вчора?", "f:day:1"),
                    ("Як вести що вперше вчора пробували?", "f:day:1"),
                    ("Ні, це було 22 червня", "f:day:"),
                    ("Сьогодні об 11:30 був прийом", "f:day:0:1130"),
                    ("Як вести продукт задеім числом?", "f:day:1"),
                    ("Новий день", "f:day:ask")]:
        await handlers.on_free_text(Update(bot, max_u, text=q), ctx)
        got = callbacks(bot.last_kb)
        assert any(c.startswith(want) for c in got), f"«{q}» -> {got}"
    # дата в тексті не перебиває інші підказки, а «що їли вчора» - це вчорашній день
    for q, want in [("вага 8.4", "f:grow"), ("Вчора бот не надіслав нагадування", "f:set"),
                    ("Як вести що вчора вперше спробували?", "f:day:1"), ("Що їли вчора?", "f:day:1"),
                    ("У нас висип, що робити?", "f:rxlog"), ("дата народження 15.01.2026", "f:diary")]:
        await handlers.on_free_text(Update(bot, max_u, text=q), ctx)
        got = callbacks(bot.last_kb)
        assert want in got and "f:fbsend" in got, f"«{q}» -> {got}"
    # покинута дата не чіпляється до запису через годину
    await press("f:day:3")
    ctx.user_data["day_ts"] -= 3600
    await press("f:r:r45")
    await press("f:ru:r45")
    assert "сьогодні" in bot.sent[-1], "стара обрана дата прилипла до нового запису"
    await press("f:home")
    await press("f:day:0:1130")
    await press("f:sel:kabachok")
    await press("f:save")
    await press("f:save:snack")
    ts = db.q1("SELECT ts FROM meal ORDER BY id DESC LIMIT 1")["ts"]
    if _dt.now(ui.TZ).strftime("%H:%M") >= "11:30":
        assert ui.local(ts).strftime("%H:%M") == "11:30", ui.local(ts)
    assert ui.local(ts).date() == kyiv_today
    # ── 11.12: страва цілком з картки рецепта ──
    r45 = catalog.recipe("r45")
    before = db.intro_map(child["id"])
    await press("f:r:r45")
    assert "f:ru:r45" in callbacks(bot.last_kb)
    await press("f:ru:r45")
    fresh45 = [c for c in r45["products"] if c not in before]
    assert ctx.user_data["draft"] == r45["products"], "страва записується не повністю"
    if fresh45:
        assert "Уперше" in bot.sent[-1], f"немає попередження про нове: {bot.sent[-1][:200]}"
    await press("f:save:lunch")
    m45 = db.q1("SELECT id FROM meal ORDER BY id DESC LIMIT 1")["id"]
    items = db.meal_codes(m45)
    assert sorted(items) == sorted(set(r45["products"])) and len(items) == len(set(items)), items
    times = {c: db.intro_map(child["id"])[c]["times"] for c in r45["products"]}
    await press("f:r:r45")
    await press("f:ru:r45")
    assert "Уперше" not in bot.sent[-1], "повторна страва знову «вперше»"
    await press("f:save:dinner")
    after = db.intro_map(child["id"])
    assert all(after[c]["times"] == times[c] + 1 for c in r45["products"]), "продукти страви задвоїлись"
    rows = db.q("SELECT code, COUNT(*) n FROM intro WHERE child_id=? GROUP BY code HAVING n>1", (child["id"],))
    assert not rows, "дубль у введених продуктах"
    # «ввели борщ, але не можу зробити запис» - пошук веде до рецепта з кнопкою запису
    await handlers.on_free_text(Update(bot, max_u, text="ввели борщ, але не можу зробити запис"), ctx)
    assert "Записати, що їли" in bot.sent[-1] and "f:r:r44:s" in callbacks(bot.last_kb), bot.sent[-1][:200]
    print(f"страва цілком: борщ з куркою {len(r45['products'])} продуктів, нових {len(fresh45)}, без дублів")

    print("запис за дату/час: з щоденника, з тексту «вчора 11:30», живі фрази -> кнопка запису")

    # ── що ввести далі ──
    await press("f:next")
    hold = suggest.holding(db.intro_map(child["id"]), db.now())
    if hold:
        assert "вводити рано" in bot.sent[-1], bot.sent[-1]
        for code in hold:
            db.set_status(child["id"], code, "ok")
        await press("f:next")
    items = suggest.next_products(ui.months_of(child), db.intro_map(child["id"]),
                                  db.pantry_codes(fid))
    assert items, "не запропоновано жодного наступного продукту"
    assert all(c not in db.intro_map(child["id"]) for c, _ in items), "пропонує вже введене"
    assert not any(catalog.is_rare(c) for c, _ in items), "пропонує екзотику"
    await press("f:nxfr")
    assert set(ctx.user_data["next"]) <= set(db.pantry_codes(fid)), \
        "«додати в холодильник» не поклало продукти"
    db.set_status(child["id"], items[0][0], "watch")
    db.touch_intro(child["id"], items[0][0], db.now())
    await press("f:next")
    assert "вводити рано" in bot.sent[-1], "правило трьох днів не спрацювало"
    print(f"що ввести далі: {len(items)} кандидати, правило трьох днів тримає паузу")

    # ── щоденник ──
    await press("f:diary")
    await press("f:diary:-1")
    await press("f:diary:-30")
    await press("f:stats")
    meals = db.meals_between(child["id"], 0, db.now() + 1)
    await press(f"f:mnote:{meals[0]['id']}")
    await say("їла добре, попросила ще")
    assert db.q1("SELECT note FROM meal WHERE id=?", (meals[0]["id"],))["note"]
    before = len(db.meals_between(child["id"], 0, db.now() + 1))
    await press(f"f:mdel:{meals[-1]['id']}")
    assert len(db.meals_between(child["id"], 0, db.now() + 1)) == before - 1
    print("щоденник: нотатка і видалення працюють")

    # ── зростання ──
    await press("f:grow")
    await press("f:gw")
    await say("8.4")
    await press("f:gh")
    await say("68,5")
    await press("f:gw")
    await say("сто кіло")           # має відхилити
    await say("8.5")
    assert len(db.measures(child["id"])) == 3, db.measures(child["id"])
    await press("f:grow")
    print("зростання: 3 виміри, перцентилі рахуються")

    # ── налаштування і друга доросла ──
    await press("f:set")
    await press("f:rem")
    assert db.get_kv(db.member(max_u.id)["family_id"], "remind") == "0"
    await press("f:rem")
    await press("f:inv")
    code = db.q1("SELECT code FROM invite WHERE used_by IS NULL")["code"]
    await handlers.cmd_start(Update(bot, wife, text="/start"), ctx_wife)
    await press("f:joinask", wife, ctx_wife)
    await say(code, wife, ctx_wife)
    assert db.child_of(wife.id)["id"] == child["id"], "дружина не бачить ту саму дитину"

    # код просто в чат від того, хто вже завів свій профіль (21.10 пошук ковтнув код)
    nana, ctx_nana = User(303, "Nana"), Context(bot)
    db.add_child(db.create_family(nana.id, "Nana"), "Дубль", child["birth_date"], "girls")
    await press("f:inv")
    code = db.q1("SELECT code FROM invite WHERE used_by IS NULL")["code"]
    await handlers.on_free_text(Update(bot, nana, text="код 000AAA0"), ctx_nana)
    await handlers.on_free_text(Update(bot, nana, text="У мене є код запрошення 0AB12C"), ctx_nana)
    assert db.child_of(nana.id)["name"] == "Дубль", "невалідний код щось змінив"
    await handlers.on_free_text(Update(bot, nana, text=f"У мене є код запрошення {code.lower()}"), ctx_nana)
    assert db.child_of(nana.id)["name"] == "Дубль", "вступ без підтвердження"
    await press(f"f:joincode:{code}", nana, ctx_nana)
    assert db.child_of(nana.id)["id"] == child["id"], "код з тексту не приєднав"
    await handlers.on_free_text(Update(bot, nana, text=code), ctx_nana)
    db.run("DELETE FROM member WHERE user_id=?", (nana.id,))  # далі тести рахують двох дорослих
    print("код запрошення текстом: питає, вступає лише після кнопки")

    # ── вітамін D: одне нагадування у вибраний час, своя задача на родину ──
    fam = db.member(max_u.id)["family_id"]
    jobs = lambda: Context.jq.get_jobs_by_name(f"feed_vitd:{fam}")
    await press("f:set")
    await press("f:vd")
    assert not db.vitd_conf(fam)["on"] and not jobs()
    await press("f:vd:on")
    conf = db.vitd_conf(fam)
    assert conf["on"] and conf["at"] == db.VITD_DEFAULT_AT and conf["every"] == 2, conf
    assert len(jobs()) == 1 and jobs()[0].at.hour == 9
    await press("f:vd:ev:1")
    await press("f:vd:ev:2")
    await press("f:vd:from:1")
    await press("f:vd:at:0730")
    assert len(jobs()) == 1 and (jobs()[0].at.hour, jobs()[0].at.minute) == (7, 30), "задача не переставилась"
    await press("f:vd:attext")
    await say("25:00")
    await say("20.15")
    assert db.vitd_conf(fam)["at"] == "20:15" and jobs()[0].at.hour == 20
    await press("f:vd:to:me")
    assert db.vitd_conf(fam)["chat"] == max_u.id
    await press("f:vd:to:all")
    assert db.vitd_conf(fam)["chat"] is None
    tick = Context(bot)
    tick.job = _Job(Context.jq, "t", None, fam)
    await press("f:vd:from:0")
    n = len(bot.sent)
    await reminders.vitamin_d(tick)
    got = [t for t in bot.sent[n:] if "вітамін D" in t]
    assert len(got) == 2, f"день D: чекали обом дорослим, прийшло {len(got)}"
    await press("f:vd:from:1")
    n = len(bot.sent)
    await reminders.vitamin_d(tick)
    assert not any("вітамін D" in t for t in bot.sent[n:]), "через день: прийшло не в свій день"
    await press("f:vdok")
    await press("f:vd:on")
    assert not db.vitd_conf(fam)["on"] and not jobs(), "вимкнене лишило задачу"
    await press("f:vd:on")
    assert db.vitd_conf(fam)["at"] == "20:15", "повторне увімкнення скинуло час"
    print("вітамін D: вкл/викл, частота, день відліку, час кнопкою і текстом, кому; задача одна")

    # ── подача з ложки ──
    await press("f:style")
    assert db.get_kv(fam, "style") == "spoon"
    await press("f:p:makarony")
    assert "з ложки" in bot.sent[-1] and "Шматочками" in bot.sent[-1], bot.sent[-1][:300]
    await press("f:next")
    await press("f:nxo")
    await press("f:nxo")
    await press("f:plan")
    assert "План на завтра" in bot.sent[-1], bot.sent[-1][:300]
    first_new = ctx.user_data.get("plan_new")
    await press("f:plan:m")
    assert ctx.user_data.get("plan_new") == first_new, "«інше меню» змінило новий продукт"
    await press("f:plan:o")
    assert ctx.user_data.get("plan_new") != first_new or first_new is None, "«інший новий» не змінив"
    for _ in range(4):
        await press("f:plan:o")
    await press("f:style")
    assert db.get_kv(fam, "style") == "blw"
    print("подача: перемикач ложка/шматочки, картка продукту, інші варіанти")

    # ── моя активність ──
    await press("f:diary")
    await press("f:act")
    assert "Моя активність" in bot.sent[-1] and "Записали ви" in bot.sent[-1]
    await press("f:act:30")
    await press("f:act", wife, ctx_wife)
    others = {i: i % 9 for i in range(1, 40)}
    t, _ = ui.activity(db.child_of(max_u.id), max_u.id, 7, others)
    assert "Місце" in str(t) or "Найближча ціль" in str(t), str(t)[:400]
    print("моя активність: 7/30 днів, порівняння з іншими")

    # ── досягнення ──
    from feed import achievements
    alisa = db.child_of(max_u.id)
    assert any("Перший запис" in t for t in bot.sent.ach), "за перший запис досягнення не прийшло"
    n_ach = len(bot.sent.ach)
    assert achievements.sync(alisa) == [], "досягнення видалось вдруге"
    await press("f:home")
    assert len(bot.sent.ach) == n_ach, "повтор досягнень на звичайній дії"
    assert "🏅" in bot.sent[-1], "значків на головній немає"
    await press("f:ach")
    assert "Досягнення" in bot.sent[-1] and "Далі" in bot.sent[-1], bot.sent[-1][:300]
    t, _ = ui.new_achievement(alisa, [("taste", 25), ("brave", 1)])
    assert "Нові досягнення" in t
    print(f"досягнення: {len(bot.sent.ach)} повідомлень, без повторів, альбом і значки на головній")

    # картки: HTML кожного шаблону збирається; браузер у смоуці не запускаємо
    from feed import cards
    for key, lvl in sorted(cards.BIG):
        assert "MalenkyiVsesvitBot" in cards.for_achievement(alisa, key, lvl)
    assert cards.for_achievement(alisa, "taste", 5) is None
    real_render = cards.render

    async def fake_render(page, height=1350):
        return b"png"
    cards.render = fake_render
    db.mark_tried(alisa["id"], [c for c in catalog.products() if not catalog.product(c).get("allergen")][:30])
    await press("f:home")
    assert bot.photos and "Дослідник смаку" in bot.photos[-1][1], "велика віха без картки"
    cards.render = real_render
    from datetime import datetime as _dt
    now = _dt.now(ui.TZ)
    assert cards.month(alisa, now.year, now.month) is None or "Підсумок" in cards.month(alisa, now.year, now.month)
    # підсумок місяця під сторіз: заклик замість підпису, кнопка шле фото з ref-посиланням
    st = cards.month(alisa, now.year, now.month, story=True)
    if st:
        # 11.12: «Ведемо щоденник» з шаблону давно прибрали, а асерт спав, бо в смоуку
        # не набиралось 10 прийомів за місяць; тепер набирається
        assert "MalenkyiVsesvitBot" in st and 'class="card s"' in st and 'class="foot"' not in st
    intro_a = db.intro_map(alisa["id"])
    codes = [c for c in intro_a if catalog.product(c)][:20]
    for args in ((14, codes, codes[:2], {"code": codes[0], "n": 21}), (11, [], [], None)):
        html_s = cards._story(alisa, now.year, now.month, args[0], args[1], args[2], args[3], intro_a)
        assert "MalenkyiVsesvitBot" in html_s and "</section>" in html_s
        assert ("нових смаків" in html_s or "нові смаки" in html_s or "новий смак" in html_s) if args[1] else "прийом" in html_s
    assert len(cards.story_button(alisa["id"], now.year, now.month).callback_data.encode()) <= 64
    cards.render = fake_render
    n_ph = len(bot.photos)
    await press(f"f:mst:{alisa['id']}:{now.year}{now.month:02d}")
    if st:
        assert len(bot.photos) == n_ph + 1 and "ref_" in bot.photos[-1][1], "сторіз без фото/посилання"
    await press(f"f:mst:999999:{now.year}{now.month:02d}")   # чужа дитина - тиша
    await press("f:mst:abc")                                  # битий callback не падає
    cards.render = real_render
    print(f"картки: {len(cards.BIG)} шаблонів віх, фото з підписом, підсумок місяця, сторіз (шаблон з даними і без нових)")

    # ── порадити бота: особисте посилання ref_<id> ──
    friend = User(404, "Friend")
    await handlers.cmd_start(Update(bot, friend, text="/start ref_101"), Context(bot, ["ref_101"]))
    assert db.q1("SELECT source FROM subscriber WHERE user_id=404")["source"] == "ref_101"
    wife_src = db.q1("SELECT source FROM subscriber WHERE user_id=?", (wife.id,))
    await handlers.cmd_start(Update(bot, wife, text="/start ref_101"), Context(bot, ["ref_101"]))
    assert (db.q1("SELECT source FROM subscriber WHERE user_id=?", (wife.id,)) or {"source": ""})["source"] \
        == (wife_src["source"] if wife_src else ""), "реферал переписав джерело старому підписнику"
    assert db.ref_count(max_u.id) == 1
    t, kb = ui.settings(alisa, db.member(max_u.id)["family_id"], True, False, max_u.id)
    urls = [b.url for r in kb.inline_keyboard for b in r if b.url]
    assert urls and "start%3Dref_101" in urls[0] and "прийшли: 1" in t, (urls, t[-300:])
    _, kb = ui.new_achievement(alisa, [("taste", 25)], max_u.id)
    assert any(b.url for r in kb.inline_keyboard for b in r), "на досягненні немає кнопки «Порадити»"
    await press("f:set")
    print("порадити бота: ref-посилання, без перезапису старим, кнопка в налаштуваннях і на досягненні")
    await press("f:new", wife, ctx_wife)
    await press("f:sel:banan", wife, ctx_wife)
    await press("f:save:breakfast", wife, ctx_wife)
    assert db.q1("SELECT by_user FROM meal ORDER BY id DESC LIMIT 1")["by_user"] == wife.id
    assert sorted(db.family_chats(db.member(max_u.id)["family_id"])) == [101, 202]
    print("спільний профіль: обидва дорослі пишуть в один щоденник")

    # ── нагадування ──
    db.run("UPDATE nudge SET due_ts=? WHERE done=0", (db.now() - 10,))
    before = len(bot.sent)
    await reminders.evening_digest(Context(bot))
    digests = [s for s in bot.sent[before:] if s.startswith("<b>🌙")]
    adults = len(db.family_chats(db.member(max_u.id)["family_id"]))
    assert len(digests) == adults, f"підсумків {len(digests)}, очікував по одному на дорослого"
    assert len(set(digests)) == 1, "дорослі отримали різні підсумки"

    # головне: повтор не має надсилати те саме ще раз (саме це і був спам огірками)
    before = len(bot.sent)
    await reminders.evening_digest(Context(bot))
    await reminders.evening_digest(Context(bot))
    again = [s for s in bot.sent[before:] if s.startswith("<b>🌙")]
    assert not again, f"підсумок повторився {len(again)} раз(и) без нових подій"

    # правило трьох днів закривається саме, без питання до батьків
    assert not db.q("SELECT 1 FROM nudge WHERE done=0 AND kind='three_day' AND due_ts<=?",
                    (db.now(),)), "three_day лишився відкритим"
    nid = db.q1("SELECT id FROM nudge WHERE kind='reaction_check' ORDER BY id DESC LIMIT 1")
    if nid:
        await press(f"f:nudge:{nid['id']}:ok")
        assert db.q1("SELECT done FROM nudge WHERE id=?", (nid["id"],))["done"] == 1
    print(f"нагадування: один підсумок на добу, повтору немає, кнопка закриває")

    # ── редагування дати ──
    await press("f:editbirth")
    await say("01.02.2026")
    assert db.child_of(max_u.id)["birth_date"] == "2026-02-01"
    await press("f:home")

    # ── база підписників ──
    s = db.subscriber_stats()
    assert s["total"] >= 2 and s["with_profile"] >= 2, s
    assert db.q1("SELECT hits FROM subscriber WHERE user_id=?", (max_u.id,))["hits"] > 10
    print(f"підписники: {s['total']} у базі, {s['with_profile']} з профілем, "
          f"родин {s['families']}")

    # ── приватність і видалення даних (у кінці: стирає родину) ──
    await press("f:set")
    await press("f:privacy")
    await press("f:wipe")
    assert db.child_of(max_u.id), "підтвердження не мало нічого видаляти"
    await press("f:wipe:yes")
    assert not db.child_of(max_u.id), "дані не видалились"
    assert not db.q1("SELECT 1 FROM meal"), "прийоми їжі лишились після видалення"
    assert not db.q1("SELECT 1 FROM pantry"), "холодильник лишився після видалення"
    assert db.q1("SELECT 1 FROM subscriber WHERE user_id=?", (max_u.id,)), \
        "підписник має лишатись у базі після видалення даних родини"
    await handlers.cmd_start(Update(bot, max_u, text="/start"), ctx)
    print("видалення даних: родина стерта, підписник у базі, бот пропонує почати наново")

    # ── вільний текст ──
    upd = Update(bot, max_u, text="привіт")
    await handlers.on_text(upd, ctx)          # нічого не чекаємо - має пройти далі
    await handlers.on_free_text(upd, ctx)
    print("вільний текст не ламає бота")

    # ── зворотний звʼязок ──
    os.environ["FEEDBACK_TO"] = "909,910"   # Max і D.
    owner = User(909, "Author")
    mom = User(303, "Mom")
    ctx_mom = Context(bot)
    await press("f:guide", mom, ctx_mom)
    assert "f:fb" in json.dumps(ui.guide("start")[1].to_dict()), "в інструкції нема «Написати автору»"
    await press("f:fb", mom, ctx_mom)
    await say("Не можу змінити дату народження", mom, ctx_mom)
    fb = db.q1("SELECT * FROM feedback WHERE user_id=? AND kind='msg'", (mom.id,))
    assert fb and "дату" in fb["text"], "відгук не збережено"
    assert any(c == 909 and "Відгук #" in t for c, t in bot.to), "відгук не дійшов автору"
    link = db.q1("SELECT * FROM feedback_msg WHERE feedback_id=?", (fb["id"],))
    reply = Message(bot, "Налаштування → Змінити дату народження")
    reply.chat_id, reply.reply_to_message = 909, _Msg(link["message_id"])
    upd = Update(bot, owner, text=reply.text)
    upd.message = reply
    try:
        await feedback.on_owner_reply(upd, Context(bot))
        raise AssertionError("reply автора не зупинив обробку")
    except ApplicationHandlerStop:
        pass
    assert any(c == mom.id and "Відповідь автора" in t for c, t in bot.to), "відповідь не дійшла людині"
    assert db.q1("SELECT answered_ts FROM feedback WHERE id=?", (fb["id"],))["answered_ts"]
    assert any(c == 910 and "Відгук #" in t for c, t in bot.to), "відгук не дійшов другому автору"
    assert any(c == 910 and "вже відповів" in t and "Змінити дату" in t for c, t in bot.to), \
        "другий автор не дізнався, що на відгук відповіли"
    assert not any(c == 909 and "вже відповів" in t for c, t in bot.to), "автору сповіщення про власну відповідь"
    # чужий reply (не автор) і reply не на відгук - пропускаються далі
    upd.effective_user = mom
    await feedback.on_owner_reply(upd, Context(bot))
    # пошук без результатів, схожий на питання
    await handlers.cmd_start(Update(bot, mom, text="/start"), ctx_mom)
    await press("f:setup", mom, ctx_mom)
    await say("Соня", mom, ctx_mom)
    # дата кнопками: рік → місяць → тиждень, з поверненнями назад
    await press("f:by:2026", mom, ctx_mom)
    await press("f:bback", mom, ctx_mom)
    await press("f:by:2026", mom, ctx_mom)
    await press("f:bm:2026:4", mom, ctx_mom)
    await press("f:bd:2026:4:4", mom, ctx_mom)
    await press("f:sex:girls", mom, ctx_mom)
    await press("f:ostyle:spoon", mom, ctx_mom)
    sonia = db.child_of(mom.id)
    assert db.get_kv(sonia["family_id"], "style") == "spoon", "подача з онбордингу не лягла"
    assert sonia and sonia["birth_date"] == "2026-04-04", "дата кнопками не лягла"
    # перший запис одразу після профілю: спробуване = освоєне, без нагадувань про реакцію
    for code in ["kabachok", "garbuz", "garbuz", "garbuz"]:
        await press(f"f:ft:{code}", mom, ctx_mom)
    await press("f:fsave", mom, ctx_mom)
    tried = db.intro_map(sonia["id"])
    assert set(tried) == {"kabachok", "garbuz"} and all(r["status"] == "ok" for r in tried.values()), \
        f"перший запис не збережено: {dict(tried)}"
    assert not db.q1("SELECT 1 FROM nudge WHERE child_id=?", (sonia["id"],)), "спробуване дало нагадування"
    await press("f:ft:banan", mom, ctx_mom)
    await press("f:fother", mom, ctx_mom)
    assert ctx_mom.user_data.get("draft") == ["banan"], "відмічене не перейшло в тарілку"
    await press("f:fnone", mom, ctx_mom)
    await press("f:first", mom, ctx_mom)   # вхід з розсилки для старих профілів
    print("онбординг v2: дата кнопками, перший запис 2 продукти, «Інше» і «Ще не почали»")
    await handlers.on_free_text(Update(bot, mom, text="А якщо вона їсть все?"), ctx_mom)
    assert ctx_mom.user_data.get("fb_draft"), "питання без результатів не запропоновано автору"
    await press("f:fbsend", mom, ctx_mom)
    assert db.q1("SELECT 1 FROM feedback WHERE user_id=? AND kind='search'", (mom.id,))
    # пошуки-питання 28-31.10 ведуть на кнопку, а не в «не знайшов»
    for q, cb in [("Як подивитися що ми вже їли", "f:eaten"), ("Що дати завтра ?", "f:plan"),
                  ("Злаки", "f:lg:grain")]:
        tip = search.hint(q)
        assert tip and tip[2][0][1] == cb, f"«{q}» без підказки {cb}: {tip}"
        await handlers.on_free_text(Update(bot, mom, text=q), ctx_mom)
        await press(cb, mom, ctx_mom)
    # питання на 3-й день: один раз, 👎 веде в текст
    db.run("UPDATE family SET created_at=created_at-4*86400")
    # родина стара, але перший продукт записано сьогодні - «ведете кілька днів» не питаємо
    await feedback.ask_once(Context(bot))
    assert not db.q1("SELECT 1 FROM feedback WHERE user_id=? AND kind='ask'", (mom.id,)), \
        "питання пішло в день першого запису"
    db.run("UPDATE intro SET first_ts=first_ts-4*86400")
    await feedback.ask_once(Context(bot))
    await feedback.ask_once(Context(bot))
    asks = db.q1("SELECT COUNT(*) n FROM feedback WHERE user_id=? AND kind='ask'", (mom.id,))["n"]
    assert asks == 1, f"питання поставлено {asks} разів"
    await press("f:rate:down", mom, ctx_mom)
    await say("Мало рецептів з рибою", mom, ctx_mom)
    assert db.q1("SELECT 1 FROM feedback WHERE user_id=? AND kind='rate' AND rating='down' "
                 "AND text LIKE 'Мало%'", (mom.id,)), "👎 з текстом не збережено"
    await press("f:rate:up", mom, ctx_mom)
    print("зворотний звʼязок: кнопка → автор → reply → людина; пошук-питання; 3-й день один раз")

    # ── режим «Готуємось»: діти до 6 міс ──
    from datetime import date, datetime, timedelta
    today = datetime.now(ui.TZ).date()
    kids = {}
    def back(months):   # дата народження, від якої сьогодні рівно N календарних місяців
        y, m = divmod(today.year * 12 + today.month - 1 - months, 12)
        return date(y, m + 1, min(today.day, calendar.monthrange(y, m + 1)[1]))
    six_b = back(6)
    if growth.month_date(six_b, 6) != today:   # 29-31 число: «рівно» не існує, беремо день, що дає 6 сьогодні
        six_b = next(six_b - timedelta(days=k) for k in range(4) if growth.month_date(six_b - timedelta(days=k), 6) == today)
    for uid, nm, birth in ((401, "Тримісячна", back(3)), (402, "Пʼятимісячна", back(5)),
                           (403, "Завтрашня", six_b + timedelta(days=1)), (404, "Шестимісячна", six_b),
                           (405, "Старша", back(10))):
        usr = User(uid, nm)
        fid = db.create_family(uid, nm)
        db.add_child(fid, nm, birth.isoformat(), "girls")
        kids[nm] = (usr, Context(bot), db.child_of(uid))
    assert growth.age_months(six_b) == 6 and growth.age_months(six_b + timedelta(days=1)) == 5 and \
        growth.month_date(six_b, 6) == today, "month_date розходиться з age_months"
    b = date(2026, 2, 10)   # 12.11.2026: картка «9 місяців» Ясі прийшла 11.11 замість 10.11
    assert growth.month_date(b, 9) == date(2026, 11, 10) and growth.age_months(b, date(2026, 11, 9)) == 8
    assert growth.month_date(date(2026, 1, 31), 1) == date(2026, 2, 28)
    for nm, expect in (("Тримісячна", True), ("Пʼятимісячна", True), ("Завтрашня", True),
                       ("Шестимісячна", False), ("Старша", False)):
        usr, cx, ch = kids[nm]
        home = ui.home(ch, db.intro_map(ch["id"]))
        plain = rich.to_tg(str(home[0]))
        assert ("готуємось до прикорму" in plain) == expect, f"{nm}: головна «готуємось»: {not expect}"
        assert ("Записати прийом" in str(home[1])) != expect, f"{nm}: кнопки звичайної головної"
        assert ("Можна починати" in plain) == (nm == "Шестимісячна"), f"{nm}: блок «Можна починати»"
        assert any(b.callback_data == "f:prep" for r in home[1].inline_keyboard for b in r) == expect, nm
        await press("f:home", usr, cx)
        await press("f:prep", usr, cx)
        await press("f:prep:week", usr, cx)
        for scr in (ui.prep(ch)[0], ui.prep_week(ch, db.intro_map(ch["id"]))[0]):
            assert "—" not in str(scr), f"{nm}: довге тире в тексті"
    assert "1 день" in rich.to_tg(str(ui.home(kids["Завтрашня"][2], {})[0]))
    # онбординг до 6 міс: «Ще не почали» першою кнопкою; f:fnone веде на головну «готуємось»
    usr, cx, ch = kids["Тримісячна"]
    assert ui.first_tried(ch, [])[1].inline_keyboard[0][0].callback_data == "f:fnone"
    await press("f:fnone", usr, cx)
    await press("f:new", usr, cx)          # «Вже почали» - запис має відкритись
    await press("f:guide:prep", usr, cx)
    print("це головна 5-міс:", rich.to_tg(str(ui.home(kids["Пʼятимісячна"][2], {})[0]))[:600].replace("\n", " | "))
    before = len(bot.sent)
    await reminders.six_months(Context(bot))
    got = [t for t in bot.sent[before:] if "сьогодні 6 місяців" in t]
    assert len(got) == 1 and "Шестимісячна" in got[0], f"нагадування про 6 міс: {len(got)}"
    await reminders.six_months(Context(bot))
    await reminders.six_months(Context(bot))
    assert len([t for t in bot.sent[before:] if "сьогодні 6 місяців" in t]) == 1, "нагадування повторилось"
    # до 6 міс без продуктів «Що ввести далі» і «План на завтра» ведуть у «Готуємось»
    usr, cx, ch = kids["Пʼятимісячна"]
    for act in ("f:next", "f:plan"):
        await press(act, usr, cx)
        assert "Готуємось до прикорму" in bot.sent[-1], f"{act} до 6 міс: {bot.sent[-1][:80]}"
    # почали в 5 міс (за порадою лікаря): блоку немає, підказки як шестимісячному
    db.mark_tried(ch["id"], ["brokoli"])
    assert "готуємось до прикорму" not in rich.to_tg(str(ui.home(ch, db.intro_map(ch["id"]))[0]))
    await press("f:next", usr, cx)
    assert "Готуємось до прикорму" not in bot.sent[-1] and "введено все" not in bot.sent[-1], bot.sent[-1][:120]
    # догін: бот лежав об 11:00 у сам день - прийде за 1-2 доби, «вже 6 місяців»; на 3-тю ні
    for uid, nm, lag in ((406, "Вчорашня", 1), (407, "Позавчорашня", 2), (408, "Запізна", 3)):
        b = next(back(6) - timedelta(days=k) for k in range(40)
                 if growth.month_date(back(6) - timedelta(days=k), 6) == today - timedelta(days=lag))
        db.add_child(db.create_family(uid, nm), nm, b.isoformat(), "girls")
    before = len(bot.sent)
    await reminders.six_months(Context(bot))
    late = [t for t in bot.sent[before:] if "6 місяців - можна" in t]
    assert len(late) == 2 and all("вже 6" in t for t in late) and not any("Запізна" in t for t in late), late
    print("«Готуємось»: головна 3/5/6 міс, розділ, план тижня; нагадування рівно одне, догін 2 доби")

    # ── рецепти: подача на кожному, фільтр під подачу родини, «назад» до пошуку ──
    assert all(r.get("style") in ("spoon", "blw", "both") for r in catalog.recipes()), "рецепт без style"
    r_u, r_cx, alisa = kids["Старша"]
    a_fid = alisa["family_id"]
    old_style = db.get_kv(a_fid, "style")
    await handlers.on_free_text(Update(bot, r_u, text="кролик"), r_cx)
    assert "Рецептів" in bot.sent[-1], bot.sent[-1][:120]
    rab = [r for r in catalog.recipes() if "krolyk" in r["products"] or "Кролик" in r["title"] or "кролик" in r["title"]]
    assert rab, "немає рецептів з кроликом"
    await press(f"f:r:{rab[0]['id']}:s", r_u, r_cx)
    assert "f:rback" in str(bot.last_kb) and "Інгредієнти" in bot.sent[-1], "картка з пошуку без «До пошуку»"
    await press("f:rback", r_u, r_cx)
    assert "кролик" in bot.sent[-1].lower() and "Рецептів" in bot.sent[-1], bot.sent[-1][:120]
    await press(f"f:r:{rab[0]['id']}:f", r_u, r_cx)
    assert "f:rfridge" in str(bot.last_kb), "картка з холодильника веде не туди"
    await press("f:r:nope:s", r_u, r_cx)                 # битий id - тиша, без падіння
    db.set_kv(a_fid, "style", "spoon")
    t_spoon = str(ui.recipes_screen(alisa)[1])
    t_any = str(ui.recipes_screen(alisa, any_style=True)[1])
    blw_only = [r for r in catalog.recipes() if r["style"] == "blw" and r["age_from"] <= 6]
    assert blw_only and blw_only[0]["title"] not in t_spoon and blw_only[0]["title"] in t_any, "фільтр подачі"
    for d in ("f:rec", "f:rec:any", "f:rec:all", "f:rec:all:any", "f:rec:fit"):
        await press(d, r_u, r_cx)
    db.run("DELETE FROM kv WHERE family_id=? AND key='style'", (a_fid,))
    assert blw_only[0]["title"] in str(ui.recipes_screen(alisa)[1]), "без вибору подачі ховаємо рецепти"
    if old_style:
        db.set_kv(a_fid, "style", old_style)
    for r in catalog.recipes():
        check_rich(f"recipe {r['id']}", str(ui.recipe_card(alisa, r["id"])[0]))
    print("рецепти: подача на всіх рецептах, фільтр лише для тих, хто вибрав, «До пошуку» повертає результати")

    # ── «Нам N місяців»: картка в день місяця, догін 1 доба, один раз, збіг із 6 міс ──
    from feed import birthday, cards as _cards
    _real = _cards.render

    async def _fake(page, height=1350):
        assert "MalenkyiVsesvitBot" in page and "</section>" in page
        return b"png"
    _cards.render = _fake
    bd = {}
    for uid, nm, n, shift in ((501, "Дев'ятка", 9, 0), (502, "Учорашня", 4, 1), (503, "Запізна2", 4, 2),
                              (504, "Шостий", 6, 0), (505, "Річна", 12, 0), (506, "Велика", 25, 0)):
        birth = today - timedelta(days=1)
        while growth.month_date(birth, n) + timedelta(days=shift) != today:
            birth -= timedelta(days=1)
        fid = db.create_family(uid, nm)
        db.add_child(fid, nm, birth.isoformat(), "girls")
        bd[nm] = (User(uid, nm), Context(bot), db.child_of(uid))
    assert birthday.due(bd["Дев'ятка"][2], today) == (9, False)
    assert birthday.due(bd["Учорашня"][2], today) == (4, True)
    assert birthday.due(bd["Запізна2"][2], today) is None and birthday.due(bd["Велика"][2], today) is None
    assert birthday.years_text(12) == "1 рік" and birthday.years_text(18) == "1 рік 6 місяців"
    ch9 = bd["Дев'ятка"][2]
    db.mark_tried(ch9["id"], ["brokoli", "kabachok"])
    db.add_measure(ch9["id"], 501, weight_kg=8.1)
    db.run("UPDATE measure SET ts=ts-40*86400 WHERE child_id=?", (ch9["id"],))
    for nm in bd:
        ch = bd[nm][2]
        n = birthday.due(ch, today)
        if n:
            html_c = birthday.card(ch, n[0])
            assert "—" not in html_c, f"{nm}: довге тире"
            check_text(f"bday caption {nm}", birthday.caption(ch, *n), limit=1024)
            check_kb(f"bday kb {nm}", birthday.keyboard(ch, n[0], 1, True))
    assert "З днем народження" in birthday.card(bd["Річна"][2], 12)
    before = len(bot.photos)
    await birthday.run(Context(bot))
    got = [c for _, c in bot.photos[before:] if any(nm.replace("'", "&#x27;") in c or nm in c for nm in bd)]
    n_all = len(bot.photos) - before
    assert len(got) == 4, f"вітань {len(got)}: {[g[:40] for g in got]}"
    assert any("вчора виповнилось 4 місяці" in g for g in got), got
    assert any("сьогодні 1 рік" in g for g in got), got
    await birthday.run(Context(bot))
    assert len(bot.photos) == before + n_all, "вітання повторилось"
    # день 6 міс: картка вже з планом тижня, six_months мовчить
    n_six = len([t for t in bot.sent if "Шостий" in t])
    await reminders.six_months(Context(bot))
    assert len([t for t in bot.sent if "Шостий" in t]) == n_six, "6 міс: друге повідомлення в той самий день"
    # з картки: вага → зріст, з приростом; «Пропустити» на кожному кроці
    usr, cx, _ = bd["Дев'ятка"]
    await press("f:bdm", usr, cx)
    assert "Вага" in bot.sent[-1]
    await say("8,6", usr, cx)
    assert any("+500 г за 40 днів" in t for t in bot.sent[-3:]), bot.sent[-3:]
    assert "зріст" in bot.sent[-1].lower()
    await say("71", usr, cx)
    assert "Зростання" in bot.sent[-1], bot.sent[-1][:80]
    await press("f:bdm", usr, cx)
    await press("f:gskip", usr, cx)
    assert "зріст" in bot.sent[-1].lower()
    await press("f:gskip", usr, cx)
    assert "Зростання" in bot.sent[-1]
    await say("8.7", usr, cx)          # після пропуску текст - уже не замір
    assert db.q1("SELECT COUNT(*) c FROM measure WHERE child_id=?", (ch9["id"],))["c"] == 3
    _cards.render = _real
    print("вітання з місяцем: день/догін/межі, один раз, 6 міс без дубля, вага→зріст з приростом")

    # ── 11.12: екрани «Алергени» і «Залізо» для 5, 7 і 13 міс ──
    from feed import achievements as _ach
    for code in list(ui.ALLERGEN_FIRST.values()) + list(ui.IRON_ANIMAL + ui.IRON_PLANT + ui.IRON_C):
        assert catalog.product(code), f"код {code} з екранів алергенів/заліза не існує"
    assert all(catalog.recipe(r) for r in ui.IRON_RECIPES)
    for g in _ach.ALLERGEN_GROUPS:
        assert ui.allergen_group_codes(g), f"група {g} без продуктів"
        assert "maslo" not in ui.allergen_group_codes(g), "масло (сліди) рахується як молоко"
    alg_kids = {}
    for uid, nm, mon in ((601, "Алерг5", 5), (602, "Алерг7", 7), (603, "Алерг13", 13)):
        y, m = divmod(today.year * 12 + today.month - 1 - mon, 12)
        b = date(y, m + 1, min(today.day, calendar.monthrange(y, m + 1)[1]))
        u_ = User(uid, nm)
        db.add_child(db.create_family(uid, nm), nm, b.isoformat(), "girls")
        alg_kids[nm] = (u_, Context(bot), db.child_of(uid))
    u5, c5, k5 = alg_kids["Алерг5"]
    await press("f:alg", u5, c5)
    assert "6 місяців" in bot.sent[-1] and "f:prep" in callbacks(bot.last_kb), bot.sent[-1][:200]
    await press("f:iron", u5, c5)
    assert "Залізо" in bot.sent[-1]
    u7, c7, k7 = alg_kids["Алерг7"]
    db.mark_tried(k7["id"], ["kabachok", "brokoli", "garbuz", "morkva", "yabluko", "grusha", "kurka",
                             "indychka", "grechka", "oliia", "kartoplia", "banan"])
    db.mark_tried(k7["id"], ["yogurt", "maslo"])           # молоко введено, масло - лише сліди
    db.add_meal(k7["id"], "lunch", ["yaitse"], u7.id)        # яйце пробуємо (trying)
    await press("f:alg", u7, c7)
    scr = bot.sent[-1]
    assert "1 з 9" in scr, scr[:120]
    assert "Яйце | 🆕 пробуємо" in scr or ("Яйце" in scr and "пробуємо" in scr), scr
    assert "f:p:yogurt" not in callbacks(bot.last_kb) and "f:p:losos" in callbacks(bot.last_kb)
    assert "правило трьох днів" in scr, "алерген радить, поки триває правило трьох днів"
    db.set_status(k7["id"], "yaitse", "ok")
    await press("f:alg", u7, c7)
    assert "2 з 9" in bot.sent[-1] and "Наступний алерген" in bot.sent[-1], bot.sent[-1][:400]
    db.mark_tried(k7["id"], ["losos"])
    db.set_status(k7["id"], "losos", "avoid")
    await press("f:alg", u7, c7)
    assert "не підходить" in bot.sent[-1] and "лікар" in bot.sent[-1]
    await press("f:iron", u7, c7)
    assert "✅ Курка" in bot.sent[-1] and "f:r:r54" in callbacks(bot.last_kb), bot.sent[-1][:300]
    u13, c13, k13 = alg_kids["Алерг13"]
    db.mark_tried(k13["id"], [c for g in _ach.ALLERGEN_GROUPS for c in ui.allergen_group_codes(g)[:1]])
    await press("f:alg", u13, c13)
    assert "9 з 9" in bot.sent[-1] and "регулярно" in bot.sent[-1]
    await press("f:iron", u13, c13)
    await press("f:lib", u13, c13)
    assert {"f:alg", "f:iron"} <= set(callbacks(bot.last_kb))
    await press("f:stats", u13, c13)
    assert "f:alg" in callbacks(bot.last_kb)
    for q, cb in [("Алергени", "Алергени ·"), ("Покажи алергени", "Алергени ·"),
                  ("Покажи перелік алергенів", "Алергени ·"), ("Залізо", "🥩 Залізо")]:
        await handlers.on_free_text(Update(bot, u7, text=q), c7)
        assert cb in bot.sent[-1], f"«{q}» -> {bot.sent[-1][:80]}"
    await handlers.on_free_text(Update(bot, u7, text="скільки заліза треба дитині на день, підкажіть?"), c7)
    assert "🥩 Залізо" in bot.sent[-1] or "f:iron" in callbacks(bot.last_kb), "питання про залізо без екрана"
    await handlers.on_free_text(Update(bot, u7, text="а скільки саме заліза треба дитині на день, підкажіть будь ласка?"), c7)
    assert "f:iron" in callbacks(bot.last_kb), "довге питання про залізо без кнопки екрана"
    # ── 11.12: «Що вже їли» і гортання щоденника по днях з записами ──
    await press("f:eaten", u7, c7)
    assert "Що вже їли" in bot.sent[-1] and "Йогурт" in bot.sent[-1]
    assert "f:eaten:veg" in callbacks(bot.last_kb)
    await press("f:eaten:protein", u7, c7)
    assert "Яйце" in bot.sent[-1] and "⛔" in bot.sent[-1], bot.sent[-1][:300]   # лосось «не підходить»
    assert "-" in bot.sent[-1]                                    # mark_tried без дати
    for g in catalog.GROUP_ORDER:
        await press(f"f:eaten:{g}", u13, c13)
    # дитина, яка спробувала все: обидва варіанти екрана влазять у ліміти
    u_all = User(611, "Всеїдна")
    db.add_child(db.create_family(611, "Всеїдна"), "Всеїдна", "2025-01-01", "girls")
    k_all = db.child_of(611)
    c_all = Context(bot)
    db.mark_tried(k_all["id"], list(catalog.products()))
    for code in list(catalog.products())[:40]:
        db.add_meal(k_all["id"], "lunch", [code], 611)
        db.add_reaction(k_all["id"], code, "rash", 611)
    await press("f:eaten", u_all, c_all)
    for g in catalog.GROUP_ORDER:
        await press(f"f:eaten:{g}", u_all, c_all)
    # щоденник: «‹ Раніше» перескакує порожні дні
    y_from, _, _ = ui.day_bounds(-9)
    db.add_meal(k_all["id"], "lunch", ["banan"], 611, ts=y_from + 13 * 3600)
    db.add_meal(k_all["id"], "lunch", ["banan"], 611, ts=y_from - 30 * 86400)
    db.run("DELETE FROM meal WHERE child_id=? AND ts>?", (k_all["id"], y_from + 86400))
    await press("f:diary", u_all, c_all)
    assert "f:diary:-9" in callbacks(bot.last_kb), callbacks(bot.last_kb)
    await press("f:diary:-9", u_all, c_all)
    assert "Банан" in bot.sent[-1]
    assert "f:diary:-39" in callbacks(bot.last_kb) and "f:diary:0" in callbacks(bot.last_kb), callbacks(bot.last_kb)
    for q, want in [("Як подивитися що ми вже їли", "Що вже їли ·"),
                    ("Як подивитись всі записи", None),
                    ("Це не за сьогодні це впринципі всі продукти", None)]:
        await handlers.on_free_text(Update(bot, u7, text=q), c7)
        if want:
            assert want in bot.sent[-1], f"«{q}» -> {bot.sent[-1][:80]}"
        else:
            assert "f:eaten" in callbacks(bot.last_kb), f"«{q}» -> {callbacks(bot.last_kb)}"
    print("що вже їли: групи, дати першого запису, 203 продукти влазять; щоденник гортає дні з записами")

    # ── 11.12: «Що дати завтра» - новий за планом + страви зі знайомого, кнопка на головній ──
    await press("f:home", u7, c7)
    assert "f:plan" in callbacks(bot.last_kb), "на головній немає «Що дати завтра»"
    k7_intro = db.intro_map(k7["id"])
    fam = ui.familiar_recipes(k7, k7_intro)
    for r in fam:
        assert set(r["products"]) <= set(k7_intro) and r["age_from"] <= ui.months_of(k7), r["id"]
    assert fam, "для 7 міс з 14 продуктами не знайшлось жодної страви зі знайомого"
    await press("f:plan", u7, c7)
    assert "Страви зі знайомого" in bot.sent[-1] and f"f:r:{fam[0]['id']}" in callbacks(bot.last_kb), bot.sent[-1][:300]
    for q in ("Що дати завтра?", "що дати завтра", "Що дати завтра ?"):
        await handlers.on_free_text(Update(bot, u7, text=q), c7)
        assert "План на завтра" in bot.sent[-1], f"«{q}» -> {bot.sent[-1][:80]}"
    await handlers.on_free_text(Update(bot, u5, text="Що дати завтра?"), c5)
    assert "Готуємось" in bot.sent[-1] or "6 місяців" in bot.sent[-1], bot.sent[-1][:120]
    await press("f:plan:o", u13, c13)
    await press("f:plan:m", u13, c13)
    print(f"що дати завтра: кнопка на головній, страв зі знайомого {len(fam)}, пошук веде на план")

    print("алергени і залізо: 5/7/13 міс, сліди не рахуються, нагляд/не підходить, пошук веде на екрани")

    print(f"\nнайбільша клавіатура: {widest[1]} кнопок, {widest[2]} байт - {widest[0]}")
    print(f"екранів перевірено: {screens}, повідомлень надіслано: {len(bot.sent)}")
    if errors:
        print("\nПОМИЛКИ:")
        for e in dict.fromkeys(errors):
            print(" ", e)
        sys.exit(1)
    print("SMOKE OK - помилок немає")


if __name__ == "__main__":
    asyncio.run(main())
