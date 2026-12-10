import asyncio, html, os, re, sqlite3, tempfile, time
from datetime import datetime, timedelta, timezone
from aiohttp import web, ClientSession, ClientTimeout
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BotCommand, CallbackQuery, FSInputFile, InlineKeyboardButton as Btn,
                           InlineKeyboardMarkup, MenuButtonWebApp, Message, WebAppInfo)
from aiogram.utils.web_app import safe_parse_webapp_init_data

load_dotenv()
TOKEN = os.environ["BOT_TOKEN"]
ADMINS = {int(x) for x in os.environ["ADMIN_IDS"].split(",") if x.strip()}
URL = os.environ["WEBAPP_URL"]
PORT = int(os.getenv("PORT", 8080))
BASE = os.path.dirname(os.path.abspath(__file__))
TZ = timezone(timedelta(hours=5))  # Toshkent vaqti
FEED = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
LINK = re.compile(r"(?:https?://)?(?:www\.)?t\.me/[\w+/-]+", re.I)
PIN_DAYS = 7
MAX_ADD = 10  # ilovadan bir so'rovda ko'pi bilan nechta havola qo'shiladi
INIT_MAX_AGE = int(os.getenv("INIT_MAX_AGE", 86400))  # initData amal qilish muddati (soniya)
e = html.escape
BOT = None

DB_PATH = os.getenv("DB_PATH", os.path.join(BASE, "data.db"))
PHOTOS = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "photos")
os.makedirs(PHOTOS, exist_ok=True)
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS cats(id INTEGER PRIMARY KEY, name TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,
  cat INTEGER REFERENCES cats(id) ON DELETE CASCADE,
  name TEXT, link TEXT, about TEXT, type TEXT, clicks INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY);
""")
if not db.execute("SELECT 1 FROM cats").fetchone():
    db.executemany("INSERT INTO cats(name,note) VALUES(?,?)", [
        ("🚀 RAZGON", "kichik depozitni tez oshirish, xavfi juda yuqori"),
        ("📈 STABIL DAROMAD", "sokin savdo, kichik lot, uzoq muddatga"),
        ("🎯 SNAYPER ENTRY", "kam, lekin aniq nuqtadan kirish signallari")])
db.commit()


def cols(t):
    return [r["name"] for r in db.execute(f"PRAGMA table_info({t})")]


if "created" not in cols("channels"):
    db.execute("ALTER TABLE channels ADD created INTEGER DEFAULT 0")
for col in ("verified", "members", "checked", "pinned"):
    if col not in cols("channels"):
        db.execute(f"ALTER TABLE channels ADD {col} INTEGER DEFAULT 0")
if "photo" not in cols("channels"):
    db.execute("ALTER TABLE channels ADD photo TEXT DEFAULT ''")
if "joined" not in cols("users"):
    db.execute("ALTER TABLE users ADD joined INTEGER DEFAULT 0")
if "active" not in cols("users"):  # 0 = botga hali yozib bo'lmaydi (/start bosmagan yoki bloklagan)
    db.execute("ALTER TABLE users ADD active INTEGER DEFAULT 1")
db.executescript("""
CREATE TABLE IF NOT EXISTS likes(user INTEGER,
  channel INTEGER REFERENCES channels(id) ON DELETE CASCADE, PRIMARY KEY(user,channel));
CREATE TRIGGER IF NOT EXISTS stamp AFTER INSERT ON channels BEGIN
  UPDATE channels SET created=strftime('%s','now') WHERE id=NEW.id; END;
CREATE TABLE IF NOT EXISTS suggestions(id INTEGER PRIMARY KEY, user INTEGER,
  name TEXT, link TEXT, about TEXT, created INTEGER, status TEXT DEFAULT 'wait');
CREATE TABLE IF NOT EXISTS sent(key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY, user INTEGER,
  channel INTEGER REFERENCES channels(id) ON DELETE CASCADE, reason TEXT, created INTEGER,
  status TEXT DEFAULT 'wait', UNIQUE(user, channel));
CREATE TABLE IF NOT EXISTS promos(id INTEGER PRIMARY KEY, user INTEGER, uname TEXT,
  link TEXT, note TEXT, created INTEGER, status TEXT DEFAULT 'wait');
""")
db.commit()

TYPES = {"open": "🌐 Ochiq", "private": "🔒 Yopiq", "request": "📩 Zayafka"}
REASONS = {"scam": "Firibgar / aldov", "dead": "Havola ishlamaydi", "other": "Boshqa sabab"}
TASKS = set()


def bg(coro):
    """Fon vazifasini ishga tushiradi va yo'qolib ketmasligi uchun saqlab qo'yadi."""
    t = asyncio.create_task(coro)
    TASKS.add(t)
    t.add_done_callback(TASKS.discard)


def run(sql, *args):
    cur = db.execute(sql, args)
    db.commit()
    return cur


def q(sql, *args):
    return db.execute(sql, args).fetchall()


def one(sql, *args):
    return q(sql, args)[0][0]


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [Btn(text=t, callback_data=d) for t, d in row] for row in rows])


def norm(raw):
    """Havolani yagona ko'rinishga keltiradi. Kanal bo'lmasa None."""
    path = re.sub(r"^(?:https?://)?(?:www\.)?t\.me/", "", raw, flags=re.I).strip("/")
    first, _, rest = path.partition("/")
    low = first.lower()
    if low == "joinchat":
        tail = rest.split("/")[0]
        return "https://t.me/joinchat/" + tail if tail else None
    if first.startswith("+"):
        return "https://t.me/" + first if len(first) > 1 else None
    if re.fullmatch(r"[A-Za-z]\w{3,}", first) and low not in ("addlist", "share", "proxy", "socks"):
        return "https://t.me/" + low
    return None


def parse(line):
    """Havolani o'zi topadi: undan oldingisi nom, keyingisi tavsif."""
    m = LINK.search(line)
    if not m:
        return None
    link = norm(m.group(0))
    if not link:
        return None
    name = line[:m.start()].strip(" |-–")
    about = line[m.end():].strip(" |-–")
    return name[:60], link, about[:200]


def kind_of(link):
    return "private" if re.search(r"t\.me/(\+|joinchat/)", link, re.I) else "open"


def username_of(link):
    m = re.search(r"t\.me/([A-Za-z]\w{3,})", link)
    return "@" + m.group(1) if m and kind_of(link) == "open" else None


