"""Хендлери прикорму. Весь стан кнопок у callback_data з префіксом f:."""
from __future__ import annotations

import html
import logging
import os
import re
from datetime import date, datetime, time, timedelta

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as M
from telegram import ReplyKeyboardRemove, Update
from telegram.constants import ParseMode
from telegram.ext import ApplicationHandlerStop, ContextTypes

from . import achievements, cards, catalog, db, feedback, growth, reminders, rich, search, suggest, ui

GSKIP = B("⏭ Пропустити", callback_data="f:gskip")

log = logging.getLogger("feed")
MAX_PLATE = 12                        # 6 не вистачало: каша+фрукти+олія+… легко дають 7-8

DATE_RE = re.compile(r"^\s*(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{4})\s*$")
ISO_RE = re.compile(r"^\s*(\d{4})-(\d{1,2})-(\d{1,2})\s*$")
# код запрошення серед тексту: 6 hex-символів, хоч одна цифра (token_hex(3).upper())
INVITE_RE = re.compile(r"(?<![0-9A-Za-z])([0-9A-Fa-f]{6})(?![0-9A-Za-z])")
NUM_RE = re.compile(r"^\s*(\d{1,3}(?:[.,]\d{1,2})?)\s*$")


# ─────────────────────────── допоміжне ───────────────────────────


async def _show(update: Update, text: str, kb: M | None = None) -> None:
    """Малює екран: редагує повідомлення з кнопкою або шле нове. Усе rich, див. feed/rich.py."""
    bot = update.get_bot()
    chat_id = update.effective_chat.id
    query = update.callback_query
    if query and query.message and await rich.edit(bot, chat_id, query.message.message_id, text, kb):
        return
    await rich.send(bot, chat_id, text, kb)


async def _send(update: Update, text: str, kb: M | None = None) -> None:
    """Новий екран окремим повідомленням (відповідь на текст, другий екран після запису)."""
    await rich.send(update.get_bot(), update.effective_chat.id, text, kb)


def track(update: Update, source: str = "") -> None:
    """Кожен, хто торкнувся бота, потрапляє в базу підписників."""
    try:
        db.touch_subscriber(update.effective_user, source)
    except Exception as exc:          # база підписників не має ламати відповідь
        log.warning("не вдалось записати підписника: %s", exc)
    user = update.effective_user
    if user is None:
        return
    try:                              # журнал дій: кнопки і команди, звичайний текст ні
        if update.callback_query and update.callback_query.data:
            data = update.callback_query.data
            db.log_event(user.id, "btn", ":".join(data.split(":")[:2]), data)
        elif update.message and (update.message.text or "").startswith("/"):
            db.log_event(user.id, "cmd", update.message.text.split()[0])
    except Exception as exc:
        log.warning("не вдалось записати дію: %s", exc)


def track_search(update: Update, text: str, hits: int) -> None:
    try:
        db.log_event(update.effective_user.id, "search", "search", text, hits)
    except Exception as exc:
        log.warning("не вдалось записати пошук: %s", exc)


def _who(update: Update) -> str:
    u = update.effective_user
    return (u.first_name or u.username or str(u.id)) if u else "?"


def _draft(context: ContextTypes.DEFAULT_TYPE) -> list[str]:
    return context.user_data.setdefault("draft", [])


def _rare(family_id: int) -> bool:
    """Чи показувати екзотику. Прапорець спільний на родину, живе між сесіями."""
    return db.get_kv(family_id, "rare", "0") == "1"


# коли ставимо час для запису за минулий день: реального ми не знаємо,
# а «13:00» у щоденнику читається краще, ніж момент, коли мама згадала
MEAL_HOUR = {"breakfast": 9, "lunch": 13, "dinner": 19, "snack": 16}


DAY_TTL = 30 * 60   # обрана дата живе пів години: покинутий вибір не має чіплятись до нового запису


def _meal_day(context: ContextTypes.DEFAULT_TYPE) -> date | None:
    iso = context.user_data.get("day")
    if not iso:
        return None
    if db.now() - context.user_data.get("day_ts", 0) > DAY_TTL:
        _forget_day(context)
        return None
    try:
        return date.fromisoformat(iso)
    except ValueError:
        return None


def _meal_at(context: ContextTypes.DEFAULT_TYPE) -> str | None:
    if not _meal_day(context):
        return None
    at = context.user_data.get("at")
    return at if isinstance(at, str) and TIME_RE.fullmatch(at) else None


def _meal_ts(context: ContextTypes.DEFAULT_TYPE, kind: str) -> int | None:
    """None означає «зараз» - тоді add_meal сам поставить поточний час."""
    day = _meal_day(context)
    at = _meal_at(context)
    today = datetime.now(ui.TZ).date()
    if at:
        h, mi = (int(x) for x in at.split(":"))
        moment = datetime.combine(day or today, time(h, mi), ui.TZ)
        return min(int(moment.timestamp()), db.now())
    if not day or day == today:
        return None
    moment = datetime.combine(day, time(MEAL_HOUR.get(kind, 12), 0), ui.TZ)
    return int(moment.timestamp())


def _meal_when(context: ContextTypes.DEFAULT_TYPE) -> str:
    """Підпис дати для конструктора тарілки: порожньо, якщо пишемо «зараз»."""
    day, at = _meal_day(context), _meal_at(context)
    if not at and (not day or day == datetime.now(ui.TZ).date()):
        return ""
    return ui.when_label(day, at)


def _set_day(context: ContextTypes.DEFAULT_TYPE, day: date, at: str | None = None) -> None:
    context.user_data["day"] = day.isoformat()
    context.user_data["day_ts"] = db.now()
    if at:
        context.user_data["at"] = at
    else:
        context.user_data.pop("at", None)


def _forget_day(context: ContextTypes.DEFAULT_TYPE) -> None:
    for key in ("day", "at", "day_ts"):
        context.user_data.pop(key, None)


MONTHS_GEN = ("січ", "лют", "берез", "квіт", "трав", "черв",
              "лип", "серп", "верес", "жовт", "листоп", "груд")
TIME_RE = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")
WORD_DAYS = (("позавчора", 2), ("вчора", 1), ("учора", 1), ("сьогодні", 0))


def parse_when(text: str, loose: bool = False) -> tuple[date, str | None] | None:
    """Дата і, можливо, час прийому їжі з тексту: «22.06», «22 червня 11:30», «вчора»,
    «сьогодні об 11:30». Без року - найближча минула така дата. Межа - рік назад.

    loose=True - вільний текст поза запитом дати («Ні, це було 22 червня»): там
    «сьогодні» без часу нічого не означає, бо пишуть його в будь-яких питаннях."""
    low = text.lower().replace("’", "ʼ")
    today = datetime.now(ui.TZ).date()
    at = None
    m = TIME_RE.search(low)
    if m:
        at = f"{int(m.group(1)):02d}:{m.group(2)}"
        low = low[:m.start()] + " " + low[m.end():]
    day = None
    found_word = False
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", low)
    if m:
        y, mo, d = (int(x) for x in m.groups())
    else:
        y = None
        m = re.search(r"(?<!\d)(\d{1,2})(?:\.(\d{1,2})(?:\.(\d{4}|\d{2}))?|/(\d{1,2})/(\d{4}))(?!\d)", low)
        if m:
            d, mo = int(m.group(1)), int(m.group(2) or m.group(4))
            yy = m.group(3) or m.group(5)
            if yy:
                y = int(yy) + (2000 if len(yy) == 2 else 0)
        else:
            m = re.search(r"(?<!\d)(\d{1,2})\s+(" + "|".join(MONTHS_GEN) + r")\w*", low)
            if m:
                d, mo = int(m.group(1)), MONTHS_GEN.index(m.group(2)) + 1
    if m:
        try:
            day = date(y or today.year, mo, d)
        except ValueError:
            return None
        if y is None and day > today:
            try:
                day = date(today.year - 1, mo, d)
            except ValueError:
                return None
    else:
        for word, back in WORD_DAYS:
            if re.search(r"(?<![а-яіїєґʼ])" + word, low):
                day, found_word = today - timedelta(days=back), True
                break
    if day is None:
        if not at:
            return None
        day = today
    if day > today or day < today - timedelta(days=365):
        return None
    if loose and found_word and day == today and not at:
        return None
    return day, at


def _guess_kind() -> str:
    h = datetime.now(ui.TZ).hour
    return "breakfast" if h < 11 else "lunch" if h < 15 else "dinner" if h < 21 else "snack"


def _parse_date(text: str) -> date | None:
    m = DATE_RE.match(text)
    if m:
        d, mo, y = (int(x) for x in m.groups())
    else:
        m = ISO_RE.match(text)
        if not m:
            return None
        y, mo, d = (int(x) for x in m.groups())
    try:
        value = date(y, mo, d)
    except ValueError:
        return None
    today = datetime.now(ui.TZ).date()
    if value > today or value < today - timedelta(days=365 * 6):
        return None
    return value


# ─────────────────────────── онбординг ───────────────────────────


ONBOARD_TEXT = (
    "👋 <b>Щоденник прикорму в Telegram.</b>\n\n"
    "Тапаєте, що дитина зʼїла, а бот підказує:\n"
    "• як подати продукт у її віці\n"
    "• що ввести наступним\n"
    "• коли перевірити реакцію (правило трьох днів)\n\n"
    "Безкоштовно, без реклами. Налаштування займає 20 секунд.\n\n"
    "<i>Довідка на основі рекомендацій ВООЗ, AAP і EFSA. Не замінює педіатра.</i>"
)

PRIVATE_TEXT = (
    "Цей помічник з прикорму приватний.\n\n"
    "Якщо тебе запросили - надішли код запрошення. "
    "Завантаження з YouTube працює як раніше: кинь посилання або набери /yt."
)


def _whitelist() -> set[int]:
    raw = os.environ.get("ALLOWED_USERS", "").replace(",", " ")
    return {int(x) for x in raw.split() if x.strip().lstrip("-").isdigit()}


def may_create(update: Update) -> bool:
    """Створити нову родину може або будь-хто (список порожній), або свій."""
    allow = _whitelist()
    return not allow or (update.effective_user and update.effective_user.id in allow)


async def onboard(update: Update) -> None:
    if may_create(update):
        # код запрошення мають одиниці: на першому екрані він лише збивав (13 тапів без коду)
        kb = M([[B("👶 Почати: як звати дитину?", callback_data="f:setup", style="success")],
                [B("ℹ️ Що вміє бот", callback_data="f:guide"),
                 B("🔗 Код запрошення", callback_data="f:joinask")]])
        await _show(update, ONBOARD_TEXT, kb)
        return
    kb = M([[B("🔗 У мене є код запрошення", callback_data="f:joinask")]])
    await _show(update, PRIVATE_TEXT, kb)


async def _ask_sex(update: Update, context: ContextTypes.DEFAULT_TYPE, value: date,
                   name: str, edit: bool = True) -> None:
    """Дата вже є (кнопками чи текстом), лишилась стать."""
    context.user_data["await"] = None
    context.user_data["birth"] = value.isoformat()
    context.user_data["name"] = name
    kb = M([[B("👧 Дівчинка", callback_data="f:sex:girls"),
             B("👦 Хлопчик", callback_data="f:sex:boys")]])
    text = f"{growth.age_text(value)}. Стать потрібна для таблиць ВООЗ:"
    if edit:
        await _show(update, text, kb)
    else:
        await update.message.reply_text(text, reply_markup=kb)