async def notify(bot, text, markup=None):
    for a in ADMINS:
        try:
            await bot.send_message(a, text, reply_markup=markup)
        except Exception:
            pass


async def enrich(bot, ch_id):
    """Ochiq kanalning nomi, tavsifi, logotipi va obunachilar sonini Telegram'dan oladi."""
    rows = q("SELECT * FROM channels WHERE id=?", ch_id)
    if not rows:
        return
    r = rows[0]
    uname = username_of(r["link"])
    run("UPDATE channels SET checked=strftime('%s','now') WHERE id=?", ch_id)
    if not uname:
        return
    try:
        chat = await bot.get_chat(uname)
        members = await bot.get_chat_member_count(uname)
        photo = r["photo"]
        if chat.photo:
            photo = f"{ch_id}.jpg"
            await bot.download(chat.photo.small_file_id, destination=os.path.join(PHOTOS, photo))
        run("UPDATE channels SET name=?, about=?, members=?, photo=? WHERE id=?",
            r["name"] or (chat.title or uname)[:60],
            r["about"] or (chat.description or "").split("\n")[0][:200],
            members, photo, ch_id)
    except Exception as x:
        print("enrich:", uname, x)
        if not r["name"]:
            run("UPDATE channels SET name=? WHERE id=?", uname, ch_id)


DUP = "allaqachon bor"


def exists(link):
    return bool(q("SELECT 1 FROM channels WHERE "
                  "rtrim(replace(lower(link),'http://','https://'),'/')=?", link.lower().rstrip("/")))


async def add_channel(bot, cat, p):
    """Qo'shadi va natijani qaytaradi: (True, nom) yoki (False, sabab)."""
    name, link, about = p
    if exists(link):
        return False, DUP
    kind = kind_of(link)
    if kind == "private" and not name:
        return False, "yopiq kanal — havoladan oldin nomini yozing"
    cid = run("INSERT INTO channels(cat,name,link,about,type) VALUES(?,?,?,?,?)",
              cat, name, link, about, kind).lastrowid
    await enrich(bot, cid)
    return True, q("SELECT name FROM channels WHERE id=?", cid)[0]["name"]


def toggle_pin(ch):
    now = int(time.time())
    run("UPDATE channels SET pinned=CASE WHEN pinned>? THEN 0 ELSE ? END WHERE id=?",
        now, now + PIN_DAYS * 86400, ch)


def once(key):
    try:
        run("INSERT INTO sent VALUES(?)", key)
        return True
    except sqlite3.IntegrityError:
        return False


class S(StatesGroup):
    links = State()
    category = State()
    broadcast = State()
    confirm = State()
    edit = State()


public, admin = Router(), Router()
admin.message.filter(F.from_user.id.in_(ADMINS))
admin.callback_query.filter(F.from_user.id.in_(ADMINS))

BACK = [("⬅️ Menyu", "menu")]
MENU = kb([
    [("➕ Kanal qo'shish", "add")],
    [("📋 Kanallar", "list"), ("🗂 Kategoriyalar", "cats")],
    [("💡 Takliflar", "sugs"), ("📊 Statistika", "stats")],
    [("📢 Xabar yuborish", "cast")]])


def panel_text():
    return (f"⚙️ <b>ADMIN PANEL</b>\n\n"
            f"👥 Foydalanuvchilar: <b>{one('SELECT COUNT(*) FROM users')}</b>\n"
            f"📣 Kanallar: <b>{one('SELECT COUNT(*) FROM channels')}</b>\n"
            f"💡 Kutilayotgan takliflar: <b>{one('SELECT COUNT(*) FROM suggestions WHERE status=?', 'wait')}</b>\n"
            f"🚩 Shikoyatlar: <b>{one('SELECT COUNT(*) FROM reports WHERE status=?', 'wait')}</b>\n"
            f"⭐ Tepaga so'rovlar: <b>{one('SELECT COUNT(*) FROM promos WHERE status=?', 'wait')}</b>\n\n"
            f"<i>Hammasi ilovadagi ⚙️ tugmasida ham bor.</i>")


async def send_all(send):
    sent = 0
    for r in q("SELECT id FROM users WHERE active=1"):
        try:
            try:
                await send(r["id"])
            except TelegramRetryAfter as x:
                await asyncio.sleep(x.retry_after)
                await send(r["id"])
            sent += 1
        except TelegramForbiddenError:  # botni bloklagan: keyingi safar urinmaymiz
            run("UPDATE users SET active=0 WHERE id=?", r["id"])
        except Exception:
            pass
        await asyncio.sleep(0.05)
    return sent


# ───────── Takliflar (bot va ilova uchun umumiy) ─────────

def sug_text(r):
    return (f"💡 <b>YANGI TAKLIF</b>\n\n📛 <b>{e(r['name']) or '—'}</b>\n🔗 {e(r['link'])}\n"
            f"📝 {e(r['about']) or '—'}\n"
            f'👤 <a href="tg://user?id={r["user"]}">Taklif qilgan foydalanuvchi</a>')


def sug_kb(sid):
    return kb([[("✅ Qo'shish", f"sgok:{sid}"), ("❌ Rad etish", f"sgno:{sid}")]])


async def new_suggestion(bot, uid, text):
    """Ilovadan kelgan taklifni saqlaydi. Natija: (ok, foydalanuvchiga matn)."""
    day = int(time.time()) - 86400
    if one("SELECT COUNT(*) FROM suggestions WHERE user=? AND created>?", uid, day) >= 3:
        return False, "Bugun 3 ta taklif yubordingiz. Ertaga urinib ko'ring 🙂"
    lines = text.strip().splitlines()
    p = parse(lines[0]) if lines else None
    if not p:
        return False, "Havola topilmadi. Namuna: https://t.me/kanal"
    if kind_of(p[1]) == "private" and not p[0]:
        return False, "Yopiq kanal uchun nomini ham yozing: Nomi https://t.me/+AbCdEf"
    if exists(p[1]):
        return False, "Bu kanal botda allaqachon bor."
    if q("SELECT 1 FROM suggestions WHERE link=? AND status='wait'", p[1]):
        return False, "Bu kanal allaqachon taklif qilingan, admin ko'rib chiqmoqda."
    sid = run("INSERT INTO suggestions(user,name,link,about,created) "
              "VALUES(?,?,?,?,strftime('%s','now'))", uid, *p).lastrowid
    await notify(bot, sug_text(q("SELECT * FROM suggestions WHERE id=?", sid)[0]), sug_kb(sid))
    return True, "✅ Rahmat! Taklifingiz adminga yuborildi. Natijasini bot orqali bilasiz."


def claim(sid, status):
    """Taklifni faqat bir marta ko'rib chiqish mumkin: ikki admin bir vaqtda bosса ham."""
    if not run("UPDATE suggestions SET status=? WHERE id=? AND status='wait'", status, sid).rowcount:
        return None
    return q("SELECT * FROM suggestions WHERE id=?", sid)[0]


async def approve(bot, r, cat):
    try:
        ok, info = await add_channel(bot, cat, (r["name"], r["link"], r["about"]))
    except Exception as x:
        print("approve:", x)
        ok, info = False, "xatolik yuz berdi"
    if ok:
        try:
            await bot.send_message(r["user"], f"🎉 Siz taklif qilgan <b>{e(info)}</b> kanali botga qo'shildi!")
        except Exception:
            pass
    elif info != DUP:  # tuzatib qayta urinish mumkin bo'lsin: taklif navbatda qoladi
        run("UPDATE suggestions SET status='wait' WHERE id=?", r["id"])
        info += " — taklif navbatda qoldi"
    return ok, info


async def rejected(bot, r):
    try:
        await bot.send_message(r["user"], f"😔 Afsuski, <b>{e(r['name'] or r['link'])}</b> kanali qo'shilmadi.")
    except Exception:
        pass


# ───────── Foydalanuvchi qismi ─────────

@public.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    run("INSERT OR IGNORE INTO users(id,joined) VALUES(?,strftime('%s','now'))", m.from_user.id)
    run("UPDATE users SET active=1 WHERE id=?", m.from_user.id)
    await m.answer(
        f"👋 Salom, <b>{e(m.from_user.first_name or '')}</b>!\n\n"
        f"📊 <b>DESK HUB</b> — {one('SELECT COUNT(*) FROM channels')} ta trading kanal bir joyda.\n\n"
        "🔹 Kategoriyalar va 🏆 TOP kanallar\n"
        "🔹 📅 Forex kalendar, muhim yangilikdan 30 daqiqa oldin ⚠️ ogohlantirish\n"
        "🔹 🧰 Lot kalkulyatori va savdo sessiyalari\n"
        "🔹 🎮 Trading o'yini\n\n"
        "<i>Ochish uchun pastdagi tugmani bosing</i> 👇",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [Btn(text="📊 Ilovani ochish", web_app=WebAppInfo(url=URL))]]))


# ───────── Admin qismi (bot ichida) ─────────

@admin.message(Command("admin", "cancel"))
async def panel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(panel_text(), reply_markup=MENU)


@admin.callback_query(F.data == "menu")
async def menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text(panel_text(), reply_markup=MENU)
    await c.answer()


@admin.callback_query(F.data == "add")
async def add(c: CallbackQuery):
    await c.message.edit_text("➕ <b>Qaysi kategoriyaga?</b>", reply_markup=kb(
        [[(r["name"], f"cat:{r['id']}")] for r in q("SELECT * FROM cats")] + [BACK]))
    await c.answer()


@admin.callback_query(F.data.startswith("cat:"))
async def pick_cat(c: CallbackQuery, state: FSMContext):
    await state.set_state(S.links)
    await state.update_data(cat=int(c.data.split(":")[1]))
    await c.message.edit_text(
        "📝 <b>Havolalarni yuboring</b>, har biri alohida qatorda.\n\n"
        "🌐 <b>Ochiq kanal</b> — faqat havola yetarli:\n<code>https://t.me/kanal</code>\n"
        "Nomi, tavsifi va logotipi o'zi olinadi.\n\n"
        "🔒 <b>Yopiq kanal</b> — nomini ham yozing:\n<code>Nomi https://t.me/+AbCdEf</code>\n\n"
        "<i>Ochiq yoki yopiqligini bot o'zi aniqlaydi. Tugatgach /cancel bosing.</i>")
    await c.answer()


@admin.message(S.links, F.text)
async def save_links(m: Message, state: FSMContext):
    data, good, bad = await state.get_data(), [], []
    wait = await m.answer("⏳ Tekshirilmoqda...")
    for line in filter(str.strip, m.text.splitlines()):
        p = parse(line)
        if not p:
            bad.append(f"❌ {e(line[:60])} — havola topilmadi")
            continue
        ok, info = await add_channel(m.bot, data["cat"], p)
        (good if ok else bad).append(f"✅ {e(info)}" if ok else f"❌ {e(p[0] or p[1])} — {info}")
    await wait.delete()
    text = f"<b>Qo'shildi: {len(good)}</b>\n" + "\n".join(good[:15])
    if len(good) > 15:
        text += f"\n… va yana {len(good) - 15} ta"
    if bad:
        text += "\n\n<b>Qo'shilmadi:</b>\n" + "\n".join(bad[:15])
        if len(bad) > 15:
            text += f"\n… va yana {len(bad) - 15} ta"
    await m.answer(text + "\n\n<i>Yana yuboring yoki /cancel</i>", reply_markup=kb([BACK]))


@admin.callback_query(F.data == "list")
async def list_cats(c: CallbackQuery):
    await c.message.edit_text("📋 <b>Kategoriyani tanlang</b>", reply_markup=kb(
        [[(f"{r['name']} ({one('SELECT COUNT(*) FROM channels WHERE cat=?', r['id'])})",
           f"ls:{r['id']}:0")] for r in q("SELECT * FROM cats")] + [BACK]))
    await c.answer()


@admin.callback_query(F.data.startswith("ls:"))
async def list_channels(c: CallbackQuery):
    _, cat, page = c.data.split(":")
    page = int(page)
    rows = q("SELECT * FROM channels WHERE cat=? ORDER BY id LIMIT 11 OFFSET ?", cat, page * 10)
    buttons = [[(r["name"], f"ch:{r['id']}")] for r in rows[:10]]
    nav = []
    if page:
        nav.append(("⬅️", f"ls:{cat}:{page - 1}"))
    if len(rows) > 10:
        nav.append(("➡️", f"ls:{cat}:{page + 1}"))
    if nav:
        buttons.append(nav)
    await c.message.edit_text("📣 <b>Kanalni tanlang</b>" if rows else "📭 Bu yerda kanal yo'q",
                              reply_markup=kb(buttons + [[("⬅️ Orqaga", "list")]]))
    await c.answer()


@admin.callback_query(F.data.startswith("ch:"))
async def channel(c: CallbackQuery):
    await show_channel(c, c.data.split(":")[1])