async def ensure(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Повертає (member, child) або None і показує потрібний екран онбордингу."""
    user = update.effective_user
    m = db.member(user.id)
    if not m:
        await onboard(update)
        return None
    child = db.child_of(user.id)
    if not child:
        context.user_data["await"] = {"k": "child_name"}
        await _show(update, "Як звати дитину?")
        return None
    return m, child


# ─────────────────────────── команди ───────────────────────────


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    track(update, " ".join(context.args or [])[:64])
    context.user_data.pop("await", None)
    got = await ensure(update, context)
    if not got:
        return
    _, child = got
    text, kb = ui.home(child, db.intro_map(child["id"]))
    await _show(update, text, kb)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    track(update, "help")
    await _show(update, *ui.guide("start"))


async def cmd_feedback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    track(update)
    context.user_data["await"] = {"k": "fb"}
    await update.message.reply_text(feedback.PROMPT)


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(f"Твій Telegram ID: <code>{update.effective_user.id}</code>",
                                    parse_mode=ParseMode.HTML)


# ─────────────────────────── текстовий ввід ───────────────────────────


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ловить тільки те, на що бот справді чекає. Інакше пропускає далі (ytbot)."""
    pending = context.user_data.get("await")
    if not pending:
        return
    track(update)
    text = (update.message.text or "").strip()
    kind = pending["k"]
    user = update.effective_user

    if kind == "fb":
        context.user_data.pop("await", None)
        await feedback.submit(context, user.id, text, "rate" if pending.get("rating") else "msg",
                              pending.get("rating", ""))
        await update.message.reply_text("Дякую! Передав автору. Відповідь, якщо буде, прийде сюди.")
        child = db.child_of(user.id)
        if child:
            await _send(update, *ui.home(child, db.intro_map(child["id"])))
        raise ApplicationHandlerStop

    if kind == "vdtime":
        m = re.fullmatch(r"(\d{1,2})[:.\s](\d{2})", text)
        if not m or int(m[1]) > 23 or int(m[2]) > 59:
            await update.message.reply_text("Не зрозумів час. Напиши як 07:30.")
            raise ApplicationHandlerStop
        context.user_data.pop("await", None)
        child = db.child_of(user.id)
        db.set_kv(child["family_id"], "vitd_at", f"{int(m[1]):02d}:{m[2]}")
        reminders.vitd_job(context.job_queue, child["family_id"])
        await _send(update, *ui.vitd(child, child["family_id"]))
        raise ApplicationHandlerStop

    if kind == "child_name":
        name = text[:40]
        if not name:
            await update.message.reply_text("Напиши імʼя текстом.")
            raise ApplicationHandlerStop
        # текстом дату теж приймаємо, але кнопки не дають помилитись у форматі
        context.user_data["await"] = {"k": "birth", "name": name}
        context.user_data["name"] = name
        t, kb = ui.birth_year(name)
        await update.message.reply_text(t, reply_markup=kb)
        raise ApplicationHandlerStop

    if kind == "birth":
        value = _parse_date(text)
        if not value:
            await update.message.reply_text("Не зрозумів дату. Напиши як 15.01.2026.")
            raise ApplicationHandlerStop
        name = pending.get("name") or (db.child_of(user.id) or {})["name"]
        await _ask_sex(update, context, value, name, edit=False)
        raise ApplicationHandlerStop

    if kind == "editbirth":
        value = _parse_date(text)
        if not value:
            await update.message.reply_text("Не зрозумів дату. Напиши як 15.01.2026.")
            raise ApplicationHandlerStop
        child = db.child_of(user.id)
        db.run("UPDATE child SET birth_date=? WHERE id=?", (value.isoformat(), child["id"]))
        context.user_data.pop("await", None)
        child = db.child_of(user.id)
        t, kb = ui.home(child, db.intro_map(child["id"]))
        await update.message.reply_text(f"Оновив: {growth.age_text(value)}.")
        await _send(update, t, kb)
        raise ApplicationHandlerStop

    if kind == "join":
        context.user_data.pop("await", None)
        await _join(update, context, text)
        raise ApplicationHandlerStop

    child = db.child_of(user.id)
    if not child:
        context.user_data.pop("await", None)
        raise ApplicationHandlerStop

    if kind in ("weight", "height"):
        m = NUM_RE.match(text.replace(",", "."))
        if not m:
            await update.message.reply_text("Треба число. Наприклад: 8.4")
            raise ApplicationHandlerStop
        value = float(m.group(1))
        chain = context.user_data.pop("await", None).get("chain")
        if kind == "weight":
            if not 1 <= value <= 40:
                await update.message.reply_text("Вага поза розумними межами. Спробуй ще раз.")
                raise ApplicationHandlerStop
            db.add_measure(child["id"], user.id, weight_kg=value)
        else:
            if not 30 <= value <= 130:
                await update.message.reply_text("Зріст поза розумними межами. Спробуй ще раз.")
                raise ApplicationHandlerStop
            db.add_measure(child["id"], user.id, height_cm=value)
        field = "weight_kg" if kind == "weight" else "height_cm"
        delta = ui.growth_delta(child, field)
        saved = f"✅ Записав: {value:g} {'кг' if kind == 'weight' else 'см'}" + (f" ({delta})" if delta else "")
        if chain and kind == "weight":
            context.user_data["await"] = {"k": "height", "chain": 1}
            await update.message.reply_text(saved)
            await _send(update, "Тепер зріст у сантиметрах. Наприклад: 68.5", M([[GSKIP]]))
            raise ApplicationHandlerStop
        await update.message.reply_text(saved)   # запис окремо від навігації
        t, kb = ui.growth_screen(child)
        await _send(update, t, kb)
        raise ApplicationHandlerStop

    if kind == "have":
        context.user_data.pop("await", None)
        found = suggest.parse_products(text)
        if not found:
            await update.message.reply_text(
                "Не впізнав жодного продукту. Напиши простіше, наприклад: морква і курка.")
            context.user_data["await"] = {"k": "have"}
            raise ApplicationHandlerStop
        context.user_data["found"] = found
        months = ui.months_of(child)
        intro = db.intro_map(child["id"])
        plates = suggest.complete(months, intro, found, 3)
        t_, kb = ui.have(child, found, plates, intro)
        await _send(update, t_, kb)
        raise ApplicationHandlerStop

    if kind == "fridge":
        context.user_data.pop("await", None)
        found = suggest.parse_products(text, limit=20)
        if not found:
            context.user_data["await"] = {"k": "fridge"}
            await update.message.reply_text(
                "Не впізнав жодного продукту. Напиши простіше, наприклад: морква, гречка.")
            raise ApplicationHandlerStop
        added = db.pantry_add(child["family_id"], found, user.id)
        t_, kb = ui.fridge_added(added, [c for c in found if c not in added])
        await _send(update, t_, kb)
        raise ApplicationHandlerStop

    if kind == "rfind":
        context.user_data.pop("await", None)
        res = search.find(text)
        if not res["codes"] and not res["recipes"]:
            context.user_data["await"] = {"k": "rfind"}
            await update.message.reply_text(
                "Нічого не знайшов. Напиши простіше, наприклад: курка, гарбуз або сирники.")
            raise ApplicationHandlerStop
        context.user_data["found"] = res["codes"]
        context.user_data["rq"] = {"q": text[:200], "rfind": 1}   # «‹ До пошуку» з картки рецепта
        t_, kb = _search_screen(child, text, res, True)
        await _send(update, t_, kb)
        raise ApplicationHandlerStop

    if kind == "mealdate":
        when = parse_when(text)
        if not when:
            await update.message.reply_text(
                "Не зрозумів дату. Напиши як 03.09.2026, 22.06 або «вчора 11:30».")
            raise ApplicationHandlerStop
        context.user_data.pop("await", None)
        _set_day(context, *when)
        d = _draft(context)
        if not d:
            # одразу конструктор з датою: з головної «Записати» скинуло б її на сьогодні
            tab = context.user_data.get("grp") or "fav"
            t, kb = ui.draft(child, d, db.intro_map(child["id"]), tab, _rare(child["family_id"]),
                             when=_meal_when(context))
            await _send(update, t, kb)
            raise ApplicationHandlerStop
        t, kb = ui.pick_kind(d, when[0], when[1], db.intro_map(child["id"]))
        await _send(update, t, kb)
        raise ApplicationHandlerStop

    if kind == "mnote":
        db.run("UPDATE meal SET note=? WHERE id=? AND child_id=?",
               (text[:300], pending["id"], child["id"]))
        context.user_data.pop("await", None)
        t, kb = ui.diary(child)
        await _send(update, t, kb)
        raise ApplicationHandlerStop

    if kind == "rxnote":
        db.run("UPDATE reaction SET note=? WHERE id=(SELECT MAX(id) FROM reaction "
               "WHERE child_id=? AND code=?)", (text[:300], child["id"], pending["code"]))
        context.user_data.pop("await", None)
        t, kb = ui.card(child, pending["code"], db.intro_map(child["id"]))
        await update.message.reply_text("Нотатку збережено.")
        await _send(update, t, kb)
        raise ApplicationHandlerStop

    context.user_data.pop("await", None)


# ─────────────────────────── збереження прийому ───────────────────────────


def _save_meal(child, codes: list[str], kind: str, user_id: int,
               ts: int | None = None) -> list[str]:
    intro_before = db.intro_map(child["id"])
    codes = list(dict.fromkeys(codes))
    fresh = [c for c in codes if c not in intro_before]
    db.add_meal(child["id"], kind, codes, user_id, ts=ts)
    base = ts or db.now()
    for code in fresh:
        # запис заднім числом: про реакцію питаємо, лише якщо це було вчора чи сьогодні
        if db.now() - base < 2 * 86400:
            db.add_nudge(child["id"], code, _tonight_ts(), "reaction_check")
        db.add_nudge(child["id"], code, base + 3 * 86400, "three_day")
    return fresh


def _same_shelf(codes: list[str]) -> list[str]:
    """Сусіди по полиці: якщо рецепта з куркою немає, індичка це найближче."""
    keys = {catalog.key_of(c) for c in codes}
    return [p["code"] for p in catalog.products().values()
            if catalog.key_of(p["code"]) in keys and p["code"] not in codes]


def _search_screen(child, text: str, res: dict, rfind: bool):
    """Екран результатів пошуку. rfind - шукали з розділу рецептів: тоді лише продукти без
    рецептів показують найближчі рецепти з тієї ж полиці."""
    if rfind and res["codes"] and not res["recipes"]:
        return ui.recipes_found(child, res["codes"], [], catalog.recipes_with(_same_shelf(res["codes"])))
    return ui.search_result(child, text, res["codes"], res["recipes"], db.intro_map(child["id"]))


def _tonight_ts() -> int:
    now = datetime.now(ui.TZ)
    target = now.replace(hour=20, minute=30, second=0, microsecond=0)
    if target <= now:
        target = target + timedelta(days=1)
    return int(target.timestamp())


async def _record_and_continue(update: Update, context: ContextTypes.DEFAULT_TYPE,
                               child, codes: list[str], kind: str, fresh: list[str],
                               ts: int | None = None) -> None:
    """Запис про їжу лишається в чаті назавжди, навігація йде окремим повідомленням.

    Раніше і запис, і наступний екран жили в одному повідомленні, тому «Головна»
    затирала те, що дитина щойно з'їла. Тепер редагування зупиняється на записі:
    у нього немає кнопок, отже перезаписати його нічим.
    """
    record = ui.meal_record(child, codes, kind, ts)
    query = update.callback_query
    posted = False
    if query and query.message:
        posted = await rich.edit(update.get_bot(), update.effective_chat.id, query.message.message_id, record)
        if not posted:
            log.warning("не вдалось перетворити картку на запис")
    if not posted:
        await _send(update, record)

    text, kb = ui.after_save(child, db.intro_map(child["id"]), fresh, ts)
    await _send(update, text, kb)


# ─────────────────────────── роутер кнопок ───────────────────────────


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _on_button(update, context)
    # досягнення після кожної дії: нове приходить окремим повідомленням тому, хто натиснув
    user = update.effective_user
    child = db.child_of(user.id) if user else None
    if not child:
        return
    try:
        got = achievements.sync(child)
        if not got:
            return
        # велика віха - картинкою (одна, найстарша за рівнем), решта - текстом
        big = [g for g in got if g in cards.BIG]
        text, kb = ui.new_achievement(child, got, user.id)
        if big:
            try:
                png = await cards.render(cards.for_achievement(child, *big[-1]))
                await context.bot.send_photo(user.id, png, caption=text, parse_mode=ParseMode.HTML,
                                             reply_markup=kb)
                return
            except Exception:
                log.exception("картка досягнення %s для дитини %s", big[-1], child["id"])
        await _send(update, text, kb)
    except Exception:
        log.exception("досягнення для дитини %s", child["id"])


async def _on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    track(update)
    query = update.callback_query
    data = query.data
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else "home"
    user = update.effective_user

    # дії, доступні до створення профілю
    if action == "setup":
        await query.answer()
        if not may_create(update):
            return await onboard(update)
        context.user_data["await"] = {"k": "child_name"}
        db.member(user.id) or db.create_family(user.id, _who(update))
        await _show(update, "Як звати дитину?")
        return
    if action == "guide":
        await query.answer()
        return await _show(update, *ui.guide(parts[2] if len(parts) > 2 else "start"))

    if action == "fb":
        await query.answer()
        context.user_data["await"] = {"k": "fb"}
        await _send(update, feedback.PROMPT)
        return
    if action == "fbsend":
        draft = context.user_data.pop("fb_draft", "")
        if not draft:
            await query.answer("Повідомлення вже не знайшов - напишіть ще раз.", show_alert=True)
            return
        await query.answer()
        await feedback.submit(context, user.id, draft, "search")
        await _show(update, "Дякую! Передав автору. Відповідь, якщо буде, прийде сюди.",
                    M([[B("🏠 Головна", callback_data="f:home")]]))
        return
    if action == "rate":
        await query.answer()
        if parts[2] == "up":
            await feedback.submit(context, user.id, "", "rate", "up")
            await _show(update, "Дякую, це дуже приємно! Якщо чогось бракує - пишіть, читаю кожне.",
                        M([[feedback.WRITE_BTN], [B("🏠 Головна", callback_data="f:home")]]))
        else:
            context.user_data["await"] = {"k": "fb", "rating": "down"}
            await _show(update, "Що саме не так? Напишіть кількома словами, я виправлю.")
        return
    if action == "joincode":
        await query.answer()
        await _join(update, context, parts[2] if len(parts) > 2 else "")
        return
    if action == "joinask":
        await query.answer()
        context.user_data["await"] = {"k": "join"}
        await _show(update, "Надішли код запрошення (6 символів).")
        return
    if action in ("by", "bm", "bd", "bback", "btext"):
        # дата народження кнопками: рік → місяць → тиждень
        await query.answer()
        name = (context.user_data.get("await") or {}).get("name") \
            or context.user_data.get("name") or "Малюк"
        context.user_data["await"] = {"k": "birth", "name": name}
        if action == "btext":
            return await _show(update, f"Дата народження: {ui.esc(name)}. Формат: 15.01.2026")
        if action == "bback":
            return await _show(update, *ui.birth_year(name))
        if action == "by":
            return await _show(update, *ui.birth_month(name, int(parts[2])))
        if action == "bm":
            return await _show(update, *ui.birth_day(name, int(parts[2]), int(parts[3])))
        value = min(date(int(parts[2]), int(parts[3]), int(parts[4])), datetime.now(ui.TZ).date())
        return await _ask_sex(update, context, value, name)

    if action == "sex":
        await query.answer()
        m = db.member(user.id) or {"family_id": db.create_family(user.id, _who(update))}
        name = context.user_data.get("name") or "Малюк"
        birth = context.user_data.get("birth")
        if not birth:
            context.user_data["await"] = {"k": "birth", "name": name}
            await _show(update, *ui.birth_year(name))
            return
        db.add_child(m["family_id"], name, birth, parts[2])
        context.user_data.pop("birth", None)
        child = db.child_of(user.id)
        await _show(update, *ui.style_ask(child))
        return

    got = await ensure(update, context)
    if not got:
        await query.answer()
        return
    member, child = got
    cid = child["id"]
    fid = child["family_id"]
    intro = db.intro_map(cid)
    show_rare = _rare(fid)
    if action not in ("sel", "frt"):  # ці відповідають самі: алерт/тост = єдина відповідь
        await query.answer()

    if action == "mst":
        # картка місяця під сторіз: рендер на тап, лише для дитини своєї родини
        ym = parts[3] if len(parts) > 3 else ""
        if not (parts[2].isdigit() and ym.isdigit() and len(ym) == 6 and 1 <= int(ym[4:]) <= 12):
            return
        kid = db.q1("SELECT * FROM child WHERE id=? AND family_id=?", (int(parts[2]), fid))
        page = cards.month(kid, int(ym[:4]), int(ym[4:]), story=True) if kid else None
        if not page:
            return
        png = await cards.render(page, height=1920)
        await context.bot.send_photo(user.id, png, parse_mode=ParseMode.HTML,
                                     caption=cards.STORY_CAPTION + html.escape(ui.ref_link(user.id)))
        return

    if action == "home":
        context.user_data["draft"] = []
        context.user_data.pop("await", None)
        _forget_day(context)
        return await _show(update, *ui.home(child, intro))

    if action == "prep":
        if len(parts) > 2 and parts[2] == "week":
            return await _show(update, *ui.prep_week(child, intro, db.pantry_codes(fid)))
        return await _show(update, *ui.prep(child))

    if action == "first":
        # вхід з розсилки для тих, хто завів профіль до онбордингу v2
        context.user_data["first"] = []
        return await _send(update, *ui.first_tried(child, []))

    if action == "ft":
        picked = context.user_data.setdefault("first", [])
        code = parts[2]
        picked.remove(code) if code in picked else picked.append(code)
        return await _show(update, *ui.first_tried(child, picked))

    if action == "fsave":
        picked = context.user_data.pop("first", None) or []
        if not picked:
            return await _show(update, *ui.first_tried(child, []))
        db.mark_tried(cid, picked)
        await _show(update, ui.first_saved(child, picked))
        intro = db.intro_map(cid)
        stock = db.pantry_codes(fid)
        items = suggest.next_products(ui.feed_months(child), intro, stock)
        context.user_data["next"] = [c for c, _ in items]
        return await _send(update, *ui.next_up(child, intro, items, [], stock))

    if action == "fother":
        # решту продуктів обирають у звичайному конструкторі, відмічене вже в тарілці
        context.user_data["draft"] = context.user_data.pop("first", None) or []
        context.user_data["grp"] = "veg"
        return await _show(update, *ui.draft(child, _draft(context), intro, "veg", show_rare))

    if action == "ostyle":
        # онбординг: спосіб годування, далі одразу перший запис
        # (з головної 75% так і не доходили до «Записати»)
        db.set_kv(fid, "style", parts[2])
        how = "з ложки" if parts[2] == "spoon" else "шматочками"
        await _show(update, f"✅ Профіль готовий: {ui.esc(child['name'])}. Подача: {how}, "
                            "змінити можна в налаштуваннях.")
        context.user_data["first"] = []
        return await _send(update, *ui.first_tried(child, []))

    if action == "news":
        db.set_kv(fid, ui.NEWS_KEY, "done")
        if parts[2] in ("spoon", "blw"):
            db.set_kv(fid, "style", parts[2])
        if parts[2] == "vd":
            return await _show(update, *ui.vitd(child, fid))
        return await _show(update, *ui.home(child, intro))

    if action == "fnone":
        context.user_data.pop("first", None)
        return await _show(update, *ui.guide("start"))

    if action == "new":
        context.user_data["draft"] = []
        _forget_day(context)     # «Записати» з головної - завжди за сьогодні
        # починаємо з холодильника: майже завжди дитині дають те, що вдома вже є
        tab = "fridge" if db.pantry_codes(fid) else "fav"
        context.user_data["grp"] = tab
        return await _show(update, *ui.draft(child, [], intro, tab, show_rare))

    if action == "new_keep":
        tab = context.user_data.get("grp", "fav")
        return await _show(update, *ui.draft(child, _draft(context), intro, tab, show_rare,
                                             when=_meal_when(context)))

    if action == "grp":
        context.user_data["grp"] = parts[2]
        return await _show(update, *ui.draft(child, _draft(context), intro, parts[2], show_rare,
                                             when=_meal_when(context)))

    if action == "sel":
        code = parts[2]
        d = _draft(context)
        if code not in d and len(d) >= MAX_PLATE:
            # другий answer() Telegram відкидає мовчки - тому алерт іде єдиною відповіддю
            return await query.answer(f"У тарілці вже {MAX_PLATE} продуктів", show_alert=True)
        await query.answer()
        if code in d:
            d.remove(code)
        else:
            d.append(code)
        # лишаємось на тій самій вкладці: інакше вибір з холодильника викидав у «Овочі»
        tab = context.user_data.get("grp") or catalog.key_of(code)
        return await _show(update, *ui.draft(child, d, intro, tab, show_rare,
                                             when=_meal_when(context)))

    if action == "save":
        d = _draft(context)
        if not d:
            return await _show(update, *ui.draft(child, d, intro, "fav"))
        if len(parts) == 2:
            return await _show(update, *ui.pick_kind(d, _meal_day(context), _meal_at(context), intro))
        kind = parts[2]
        ts = _meal_ts(context, kind)
        fresh = _save_meal(child, d, kind, user.id, ts)
        context.user_data["draft"] = []
        _forget_day(context)
        return await _record_and_continue(update, context, child, d, kind, fresh, ts)

    if action == "day":
        d = _draft(context)
        choice = parts[2] if len(parts) > 2 else "0"
        if choice == "ask":
            context.user_data["await"] = {"k": "mealdate"}
            return await _show(update, ui.MEAL_DATE_PROMPT)
        if not choice.isdigit():
            return await _show(update, *ui.home(child, intro))
        back = datetime.now(ui.TZ).date() - timedelta(days=min(int(choice), 365))
        hhmm = parts[3] if len(parts) > 3 and len(parts[3]) == 4 and parts[3].isdigit() else ""
        _set_day(context, back, f"{hhmm[:2]}:{hhmm[2:]}" if hhmm else None)
        if not d:
            return await _show(update, *ui.draft(child, d, intro,
                                                 context.user_data.get("grp", "fav"), show_rare,
                                                 when=_meal_when(context)))
        return await _show(update, *ui.pick_kind(d, back, _meal_at(context), intro))

    if action == "quick":
        code, kind = parts[2], _guess_kind()
        fresh = _save_meal(child, [code], kind, user.id)
        return await _record_and_continue(update, context, child, [code], kind, fresh)

    if action == "fr":
        context.user_data.pop("await", None)
        stock = db.pantry_codes(fid)
        since = {r["code"]: r["added_ts"] for r in db.pantry(fid)}
        return await _show(update, *ui.fridge(child, stock, since, intro))

    if action == "fradd":
        key = parts[2] if len(parts) > 2 else "veg"
        return await _show(update, *ui.fridge_pick(child, key, db.pantry_codes(fid),
                                                   intro, show_rare))

    if action == "frt":
        code = parts[2]
        put = db.pantry_toggle(fid, code, user.id)
        await query.answer("Поклав у холодильник" if put else "Забрав з холодильника")
        return await _show(update, *ui.fridge_pick(child, catalog.key_of(code),
                                                   db.pantry_codes(fid), intro, show_rare))

    if action == "frdel":
        stock = db.pantry_codes(fid)
        if not stock:
            return await _show(update, *ui.fridge(child, stock, {}, intro))
        return await _show(update, *ui.fridge_remove(child, stock))

    if action == "frx":
        db.pantry_remove(fid, parts[2])
        stock = db.pantry_codes(fid)
        if not stock:
            return await _show(update, *ui.fridge(child, stock, {}, intro))
        return await _show(update, *ui.fridge_remove(child, stock))

    if action == "frclear":
        db.pantry_clear(fid)
        return await _show(update, *ui.fridge(child, [], {}, intro))

    if action == "frtext":
        context.user_data["await"] = {"k": "fridge"}
        return await _show(update, ui.FRIDGE_TEXT_PROMPT)

    if action == "frgen":
        stock = db.pantry_codes(fid)
        context.user_data["plate_back"] = "f:frgen"
        plates = suggest.stock_plates(ui.months_of(child), intro, stock, 6)
        return await _show(update, *ui.fridge_plates(child, plates, stock))

    if action == "frbuy":
        stock = db.pantry_codes(fid)
        items = suggest.shopping(ui.months_of(child), intro, stock)
        context.user_data["buy"] = [c for c, _ in items]
        return await _show(update, *ui.fridge_shopping(child, items, stock, intro))

    if action == "frbuyall":
        db.pantry_add(fid, context.user_data.get("buy", []), user.id)
        context.user_data.pop("buy", None)
        stock = db.pantry_codes(fid)
        since = {r["code"]: r["added_ts"] for r in db.pantry(fid)}
        return await _show(update, *ui.fridge(child, stock, since, intro))

    if action == "frput":
        codes = context.user_data.get("found", [])
        added = db.pantry_add(fid, codes, user.id)
        return await _show(update, *ui.fridge_added(added, [c for c in codes if c not in added]))

    if action == "rare":
        db.set_kv(fid, "rare", "0" if show_rare else "1")
        show_rare = not show_rare
        where = parts[2] if len(parts) > 2 else "lib"
        key = parts[3] if len(parts) > 3 else "veg"
        if where == "lg":
            return await _show(update, *ui.group_list(child, key, intro, show_rare))
        if where == "grp":
            return await _show(update, *ui.draft(child, _draft(context), intro, key, show_rare))
        if where == "fradd":
            return await _show(update, *ui.fridge_pick(child, key, db.pantry_codes(fid),
                                                       intro, show_rare))
        if where == "set":
            remind = db.get_kv(fid, "remind", "1") == "1"
            return await _show(update, *ui.settings(child, fid, remind, show_rare, user.id))
        return await _show(update, *ui.library(child, intro, show_rare))

    if action in ("next", "nxo", "plan") and ui.months_of(child) < ui.PREP_UNTIL and not intro:
        # до 6 міс каталог порожній («усе введено») - ведемо в «Готуємось»
        return await _show(update, *ui.prep(child))

    if action in ("next", "nxo"):
        stock = db.pantry_codes(fid)
        hold = suggest.holding(intro, db.now())
        # «Інші варіанти»: показане відкладаємо, поки не скінчиться все, тоді по колу
        skip = context.user_data.get("nxskip", []) + context.user_data.get("next", []) \
            if action == "nxo" else []
        items = [] if hold else suggest.next_products(ui.feed_months(child), intro, stock,
                                                      exclude=set(skip))
        if not items and skip and not hold:
            skip = []
            items = suggest.next_products(ui.feed_months(child), intro, stock)
        context.user_data["nxskip"] = skip
        context.user_data["next"] = [c for c, _ in items]
        return await _show(update, *ui.next_up(child, intro, items, hold, stock))

    if action == "plan":
        return await _show(update, *_plan_screen(child, intro, context, parts[2] if len(parts) > 2 else ""))

    if action == "nxfr":
        codes = context.user_data.get("next", [])
        added = db.pantry_add(fid, codes, user.id)
        return await _show(update, *ui.fridge_added(added, [c for c in codes if c not in added]))

    if action == "eaten":
        return await _show(update, *ui.eaten(child, intro, parts[2] if len(parts) > 2 else None))

    if action == "alg":
        return await _show(update, *ui.allergens_screen(child, intro, db.pantry_codes(fid)))

    if action == "iron":
        return await _show(update, *ui.iron_screen(child, intro))

    if action == "lib":
        return await _show(update, *ui.library(child, intro, show_rare))

    if action == "lg":
        return await _show(update, *ui.group_list(child, parts[2], intro, show_rare))

    if action == "p":
        return await _show(update, *ui.card(child, parts[2], intro))

    if action == "react":
        return await _show(update, *ui.react_menu(parts[2]))

    if action == "rx":
        code, kind = parts[2], parts[3]
        db.add_reaction(cid, code, kind, user.id)
        db.close_nudges_for(cid, code)
        return await _show(update, *ui.react_saved(code, kind))

    if action == "rxnote":
        context.user_data["await"] = {"k": "rxnote", "code": parts[2]}
        return await _show(update, "Напиши нотатку одним повідомленням.")

    if action == "st":
        code, status = parts[2], parts[3]
        if code not in intro:
            db.touch_intro(cid, code, db.now())
        db.set_status(cid, code, status)
        db.close_nudges_for(cid, code)
        return await _show(update, *ui.card(child, code, db.intro_map(cid)))

    if action == "rxlog":
        return await _show(update, *ui.reactions_log(child))

    if action == "plates":
        band = parts[2] if len(parts) > 2 else None
        return await _show(update, *ui.plates_screen(child, band))

    if action == "pl":
        return await _show(update, *ui.plate_card(child, parts[2], intro))

    if action == "plu":
        plate = catalog.plate(parts[2])
        context.user_data["draft"] = list(plate["items"])[:6]
        return await _show(update, *ui.pick_kind(context.user_data["draft"], _meal_day(context), _meal_at(context), intro))

    if action == "gen":
        context.user_data["plate_back"] = "f:gen"
        plates = suggest.generate(ui.months_of(child), intro, 6)
        return await _show(update, *ui.generated(child, plates))

    if action == "gp":
        codes = suggest.decode(parts[2])
        if not codes:
            return await _show(update, *ui.plates_screen(child))
        back = context.user_data.get("plate_back", "f:gen")
        return await _show(update, *ui.gen_plate_card(child, codes, intro, back))

    if action == "gu":
        codes = suggest.decode(parts[2])[:6]
        context.user_data["draft"] = codes
        return await _show(update, *ui.pick_kind(codes, _meal_day(context), _meal_at(context), intro))

    if action == "have":
        context.user_data["await"] = {"k": "have"}
        return await _show(update, ui.HAVE_PROMPT)

    if action == "hv":
        found = context.user_data.get("found", [])
        if not found:
            context.user_data["await"] = {"k": "have"}
            return await _show(update, ui.HAVE_PROMPT)
        plates = suggest.complete(ui.months_of(child), intro, found, 3)
        return await _show(update, *ui.have(child, found, plates, intro))

    if action == "rec":
        page = next((int(x[1:]) for x in parts[2:] if x[:1] == "p" and x[1:].isdigit()), 0)
        return await _show(update, *ui.recipes_screen(child, "all" in parts[2:], db.pantry_codes(fid),
                                                      any_style="any" in parts[2:], page=page))

    if action == "rback":   # з рецепта назад до результатів пошуку, без повторного набору
        rq = context.user_data.get("rq")
        res = search.find(rq["q"]) if rq else None
        if not res or not (res["codes"] or res["recipes"]):
            return await _show(update, *ui.recipes_screen(child, False, db.pantry_codes(fid)))
        return await _show(update, *_search_screen(child, rq["q"], res, bool(rq.get("rfind"))))

    if action == "rfind":
        context.user_data["await"] = {"k": "rfind"}
        return await _show(update, ui.RECIPE_FIND_PROMPT)

    if action == "rfridge":
        return await _show(update, *ui.recipes_from_fridge(child, db.pantry_codes(fid)))

    if action == "r":
        if not catalog.recipe(parts[2] if len(parts) > 2 else ""):
            return
        origin = parts[3] if len(parts) > 3 else ""
        back = {"s": ("‹ До пошуку", "f:rback"), "f": ("‹ Що зварити", "f:rfridge")}.get(origin, ("‹ Рецепти", "f:rec"))
        return await _show(update, *ui.recipe_card(child, parts[2], db.pantry_codes(fid), back))

    if action == "ru":
        recipe = catalog.recipe(parts[2])
        if not recipe:
            return await _show(update, *ui.recipes_screen(child, False, db.pantry_codes(fid)))
        # страва цілком: усі продукти, без обрізання (борщ з куркою - 7, сметана губилась)
        context.user_data["draft"] = list(dict.fromkeys(recipe["products"]))[:MAX_PLATE]
        return await _show(update, *ui.pick_kind(context.user_data["draft"], _meal_day(context), _meal_at(context), intro))

    if action == "diary":
        offset = int(parts[2]) if len(parts) > 2 else 0
        return await _show(update, *ui.diary(child, max(offset, -365)))

    if action == "mdel":
        db.delete_meal(int(parts[2]))
        return await _show(update, *ui.diary(child))

    if action == "mnote":
        context.user_data["await"] = {"k": "mnote", "id": int(parts[2])}
        return await _show(update, "Напиши нотатку до цього прийому одним повідомленням.")

    if action == "ach":
        return await _show(update, *ui.album(child))

    if action == "act":
        days = int(parts[2]) if len(parts) > 2 else 7
        since, _, _ = ui.day_bounds(-(days - 1))
        own = {r["family_id"] for o in feedback.owners() for r in
               db.q("SELECT family_id FROM member WHERE user_id=?", (o,))}
        others = db.meals_by_user(since, own)
        others.pop(user.id, None)
        return await _show(update, *ui.activity(child, user.id, days, others))

    if action == "stats":
        return await _show(update, *ui.stats(child, intro))

    if action == "grow":
        return await _show(update, *ui.growth_screen(child))

    if action == "bdm":   # з картки «N місяців»: вага, потім зріст, кожне можна пропустити
        context.user_data["await"] = {"k": "weight", "chain": 1}
        return await _show(update, "Вага в кілограмах. Наприклад: 8.4", M([[GSKIP]]))

    if action == "gskip":
        step = (context.user_data.get("await") or {}).get("k")
        if step == "weight":
            context.user_data["await"] = {"k": "height", "chain": 1}
            return await _show(update, "Тоді зріст у сантиметрах. Наприклад: 68.5", M([[GSKIP]]))
        context.user_data.pop("await", None)
        return await _show(update, *ui.growth_screen(child))

    if action == "gw":
        context.user_data["await"] = {"k": "weight"}
        return await _show(update, "Вага в кілограмах. Наприклад: 8.4")

    if action == "gh":
        context.user_data["await"] = {"k": "height"}
        return await _show(update, "Зріст у сантиметрах. Наприклад: 68.5")

    if action == "set":
        remind = db.get_kv(fid, "remind", "1") == "1"
        return await _show(update, *ui.settings(child, fid, remind, show_rare, user.id))

    if action == "style":
        db.set_kv(fid, "style", "blw" if ui.spoon(child) else "spoon")
        remind = db.get_kv(fid, "remind", "1") == "1"
        return await _show(update, *ui.settings(child, fid, remind, show_rare, user.id))

    if action == "vd":
        sub = parts[2] if len(parts) > 2 else ""
        conf = db.vitd_conf(fid)
        today = datetime.now(ui.TZ).date()
        if sub == "on":
            if not conf["on"] and not conf["from"]:
                db.set_kv(fid, "vitd_from", today.isoformat())
                db.set_kv(fid, "vitd_at", db.VITD_DEFAULT_AT)
            db.set_kv(fid, "vitd_on", "0" if conf["on"] else "1")
        elif sub == "ev":
            db.set_kv(fid, "vitd_every", parts[3])
        elif sub == "from":
            db.set_kv(fid, "vitd_from", (today + timedelta(days=int(parts[3]))).isoformat())
        elif sub == "at":
            db.set_kv(fid, "vitd_at", f"{parts[3][:2]}:{parts[3][2:]}")
        elif sub == "to":
            db.set_kv(fid, "vitd_chat", str(user.id) if parts[3] == "me" else "")
        elif sub == "attext":
            context.user_data["await"] = {"k": "vdtime"}
            return await _show(update, "Час нагадування. Наприклад: 07:30")
        reminders.vitd_job(context.job_queue, fid)
        return await _show(update, *ui.vitd(child, fid))

    if action == "vdok":
        stamp = datetime.now(ui.TZ).strftime("%H:%M")
        return await _show(update, f"☀️ Вітамін D: дали ✅ {stamp}")

    if action == "rem":
        cur = db.get_kv(fid, "remind", "1") == "1"
        db.set_kv(fid, "remind", "0" if cur else "1")
        return await _show(update, *ui.settings(child, fid, not cur, show_rare, user.id))

    if action == "inv":
        code = db.new_invite(member["family_id"])
        text = ("🔗 <b>Код запрошення</b>\n\n"
                f"<code>{code}</code>\n\n"
                f"Перешли цей код другому дорослому. Хай відкриє бота, натисне "
                f"«У мене є код запрошення» і надішле його.\n\n"
                f"Код одноразовий і діє добу. Не викладай його публічно: "
                f"той, хто його введе, побачить щоденник дитини.")
        return await _show(update, text, M([[B("‹ Налаштування", callback_data="f:set")]]))

    if action == "privacy":
        return await _show(update, *ui.privacy(child))

    if action == "wipe":
        if len(parts) == 2:
            return await _show(update, *ui.wipe_confirm(child))
        db.wipe_family(member["family_id"])
        context.user_data.clear()
        log.info("родина %s видалила свої дані", member["family_id"])
        return await _show(update,
                           "🗑 Дані видалено. Профіль, щоденник, реакції, виміри і "
                           "холодильник стерті.\n\nЯкщо захочеш почати наново - /start.")

    if action == "editbirth":
        context.user_data["await"] = {"k": "editbirth"}
        return await _show(update, "Нова дата народження. Формат: 15.01.2026")

    if action == "nudge":
        # відповідь на нагадування: f:nudge:<id>:<ok|react>
        nid, choice = int(parts[2]), parts[3]
        row = db.q1("SELECT * FROM nudge WHERE id=?", (nid,))
        db.close_nudge(nid)
        if not row:
            return await _show(update, *ui.home(child, intro))
        if choice == "ok":
            db.set_status(cid, row["code"], "ok")
            return await _show(update, *ui.card(child, row["code"], db.intro_map(cid)))
        return await _show(update, *ui.react_menu(row["code"]))

    return await _show(update, *ui.home(child, intro))


BAD_CODE = "Код не підійшов. Він одноразовий і діє добу - попроси новий."


async def _join(update: Update, context: ContextTypes.DEFAULT_TYPE, code: str) -> None:
    """Вступ у родину за кодом - з екрана «Надішли код» або з кнопки підтвердження."""
    user = update.effective_user
    if not db.use_invite(code, user.id, _who(update)):
        await _show(update, BAD_CODE)
        return
    child = db.child_of(user.id)
    if not child:
        context.user_data["await"] = {"k": "child_name"}
        await _show(update, "Приєднав. Як звати дитину?")
        return
    await _show(update, f"Готово, ти в родині. Профіль: {html.escape(child['name'])}.")
    await _send(update, *ui.home(child, db.intro_map(child["id"])))


async def _invite_in_text(update: Update, query: str) -> bool:
    """Код, надісланий просто в чат (21.10 його тричі ковтнув пошук).
    Вступ лише після кнопки: учасник іншої родини з неї вийде."""
    m = INVITE_RE.search(query)
    if not m or not re.search(r"\d", m[1]):
        return False
    code = m[1].upper()
    family_id = db.invite_family(code)
    if not family_id:
        if "код" not in query.lower():
            return False
        await update.message.reply_text(BAD_CODE)
        return True
    target = db.q1("SELECT name FROM child WHERE family_id=? ORDER BY id LIMIT 1", (family_id,))
    mine = db.child_of(update.effective_user.id)
    member = db.member(update.effective_user.id)
    if member and member["family_id"] == family_id:
        await update.message.reply_text("Ти вже в цій родині.")
        return True
    text = "🔗 Це код запрошення в родину"
    if target:
        text += f", де дитина {target['name']}"
    text += ". Приєднатися?"
    if mine:
        text += f"\n\nТвій теперішній профіль ({mine['name']}) лишиться без тебе."
    await update.message.reply_text(text, reply_markup=M([
        [B("✅ Приєднатися", callback_data=f"f:joincode:{code}")],
        [B("🏠 Головна", callback_data="f:home")]]))
    return True


def _plan_screen(child, intro: dict, context: ContextTypes.DEFAULT_TYPE, sub: str = ""):
    """«📅 Що дати завтра»: sub o - інший новий, m - інше меню з тим самим новим."""
    if ui.months_of(child) < ui.PREP_UNTIL and not intro:
        return ui.prep(child)
    last = context.user_data.get("plan_new")
    skip = context.user_data.get("planskip", []) if sub == "o" else []
    if sub == "o" and last:
        skip = skip + [last]
    plan = suggest.day_plan(ui.feed_months(child), intro, db.now(), exclude=set(skip),
                            keep=last if sub == "m" else None)
    if sub == "o" and not plan["new"] and skip:     # перебрали все - по колу
        skip = []
        plan = suggest.day_plan(ui.feed_months(child), intro, db.now())
    context.user_data["planskip"] = skip
    context.user_data["plan_new"] = plan["new"]
    return ui.plan_tomorrow(child, plan, intro)


def _direct_screen(cb: str, child, intro: dict, context: ContextTypes.DEFAULT_TYPE):
    """Екран, на який веде короткий пошуковий запит (search.DIRECT)."""
    if cb == "f:alg":
        return ui.allergens_screen(child, intro, db.pantry_codes(child["family_id"]))
    if cb == "f:iron":
        return ui.iron_screen(child, intro)
    if cb == "f:eaten":
        return ui.eaten(child, intro)
    if cb == "f:plan":
        return _plan_screen(child, intro, context)
    return ui.home(child, intro)


async def on_free_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Будь-який інший текст: показуємо головну, а не мовчимо."""
    track(update)
    if await _invite_in_text(update, update.message.text or ""):
        return
    if not db.member(update.effective_user.id) and not may_create(update):
        return
    got = await ensure(update, context)
    if not got:
        return
    _, child = got
    intro = db.intro_map(child["id"])
    query = update.message.text or ""
    res = search.find(query)
    track_search(update, query, len(res["codes"]) + len(res["recipes"]))
    if res["codes"] or res["recipes"]:
        context.user_data["found"] = res["codes"]
        context.user_data["rq"] = {"q": query[:200], "rfind": 0}   # «‹ До пошуку» з картки рецепта
        text, kb = _search_screen(child, query, res, False)
        await _send(update, text, kb)
        return
    tip = search.hint(query)
    when = parse_when(query, loose=True)
    # дата в тексті перемагає лише там, де підказка мовчить або сама про «що їли»:
    # «вага 8.4» і «вчора не прийшло нагадування» - це не запис за дату
    if when and (not tip or tip[2][0][1] == "f:eaten" or tip[2][0][1].startswith("f:day")):
        # «Ні, це було 22 червня», «сьогодні об 11:30 був прийом»: одразу кнопка запису
        day, at = when
        back = (datetime.now(ui.TZ).date() - day).days
        label = ui.when_label(day, at)
        cb = f"f:day:{back}" + (f":{at.replace(':', '')}" if at else "")
        context.user_data["fb_draft"] = query[:feedback.TEXT_LIMIT]
        await update.message.reply_text(
            f"📅 Записати прийом за {label}? Обереш продукти, і запис ляже в цей день щоденника.",
            reply_markup=M([[B(f"🍽 Записати за {label}", callback_data=cb)],
                            [B(f"📔 Щоденник за {ui.day_label(day)}", callback_data=f"f:diary:{-back}")],
                            [B("💬 Не те, надіслати автору", callback_data="f:fbsend")],
                            [B("🏠 Головна", callback_data="f:home")]]))
        return
    screen = search.direct(query)
    if screen:
        await _send(update, *_direct_screen(screen, child, intro, context))
        return
    if tip:
        answer, guide, buttons = tip
        context.user_data["fb_draft"] = query[:feedback.TEXT_LIMIT]
        await update.message.reply_text(
            f"💡 {answer}",
            reply_markup=M([[B(t, callback_data=cb) for t, cb in buttons],
                            [B("ℹ️ Інструкція", callback_data=f"f:guide:{guide}")],
                            [B("💬 Не те, надіслати автору", callback_data="f:fbsend")],
                            [B("🏠 Головна", callback_data="f:home")]]))
        return
    if feedback.looks_like_message(query):
        context.user_data["fb_draft"] = query[:feedback.TEXT_LIMIT]
        await update.message.reply_text(
            "У бібліотеці такого не знайшов. Схоже на питання - надіслати його автору бота?",
            reply_markup=M([[B("💬 Так, надіслати автору", callback_data="f:fbsend")],
                            [B("🏠 Головна", callback_data="f:home")]]))
        return
    text, kb = ui.home(child, intro)
    await update.message.reply_text(
        "Керування кнопками. Ще можна просто написати продукт або страву - наприклад "
        "«гарбуз» чи «гарбузовий суп» - і я покажу рецепти й підкажу тарілку. "
        "Посилання на YouTube працює як раніше.",
        reply_markup=ReplyKeyboardRemove())
    await _send(update, text, kb)