async def show_channel(c: CallbackQuery, ch_id):
    rows = q("SELECT * FROM channels WHERE id=?", ch_id)
    if not rows:
        return await c.answer("Topilmadi")
    r = rows[0]
    pinned = r["pinned"] > time.time()
    moves = [[(f"↪️ {x['name']}", f"mv:{r['id']}:{x['id']}")]
             for x in q("SELECT * FROM cats WHERE id!=?", r["cat"])]
    await c.message.edit_text(
        f"📣 <b>{e(r['name'])}</b>\n🔗 {e(r['link'])}\n{TYPES.get(r['type'], '')}\n"
        f"📝 {e(r['about']) if r['about'] else '<i>tavsif yo‘q</i>'}\n"
        f"👥 Obunachilar: <b>{r['members'] or '—'}</b>\n"
        f"👆 Bosishlar: <b>{r['clicks']}</b>\n"
        f"🚩 Shikoyatlar: <b>{one('SELECT COUNT(*) FROM reports WHERE channel=? AND status=?', r['id'], 'wait')}</b>\n"
        f"{'✅ Tekshirilgan' if r['verified'] else '☑️ Tekshirilmagan'}"
        + (f"\n⭐ Tepada: {datetime.fromtimestamp(r['pinned'], TZ):%d.%m %H:%M} gacha" if pinned else ""),
        reply_markup=kb([[("✏️ Nomi", f"ed:{r['id']}:name"), ("✏️ Tavsif", f"ed:{r['id']}:about")],
                         [("☑️ Belgini olish" if r["verified"] else "✅ Tekshirilgan qilish", f"vf:{r['id']}"),
                          ("🔄 Turini almashtirish", f"ty:{r['id']}")],
                         [("☆ Tepadan olish" if pinned else f"⭐ {PIN_DAYS} kunga tepaga", f"pin:{r['id']}")]]
                        + moves + [[("🗑 O'chirish", f"askdel:{r['id']}")],
                                   [("⬅️ Orqaga", f"ls:{r['cat']}:0")]]))
    await c.answer()


@admin.callback_query(F.data.startswith("vf:"))
async def verify(c: CallbackQuery):
    ch = c.data.split(":")[1]
    run("UPDATE channels SET verified=1-verified WHERE id=?", ch)
    await show_channel(c, ch)


@admin.callback_query(F.data.startswith("pin:"))
async def pin(c: CallbackQuery):
    ch = c.data.split(":")[1]
    toggle_pin(ch)
    await show_channel(c, ch)


@admin.callback_query(F.data.startswith("ty:"))
async def toggle_type(c: CallbackQuery):
    ch = c.data.split(":")[1]
    rows = q("SELECT type FROM channels WHERE id=?", ch)
    if rows:
        keys = list(TYPES)
        nxt = keys[(keys.index(rows[0]["type"]) + 1) % 3] if rows[0]["type"] in keys else "open"
        run("UPDATE channels SET type=? WHERE id=?", nxt, ch)
    await show_channel(c, ch)


@admin.callback_query(F.data.startswith("ed:"))
async def edit(c: CallbackQuery, state: FSMContext):
    _, ch, field = c.data.split(":")
    await state.set_state(S.edit)
    await state.update_data(ch=int(ch), field=field)
    await c.message.answer(f"✏️ Yangi <b>{'nomini' if field == 'name' else 'tavsifini'}</b> yuboring."
                           "\n<i>Bekor qilish: /cancel</i>")
    await c.answer()


@admin.message(S.edit, F.text)
async def save_edit(m: Message, state: FSMContext):
    d = await state.get_data()
    field = "name" if d["field"] == "name" else "about"
    run(f"UPDATE channels SET {field}=? WHERE id=?", m.text.strip()[:200], d["ch"])
    await state.clear()
    await m.answer("✅ <b>Saqlandi</b>", reply_markup=kb([[("⬅️ Kanalga", f"ch:{d['ch']}")], BACK]))


@admin.callback_query(F.data.startswith("mv:"))
async def move(c: CallbackQuery):
    _, ch, cat = c.data.split(":")
    run("UPDATE channels SET cat=? WHERE id=?", cat, ch)
    await c.message.edit_text("✅ <b>Ko'chirildi</b>", reply_markup=kb([[("⬅️ Kanalga", f"ch:{ch}")], BACK]))
    await c.answer()


@admin.callback_query(F.data.startswith("askdel:"))
async def ask_del(c: CallbackQuery):
    rows = q("SELECT * FROM channels WHERE id=?", c.data.split(":")[1])
    if not rows:
        return await c.answer("Topilmadi")
    r = rows[0]
    await c.message.edit_text(f"⚠️ <b>{e(r['name'])}</b> o'chirilsinmi?", reply_markup=kb(
        [[("✅ Ha, o'chir", f"del:{r['id']}"), ("❌ Yo'q", f"ch:{r['id']}")]]))
    await c.answer()


@admin.callback_query(F.data.startswith("del:"))
async def delete(c: CallbackQuery):
    ch = c.data.split(":")[1]
    rows = q("SELECT cat FROM channels WHERE id=?", ch)
    run("DELETE FROM channels WHERE id=?", ch)
    back = [("⬅️ Ro'yxatga", f"ls:{rows[0]['cat']}:0")] if rows else []
    await c.message.edit_text("🗑 <b>O'chirildi</b>", reply_markup=kb([back, BACK] if back else [BACK]))
    await c.answer()


@admin.callback_query(F.data == "cats")
async def cats(c: CallbackQuery):
    rows = [[(f"🗑 {r['name']}", f"askcat:{r['id']}")] for r in q("SELECT * FROM cats")]
    await c.message.edit_text("🗂 <b>KATEGORIYALAR</b>\n<i>O'chirish uchun bosing</i>",
                              reply_markup=kb(rows + [[("➕ Yangi kategoriya", "newcat")], BACK]))
    await c.answer()


@admin.callback_query(F.data.startswith("askcat:"))
async def ask_cat(c: CallbackQuery):
    cat = c.data.split(":")[1]
    await c.message.edit_text("⚠️ Kategoriya ichidagi <b>kanallar ham o'chadi</b>. Aniqmi?",
                              reply_markup=kb([[("✅ Ha, o'chir", f"delcat:{cat}"), ("❌ Yo'q", "cats")]]))
    await c.answer()


@admin.callback_query(F.data.startswith("delcat:"))
async def del_cat(c: CallbackQuery):
    run("DELETE FROM cats WHERE id=?", c.data.split(":")[1])
    await c.message.edit_text("🗑 <b>O'chirildi</b>", reply_markup=kb([[("⬅️ Kategoriyalar", "cats")], BACK]))
    await c.answer()


@admin.callback_query(F.data == "newcat")
async def new_cat(c: CallbackQuery, state: FSMContext):
    await state.set_state(S.category)
    await c.message.answer("➕ Yuboring: <code>📚 NOMI | izoh</code>\n<i>Bekor qilish: /cancel</i>")
    await c.answer()


@admin.message(S.category, F.text)
async def save_cat(m: Message, state: FSMContext):
    name, _, note = m.text.partition("|")
    run("INSERT INTO cats(name,note) VALUES(?,?)", name.strip()[:40], note.strip())
    await state.clear()
    await m.answer("✅ <b>Kategoriya qo'shildi</b>\n\n" + panel_text(), reply_markup=MENU)


@admin.callback_query(F.data == "stats")
async def stats(c: CallbackQuery):
    now = int(time.time())
    top = q("SELECT name,clicks FROM channels ORDER BY clicks DESC LIMIT 10")
    lines = "\n".join(f"{i}. {e(r['name'])} — <b>{r['clicks']}</b>" for i, r in enumerate(top, 1))
    await c.message.edit_text(
        "📊 <b>STATISTIKA</b>\n\n"
        f"👥 Jami foydalanuvchi: <b>{one('SELECT COUNT(*) FROM users')}</b>\n"
        f"🆕 Bugun: <b>{one('SELECT COUNT(*) FROM users WHERE joined>?', now - 86400)}</b>\n"
        f"📅 Shu hafta: <b>{one('SELECT COUNT(*) FROM users WHERE joined>?', now - 604800)}</b>\n\n"
        f"📣 Kanallar: <b>{one('SELECT COUNT(*) FROM channels')}</b>\n"
        f"👆 Jami bosishlar: <b>{one('SELECT COALESCE(SUM(clicks),0) FROM channels')}</b>\n"
        f"❤️ Jami like: <b>{one('SELECT COUNT(*) FROM likes')}</b>\n"
        f"💡 Kutilayotgan takliflar: <b>{one('SELECT COUNT(*) FROM suggestions WHERE status=?', 'wait')}</b>\n\n"
        f"🏆 <b>Eng ko'p bosilgan:</b>\n{lines or '—'}",
        reply_markup=kb([BACK]))
    await c.answer()


@admin.callback_query(F.data == "sugs")
async def sugs(c: CallbackQuery):
    rows = q("SELECT * FROM suggestions WHERE status='wait' ORDER BY id LIMIT 20")
    await c.message.edit_text("💡 <b>TAKLIFLAR</b>" if rows else "💡 Hozircha yangi taklif yo'q",
                              reply_markup=kb([[((r["name"] or r["link"])[:40], f"sg:{r['id']}")] for r in rows] + [BACK]))
    await c.answer()


@admin.callback_query(F.data.startswith("sg:"))
async def sug(c: CallbackQuery):
    rows = q("SELECT * FROM suggestions WHERE id=?", c.data.split(":")[1])
    if not rows:
        return await c.answer("Topilmadi")
    await c.message.answer(sug_text(rows[0]), reply_markup=sug_kb(rows[0]["id"]))
    await c.answer()


@admin.callback_query(F.data.startswith("sgok:"))
async def sug_ok(c: CallbackQuery):
    sid = c.data.split(":")[1]
    if not q("SELECT 1 FROM suggestions WHERE id=? AND status='wait'", sid):
        return await c.answer("Bu taklif allaqachon ko'rib chiqilgan", show_alert=True)
    await c.message.edit_reply_markup(reply_markup=kb(
        [[(r["name"], f"sgc:{sid}:{r['id']}")] for r in q("SELECT * FROM cats")]))
    await c.answer("Kategoriyani tanlang")


@admin.callback_query(F.data.startswith("sgc:"))
async def sug_cat(c: CallbackQuery):
    _, sid, cat = c.data.split(":")
    if not q("SELECT 1 FROM cats WHERE id=?", cat):
        return await c.answer("Kategoriya topilmadi", show_alert=True)
    r = claim(sid, "ok")
    if not r:
        return await c.answer("Bu taklif allaqachon ko'rib chiqilgan", show_alert=True)
    await c.answer("⏳ Qo'shilmoqda...")
    ok, info = await approve(c.bot, r, int(cat))
    await c.message.edit_text(sug_text(r) + (f"\n\n✅ <b>Qo'shildi:</b> {e(info)}" if ok else f"\n\nℹ️ {e(info)}"))


@admin.callback_query(F.data.startswith("sgno:"))
async def sug_no(c: CallbackQuery):
    r = claim(c.data.split(":")[1], "no")
    if not r:
        return await c.answer("Bu taklif allaqachon ko'rib chiqilgan", show_alert=True)
    await c.message.edit_text(sug_text(r) + "\n\n❌ <b>Rad etildi</b>")
    await rejected(c.bot, r)
    await c.answer()


@admin.callback_query(F.data == "cast")
async def cast(c: CallbackQuery, state: FSMContext):
    await state.set_state(S.broadcast)
    await c.message.edit_text("📢 <b>Hammaga yuboriladigan xabarni jo'nating</b>\n"
                              "<i>Matn, rasm yoki video bo'lishi mumkin.</i>", reply_markup=kb([BACK]))
    await c.answer()


@admin.message(S.broadcast)
async def broadcast(m: Message, state: FSMContext):
    await state.set_state(S.confirm)
    await state.update_data(chat=m.chat.id, msg=m.message_id)
    await m.answer(f"👆 Shu xabar <b>{one('SELECT COUNT(*) FROM users WHERE active=1')}</b> ta foydalanuvchiga yuboriladi. "
                   "Tasdiqlaysizmi?", reply_markup=kb([[("✅ Yuborish", "castgo"), ("❌ Bekor", "menu")]]))


@admin.callback_query(F.data == "castgo")
async def cast_go(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    if "msg" not in d:
        return await c.answer("Xabar topilmadi, qaytadan boshlang", show_alert=True)
    await c.answer()
    await c.message.edit_text("⏳ Yuborilmoqda...")
    sent = await send_all(lambda uid: c.bot.copy_message(uid, d["chat"], d["msg"]))
    await c.message.edit_text(f"✅ <b>Yuborildi: {sent}</b>", reply_markup=kb([BACK]))


# ───────── Forex kalendar va ogohlantirishlar ─────────

CAL, cal_fail = [], 0
IMP = {"High": "🔴", "Medium": "🟠", "Low": "🟡"}


def hm(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M")


async def fetch_cal(bot):
    global CAL, cal_fail
    try:
        async with ClientSession(timeout=ClientTimeout(total=20)) as s:
            async with s.get(FEED, headers={"User-Agent": "Mozilla/5.0"}) as r:
                raw = await r.json(content_type=None)
        CAL = sorted(({"t": int(datetime.fromisoformat(x["date"]).timestamp()),
                       "title": x["title"], "cur": x["country"], "imp": x["impact"],
                       "fc": x.get("forecast") or "", "prev": x.get("previous") or ""}
                      for x in raw), key=lambda x: x["t"])
        cal_fail = 0
    except Exception:
        cal_fail += 1
        if cal_fail == 3:
            await notify(bot, "⚠️ <b>Forex kalendar yangilanmadi.</b> Manba ishlamayapti, "
                              "bot o'zi qayta urinib ko'radi.")


def ev_line(ev):
    extra = " · ".join(x for x in (ev["fc"] and f"Prognoz: {e(ev['fc'])}",
                                   ev["prev"] and f"Oldingi: {e(ev['prev'])}") if x)
    return f"{IMP.get(ev['imp'], '⚪')} <b>{hm(ev['t'])} {e(ev['cur'])}</b> · {e(ev['title'])}" + \
        (f"\n      <i>{extra}</i>" if extra else "")


async def news_loop(bot):
    last = 0
    while True:
        try:
            if time.time() - last > 3600:
                await fetch_cal(bot)
                last = time.time()
                for r in q("SELECT id FROM channels WHERE checked < ? LIMIT 20", int(last) - 604800):
                    await enrich(bot, r["id"])
                    await asyncio.sleep(1)
            now = time.time()
            due = [ev for ev in CAL if ev["imp"] == "High" and 0 < ev["t"] - now <= 1800
                   and once(f"a:{ev['t']}:{ev['cur']}:{ev['title']}")]
            if due:
                mins = int((due[0]["t"] - now) // 60) + 1
                text = (f"⚠️ <b>{mins} daqiqadan keyin muhim yangilik!</b>\n\n"
                        + "\n".join(ev_line(ev) for ev in due)
                        + "\n\n<i>Vaqt Toshkent bo'yicha. Bozorda keskin harakat bo'lishi mumkin, ehtiyot bo'ling.</i>")
                bg(send_all(lambda uid, t=text: bot.send_message(uid, t)))
            local = datetime.now(TZ)
            if CAL and local.hour == 8 and local.weekday() < 5 and once(f"d:{local.date()}"):
                today = [ev for ev in CAL if ev["imp"] == "High"
                         and datetime.fromtimestamp(ev["t"], TZ).date() == local.date()]
                if today:
                    text = (f"📅 <b>BUGUNGI MUHIM YANGILIKLAR</b> ({len(today)} ta)\n\n"
                            + "\n".join(ev_line(ev) for ev in today)
                            + "\n\n<i>Har biridan 30 daqiqa oldin eslatamiz. To'liq kalendar ilovada.</i>")
                    bg(send_all(lambda uid, t=text: bot.send_message(uid, t)))
        except Exception as x:
            print("news_loop:", x)
        await asyncio.sleep(60)


# ───────── Web-ilova API ─────────

async def index(_):
    return web.FileResponse(os.path.join(BASE, "index.html"))


def parse_init(init):
    """initData imzosi va yoshini tekshiradi. Yaroqsiz bo'lsa None."""
    try:
        d = safe_parse_webapp_init_data(TOKEN, init)
    except (ValueError, AttributeError, TypeError):
        return None
    try:
        if time.time() - d.auth_date.timestamp() > INIT_MAX_AGE:
            return None
    except Exception:
        pass
    return d


def user_id(init):
    d = parse_init(init)
    return d.user.id if d and d.user else None


async def payload(request):
    """So'rov tanasi va Telegram tasdiqlagan foydalanuvchi."""
    try:
        b = await request.json()
        d = parse_init(b["init"])
    except (ValueError, KeyError, TypeError):
        return None, None
    return (b, d.user) if d and d.user else (None, None)


def answer(ok, msg):
    return web.json_response({"ok": ok, "msg": msg})


async def data(request):
    uid = user_id(request.headers.get("X-Init", ""))
    if uid:  # /start bosmasdan menyu tugmasi orqali kirganlar ham statistikaga tushadi
        run("INSERT OR IGNORE INTO users(id,joined,active) VALUES(?,strftime('%s','now'),0)", uid)
    now = int(time.time())
    rows = q("""SELECT c.id, c.cat, c.name, c.link, c.about, c.type, c.verified, c.members, c.photo, c.clicks,
        c.created > ? AS fresh, c.pinned > ? AS top,
        COUNT(l.user) AS likes, COALESCE(MAX(l.user = ?), 0) AS liked
        FROM channels c LEFT JOIN likes l ON l.channel = c.id GROUP BY c.id""", now - 259200, now, uid)
    return web.json_response({"admin": uid in ADMINS,
                              "cats": [dict(r) for r in q("SELECT * FROM cats")],
                              "channels": [dict(r) for r in rows]})


async def photo(request):
    name = request.match_info["name"]
    path = os.path.join(PHOTOS, name)
    if not re.fullmatch(r"\d+\.jpg", name) or not os.path.exists(path):
        return web.Response(status=404)
    return web.FileResponse(path, headers={"Cache-Control": "max-age=86400"})


async def calendar(_):
    return web.json_response({"events": CAL})


async def like(request):
    try:
        body = await request.json()
        uid, ch = user_id(body["init"]), int(body["id"])
    except (ValueError, KeyError, TypeError):
        return web.Response(status=400)
    if not uid or not q("SELECT 1 FROM channels WHERE id=?", ch):
        return web.Response(status=400)
    if not run("DELETE FROM likes WHERE user=? AND channel=?", uid, ch).rowcount:
        run("INSERT INTO likes VALUES(?,?)", uid, ch)
    return web.json_response({
        "likes": one("SELECT COUNT(*) FROM likes WHERE channel=?", ch),
        "liked": len(q("SELECT 1 FROM likes WHERE user=? AND channel=?", uid, ch))})


CLICKS = {}  # (foydalanuvchi, kanal) -> oxirgi hisoblangan vaqt


async def click(request):
    try:
        body = await request.json()
        uid, ch = user_id(body["init"]), int(body["id"])
    except (ValueError, KeyError, TypeError):
        return web.Response(status=400)
    if not uid:
        return web.Response(status=400)
    now = time.time()
    if now - CLICKS.get((uid, ch), 0) >= 3600:  # bir odam bir kanalni soatiga 1 marta hisoblaydi
        if len(CLICKS) > 50000:
            CLICKS.clear()
        CLICKS[(uid, ch)] = now
        run("UPDATE channels SET clicks=clicks+1 WHERE id=?", ch)
    return web.Response()


async def api_suggest(request):
    b, u = await payload(request)
    if not u:
        return web.Response(status=400)
    return answer(*await new_suggestion(BOT, u.id, str(b.get("text", ""))))


async def api_promote(request):
    b, u = await payload(request)
    if not u:
        return web.Response(status=400)
    p = parse(str(b.get("link", "")))
    if not p:
        return answer(False, "Kanal havolasini to'g'ri yozing: https://t.me/kanal")
    if one("SELECT COUNT(*) FROM promos WHERE user=? AND created>?", u.id, int(time.time()) - 86400) >= 3:
        return answer(False, "Bugun 3 ta so'rov yubordingiz. Ertaga urinib ko'ring.")
    note = str(b.get("note", "")).strip()[:500]
    run("INSERT INTO promos(user,uname,link,note,created) VALUES(?,?,?,?,strftime('%s','now'))",
        u.id, u.username or "", p[1], note)
    who = f'<a href="tg://user?id={u.id}">{e(u.first_name or "Foydalanuvchi")}</a>' + \
          (f" (@{e(u.username)})" if u.username else "")
    await notify(BOT, f"⭐ <b>TEPAGA CHIQARISH SO'ROVI</b>\n\n🔗 {e(p[1])}\n📝 {e(note) or '—'}\n👤 {who}")
    return answer(True, "✅ So'rov yuborildi! Admin tez orada Telegram orqali bog'lanadi.")


async def api_report(request):
    b, u = await payload(request)
    if not u or not isinstance(b.get("reason"), str) or b["reason"] not in REASONS:
        return web.Response(status=400)
    try:
        ch = int(b["id"])
    except (KeyError, ValueError, TypeError):
        return web.Response(status=400)
    rows = q("SELECT * FROM channels WHERE id=?", ch)
    if not rows:
        return answer(False, "Kanal topilmadi.")
    if not run("INSERT OR IGNORE INTO reports(user,channel,reason,created) "
               "VALUES(?,?,?,strftime('%s','now'))", u.id, ch, b["reason"]).rowcount:
        return answer(False, "Bu kanal haqida allaqachon shikoyat yuborgansiz.")
    n = one("SELECT COUNT(*) FROM reports WHERE channel=? AND status='wait'", ch)
    await notify(BOT, f"🚩 <b>SHIKOYAT</b>\n\n📣 <b>{e(rows[0]['name'])}</b>\n🔗 {e(rows[0]['link'])}\n"
                      f"❗️ {REASONS[b['reason']]}\n📊 Shu kanalga jami: <b>{n}</b>",
                 kb([[("📣 Kanalni ochish", f"ch:{ch}")]]))
    return answer(True, "🚩 Rahmat! Shikoyatingiz adminga yuborildi.")


# ───────── Ilova ichidagi admin panel API ─────────

async def a_stats(bot, uid, b):
    now = int(time.time())

    def wait(t):
        return one(f"SELECT COUNT(*) FROM {t} WHERE status='wait'")
    return {"users": one("SELECT COUNT(*) FROM users"),
            "today": one("SELECT COUNT(*) FROM users WHERE joined>?", now - 86400),
            "week": one("SELECT COUNT(*) FROM users WHERE joined>?", now - 604800),
            "channels": one("SELECT COUNT(*) FROM channels"),
            "clicks": one("SELECT COALESCE(SUM(clicks),0) FROM channels"),
            "likes": one("SELECT COUNT(*) FROM likes"),
            "active": one("SELECT COUNT(*) FROM users WHERE active=1"),
            "sugs": wait("suggestions"), "reports": wait("reports"), "promos": wait("promos"),
            "top": [dict(r) for r in q("SELECT name, clicks FROM channels ORDER BY clicks DESC LIMIT 10")]}


async def a_add(bot, uid, b):
    cat = int(b["cat"])
    if not q("SELECT 1 FROM cats WHERE id=?", cat):
        return {"error": "Kategoriya topilmadi"}
    good, bad = [], []
    lines = list(filter(str.strip, str(b.get("text", "")).splitlines()))
    if len(lines) > MAX_ADD:
        bad.append(f"Faqat dastlabki {MAX_ADD} ta qator qayta ishlandi, qolganini alohida yuboring")
    for line in lines[:MAX_ADD]:
        p = parse(line)
        if not p:
            bad.append(f"{line[:60]} — havola topilmadi")
            continue
        ok, info = await add_channel(bot, cat, p)
        (good if ok else bad).append(info if ok else f"{p[0] or p[1]} — {info}")
    return {"good": good, "bad": bad}


async def a_set(bot, uid, b):
    ch, op = int(b["id"]), b.get("op")
    if op == "verify":
        run("UPDATE channels SET verified=1-verified WHERE id=?", ch)
    elif op == "pin":
        toggle_pin(ch)
    elif op == "delete":
        run("DELETE FROM channels WHERE id=?", ch)
    else:
        return {"error": "Noma'lum amal"}
    return {"ok": True}


async def a_sugs(bot, uid, b):
    return {"items": [dict(r) for r in q("SELECT * FROM suggestions WHERE status='wait' ORDER BY id LIMIT 30")]}


async def a_sug(bot, uid, b):
    sid, cat = int(b["sid"]), b.get("cat")
    if cat is not None and not q("SELECT 1 FROM cats WHERE id=?", int(cat)):
        return {"error": "Kategoriya topilmadi"}
    r = claim(sid, "no" if cat is None else "ok")
    if not r:
        return {"info": "Bu taklif allaqachon ko'rib chiqilgan"}
    if cat is None:
        await rejected(bot, r)
        return {"info": "❌ Rad etildi"}
    ok, info = await approve(bot, r, int(cat))
    return {"info": f"✅ Qo'shildi: {info}" if ok else f"ℹ️ {info}"}


async def a_reports(bot, uid, b):
    rows = q("""SELECT r.id, r.channel, r.reason, r.created, c.name, c.link FROM reports r
        JOIN channels c ON c.id = r.channel WHERE r.status='wait' ORDER BY r.id DESC LIMIT 50""")
    return {"items": [dict(r, reason=REASONS.get(r["reason"], r["reason"])) for r in rows]}


async def a_report_done(bot, uid, b):
    run("UPDATE reports SET status='done' WHERE id=?", int(b["id"]))
    return {"ok": True}


async def a_promos(bot, uid, b):
    return {"items": [dict(r) for r in q("SELECT * FROM promos WHERE status='wait' ORDER BY id DESC LIMIT 50")]}


async def a_promo_done(bot, uid, b):
    run("UPDATE promos SET status='done' WHERE id=?", int(b["id"]))
    return {"ok": True}


async def a_cast(bot, uid, b):
    text = str(b.get("text", "")).strip()[:4000]
    photo_url = str(b.get("photo_url", "")).strip()
    if not text and not photo_url:
        return {"error": "Matn yoki rasm havolasi kiriting"}

    async def job():
        if photo_url:
            sent = await send_all(lambda u: bot.send_photo(u, photo_url, caption=e(text) if text else None))
        else:
            sent = await send_all(lambda u: bot.send_message(u, e(text)))
        try:
            await bot.send_message(uid, f"✅ <b>Xabar yuborildi: {sent}</b>")
        except Exception:
            pass
    bg(job())
    return {"users": one("SELECT COUNT(*) FROM users WHERE active=1")}


async def a_backup(bot, uid, b):
    stamp = datetime.now(TZ).strftime("%Y-%m-%d_%H-%M")
    path = os.path.join(tempfile.gettempdir(), f"deskhub_{stamp}.db")
    dst = sqlite3.connect(path)
    try:
        db.backup(dst)
    finally:
        dst.close()
    try:
        await bot.send_document(uid, FSInputFile(path), caption=(
            f"💾 <b>Backup</b> · {stamp}\n"
            "<i>Tiklash: botni to'xtating, data.db o'rniga shu faylni qo'ying va qayta ishga tushiring.</i>"))
    finally:
        os.remove(path)
    return {"ok": True}


async def a_edit(bot, uid, b):
    ch, field = int(b["id"]), ("name" if b.get("field") == "name" else "about")
    val = str(b.get("value", "")).strip()[:200]
    if field == "name" and not val:
        return {"error": "Nom bo'sh bo'lmasin"}
    if not run(f"UPDATE channels SET {field}=? WHERE id=?", val, ch).rowcount:
        return {"error": "Kanal topilmadi"}
    return {"ok": True}


async def a_move(bot, uid, b):
    ch, cat = int(b["id"]), int(b["cat"])
    if not q("SELECT 1 FROM cats WHERE id=?", cat):
        return {"error": "Kategoriya topilmadi"}
    if not run("UPDATE channels SET cat=? WHERE id=?", cat, ch).rowcount:
        return {"error": "Kanal topilmadi"}
    return {"ok": True}


async def a_type(bot, uid, b):
    ch = int(b["id"])
    rows = q("SELECT type FROM channels WHERE id=?", ch)
    if not rows:
        return {"error": "Kanal topilmadi"}
    keys, new = list(TYPES), b.get("type")
    if not (isinstance(new, str) and new in TYPES):  # aytilmasa navbatdagisiga o'tadi
        cur = rows[0]["type"]
        new = keys[(keys.index(cur) + 1) % len(keys)] if cur in keys else "open"
    run("UPDATE channels SET type=? WHERE id=?", new, ch)
    return {"ok": True, "type": new}


async def a_cat_add(bot, uid, b):
    name = str(b.get("name", "")).strip()[:40]
    if not name:
        return {"error": "Nom bo'sh"}
    run("INSERT INTO cats(name,note) VALUES(?,?)", name, str(b.get("note", "")).strip()[:200])
    return {"ok": True}


async def a_cat_del(bot, uid, b):
    cat = int(b["id"])
    n = one("SELECT COUNT(*) FROM channels WHERE cat=?", cat)
    if not run("DELETE FROM cats WHERE id=?", cat).rowcount:
        return {"error": "Kategoriya topilmadi"}
    return {"ok": True, "deleted_channels": n}


ACTS = {"edit": a_edit, "move": a_move, "type": a_type, "cat_add": a_cat_add, "cat_del": a_cat_del,
        "stats": a_stats, "add": a_add, "set": a_set, "sugs": a_sugs, "sug": a_sug,
        "reports": a_reports, "report_done": a_report_done, "promos": a_promos,
        "promo_done": a_promo_done, "cast": a_cast, "backup": a_backup}


async def admin_api(request):
    b, u = await payload(request)
    if not u or u.id not in ADMINS:
        return web.Response(status=403)
    act = b.get("act")
    fn = ACTS.get(act) if isinstance(act, str) else None
    if not fn:
        return web.Response(status=400)
    try:
        return web.json_response(await fn(BOT, u.id, b))
    except Exception as x:
        print("admin_api:", b.get("act"), x)
        return web.json_response({"error": f"Xatolik: {x}"})


def make_bot():
    try:
        from aiogram.client.default import DefaultBotProperties
        return Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    except ImportError:  # eski aiogram versiyasi uchun
        return Bot(TOKEN, parse_mode="HTML")


async def main():
    global BOT
    BOT = make_bot()
    print("DB:", DB_PATH)
    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/api/data", data),
                    web.get("/api/calendar", calendar),
                    web.get("/api/photo/{name}", photo),
                    web.post("/api/click", click),
                    web.post("/api/like", like),
                    web.post("/api/suggest", api_suggest),
                    web.post("/api/promote", api_promote),
                    web.post("/api/report", api_report),
                    web.post("/api/admin", admin_api)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    dp = Dispatcher()
    dp.include_routers(public, admin)
    try:
        await BOT.set_my_commands([
            BotCommand(command="start", description="Ilovani ochish"),
            BotCommand(command="admin", description="Admin panel"),
            BotCommand(command="cancel", description="Amalni bekor qilish"),
        ])
        await BOT.set_chat_menu_button(menu_button=MenuButtonWebApp(text="📊 Ochish", web_app=WebAppInfo(url=URL)))
    except Exception as x:
        print("menu button:", x)
    bg(news_loop(BOT))
    await dp.start_polling(BOT)


if __name__ == "__main__":
    asyncio.run(main())
