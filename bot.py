import asyncio, html, os, re, sqlite3, time
from datetime import datetime, timedelta, timezone
from aiohttp import web, ClientSession, ClientTimeout
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, InlineKeyboardButton as Btn,
                           InlineKeyboardMarkup, MenuButtonWebApp, Message, WebAppInfo)
from aiogram.utils.web_app import safe_parse_webapp_init_data

load_dotenv()
TOKEN = os.environ["BOT_TOKEN"]
ADMINS = {int(x) for x in os.environ["ADMIN_IDS"].split(",")}
URL = os.environ["WEBAPP_URL"]
PORT = int(os.getenv("PORT", 8080))
BASE = os.path.dirname(os.path.abspath(__file__))
TZ = timezone(timedelta(hours=5))  # Toshkent vaqti
FEED = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
LINK = re.compile(r"(?:https?://)?t\.me/[\w+/-]+", re.I)
e = html.escape

DB_PATH = os.getenv("DB_PATH", os.path.join(BASE, "data.db"))
PHOTOS = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "photos")
os.makedirs(PHOTOS, exist_ok=True)
db = sqlite3.connect(DB_PATH)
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
for col in ("verified", "members", "checked"):
    if col not in cols("channels"):
        db.execute(f"ALTER TABLE channels ADD {col} INTEGER DEFAULT 0")
if "photo" not in cols("channels"):
    db.execute("ALTER TABLE channels ADD photo TEXT DEFAULT ''")
if "joined" not in cols("users"):
    db.execute("ALTER TABLE users ADD joined INTEGER DEFAULT 0")
db.executescript("""
CREATE TABLE IF NOT EXISTS likes(user INTEGER,
  channel INTEGER REFERENCES channels(id) ON DELETE CASCADE, PRIMARY KEY(user,channel));
CREATE TRIGGER IF NOT EXISTS stamp AFTER INSERT ON channels BEGIN
  UPDATE channels SET created=strftime('%s','now') WHERE id=NEW.id; END;
CREATE TABLE IF NOT EXISTS suggestions(id INTEGER PRIMARY KEY, user INTEGER,
  name TEXT, link TEXT, about TEXT, created INTEGER, status TEXT DEFAULT 'wait');
CREATE TABLE IF NOT EXISTS sent(key TEXT PRIMARY KEY);
""")
db.commit()

TYPES = {"open": "🌐 Ochiq", "private": "🔒 Yopiq", "request": "📩 Zayafka"}


def run(sql, *args):
    cur = db.execute(sql, args)
    db.commit()
    return cur


def q(sql, *args):
    return db.execute(sql, args).fetchall()


def one(sql, *args):
    return q(sql, *args)[0][0]


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [Btn(text=t, callback_data=d) for t, d in row] for row in rows])


def parse(line):
    """Havolani o'zi topadi: undan oldingisi nom, keyingisi tavsif."""
    m = LINK.search(line)
    if not m:
        return None
    name = line[:m.start()].strip(" |-–")
    about = line[m.end():].strip(" |-–")
    link = m.group(0)
    if not link.lower().startswith("http"):
        link = "https://" + link
    return name[:60], link, about[:200]


def kind_of(link):
    return "private" if re.search(r"t\.me/(\+|joinchat/)", link, re.I) else "open"


def username_of(link):
    m = re.search(r"t\.me/([A-Za-z]\w{3,})", link)
    return "@" + m.group(1) if m and kind_of(link) == "open" else None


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


async def add_channel(bot, cat, p):
    """Qo'shadi va natijani qaytaradi: (True, nom) yoki (False, sabab)."""
    name, link, about = p
    if q("SELECT 1 FROM channels WHERE link=?", link):
        return False, "allaqachon bor"
    kind = kind_of(link)
    if kind == "private" and not name:
        return False, "yopiq kanal — havoladan oldin nomini yozing"
    cid = run("INSERT INTO channels(cat,name,link,about,type) VALUES(?,?,?,?,?)",
              cat, name, link, about, kind).lastrowid
    await enrich(bot, cid)
    return True, q("SELECT name FROM channels WHERE id=?", cid)[0]["name"]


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
    suggest = State()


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
            f"💡 Kutilayotgan takliflar: <b>{one('SELECT COUNT(*) FROM suggestions WHERE status=?', 'wait')}</b>")


async def send_all(send):
    sent = 0
    for r in q("SELECT id FROM users"):
        try:
            try:
                await send(r["id"])
            except TelegramRetryAfter as x:
                await asyncio.sleep(x.retry_after)
                await send(r["id"])
            sent += 1
        except Exception:
            pass  # botni bloklaganlar
        await asyncio.sleep(0.05)
    return sent


# ───────── Foydalanuvchi qismi ─────────

@public.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    run("INSERT OR IGNORE INTO users(id,joined) VALUES(?,strftime('%s','now'))", m.from_user.id)
    await m.answer(
        f"👋 Salom, <b>{e(m.from_user.first_name or '')}</b>!\n\n"
        f"📊 <b>DESK HUB</b> — {one('SELECT COUNT(*) FROM channels')} ta trading kanal bir joyda.\n\n"
        "🔹 Kategoriyalar bo'yicha saralangan kanallar\n"
        "🔹 📅 Forex iqtisodiy kalendari\n"
        "🔹 ⚠️ Muhim yangiliklardan 30 daqiqa oldin ogohlantirish\n\n"
        "<i>Boshlash uchun pastdagi tugmani bosing</i> 👇",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [Btn(text="📊 Kanallarni ochish", web_app=WebAppInfo(url=URL))],
            [Btn(text="💡 Kanal taklif qilish", callback_data="suggest")]]))


@public.callback_query(F.data == "suggest")
async def suggest(c: CallbackQuery, state: FSMContext):
    day = int(time.time()) - 86400
    if one("SELECT COUNT(*) FROM suggestions WHERE user=? AND created>?", c.from_user.id, day) >= 3:
        return await c.answer("Bugun 3 ta taklif yubordingiz. Ertaga urinib ko'ring 🙂", show_alert=True)
    await state.set_state(S.suggest)
    await c.message.answer(
        "💡 <b>KANAL TAKLIF QILISH</b>\n\nShu formatda yuboring:\n"
        "<code>https://t.me/kanal</code>\n\n<i>Yopiq kanal bo'lsa, havoladan oldin nomini yozing. Bekor qilish: /start</i>")
    await c.answer()


def sug_text(r):
    return (f"💡 <b>YANGI TAKLIF</b>\n\n📛 <b>{e(r['name']) or '—'}</b>\n🔗 {e(r['link'])}\n"
            f"📝 {e(r['about']) or '—'}\n"
            f'👤 <a href="tg://user?id={r["user"]}">Taklif qilgan foydalanuvchi</a>')


def sug_kb(sid):
    return kb([[("✅ Qo'shish", f"sgok:{sid}"), ("❌ Rad etish", f"sgno:{sid}")]])


@public.message(S.suggest, F.text, ~F.text.startswith("/"))
async def got_suggest(m: Message, state: FSMContext):
    p = parse(m.text.strip().splitlines()[0])
    if not p:
        return await m.answer("❌ Havola topilmadi. Namuna:\n<code>https://t.me/kanal</code>")
    if kind_of(p[1]) == "private" and not p[0]:
        return await m.answer("🔒 Yopiq kanal uchun nomini ham yozing:\n<code>Nomi https://t.me/+AbCdEf</code>")
    await state.clear()
    if q("SELECT 1 FROM channels WHERE link=?", p[1]):
        return await m.answer("ℹ️ Bu kanal botda allaqachon bor.")
    sid = run("INSERT INTO suggestions(user,name,link,about,created) "
              "VALUES(?,?,?,?,strftime('%s','now'))", m.from_user.id, *p).lastrowid
    await m.answer("✅ <b>Rahmat!</b> Taklifingiz adminga yuborildi. Natijasini shu yerda bilasiz.")
    r = q("SELECT * FROM suggestions WHERE id=?", sid)[0]
    for a in ADMINS:
        try:
            await m.bot.send_message(a, sug_text(r), reply_markup=sug_kb(sid))
        except Exception:
            pass


# ───────── Admin qismi ─────────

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
    text = f"<b>Qo'shildi: {len(good)}</b>\n" + "\n".join(good)
    if bad:
        text += "\n\n<b>Qo'shilmadi:</b>\n" + "\n".join(bad)
    text = text[:3800]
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
    rows = q("SELECT * FROM channels WHERE cat=? LIMIT 11 OFFSET ?", cat, page * 10)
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
    moves = [[(f"↪️ {x['name']}", f"mv:{r['id']}:{x['id']}")]
             for x in q("SELECT * FROM cats WHERE id!=?", r["cat"])]
    await c.message.edit_text(
        f"📣 <b>{e(r['name'])}</b>\n🔗 {e(r['link'])}\n{TYPES.get(r['type'], '')}\n"
        f"📝 {e(r['about']) if r['about'] else '<i>tavsif yo‘q</i>'}\n"
        f"👥 Obunachilar: <b>{r['members'] or '—'}</b>\n"
        f"👆 Bosishlar: <b>{r['clicks']}</b>\n"
        f"{'✅ Tekshirilgan' if r['verified'] else '☑️ Tekshirilmagan'}",
        reply_markup=kb([[("✏️ Nomi", f"ed:{r['id']}:name"), ("✏️ Tavsif", f"ed:{r['id']}:about")],
                         [("☑️ Belgini olish" if r["verified"] else "✅ Tekshirilgan qilish", f"vf:{r['id']}"),
                          ("🔄 Turini almashtirish", f"ty:{r['id']}")]]
                        + moves + [[("🗑 O'chirish", f"askdel:{r['id']}")],
                                   [("⬅️ Orqaga", f"ls:{r['cat']}:0")]]))
    await c.answer()


@admin.callback_query(F.data.startswith("vf:"))
async def verify(c: CallbackQuery):
    ch = c.data.split(":")[1]
    run("UPDATE channels SET verified=1-verified WHERE id=?", ch)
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


def waiting(sid):
    rows = q("SELECT * FROM suggestions WHERE id=? AND status='wait'", sid)
    return rows[0] if rows else None


@admin.callback_query(F.data.startswith("sgok:"))
async def sug_ok(c: CallbackQuery):
    sid = c.data.split(":")[1]
    if not waiting(sid):
        return await c.answer("Bu taklif allaqachon ko'rib chiqilgan", show_alert=True)
    await c.message.edit_reply_markup(reply_markup=kb(
        [[(r["name"], f"sgc:{sid}:{r['id']}")] for r in q("SELECT * FROM cats")]))
    await c.answer("Kategoriyani tanlang")


@admin.callback_query(F.data.startswith("sgc:"))
async def sug_cat(c: CallbackQuery):
    _, sid, cat = c.data.split(":")
    r = waiting(sid)
    if not r:
        return await c.answer("Bu taklif allaqachon ko'rib chiqilgan", show_alert=True)
    await c.answer("⏳ Qo'shilmoqda...")
    ok, info = await add_channel(c.bot, int(cat), (r["name"], r["link"], r["about"]))
    run("UPDATE suggestions SET status='ok' WHERE id=?", sid)
    await c.message.edit_text(sug_text(r) + (f"\n\n✅ <b>Qo'shildi:</b> {e(info)}" if ok else f"\n\nℹ️ {info}"))
    try:
        await c.bot.send_message(r["user"], f"🎉 Siz taklif qilgan <b>{e(info if ok else r['name'] or r['link'])}</b> kanali botga qo'shildi!")
    except Exception:
        pass


@admin.callback_query(F.data.startswith("sgno:"))
async def sug_no(c: CallbackQuery):
    sid = c.data.split(":")[1]
    r = waiting(sid)
    if not r:
        return await c.answer("Bu taklif allaqachon ko'rib chiqilgan", show_alert=True)
    run("UPDATE suggestions SET status='no' WHERE id=?", sid)
    await c.message.edit_text(sug_text(r) + "\n\n❌ <b>Rad etildi</b>")
    try:
        await c.bot.send_message(r["user"], f"😔 Afsuski, <b>{e(r['name'] or r['link'])}</b> kanali qo'shilmadi.")
    except Exception:
        pass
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
    await m.answer(f"👆 Shu xabar <b>{one('SELECT COUNT(*) FROM users')}</b> ta foydalanuvchiga yuboriladi. "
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
            for a in ADMINS:
                try:
                    await bot.send_message(a, "⚠️ <b>Forex kalendar yangilanmadi.</b> Manba ishlamayapti, "
                                              "bot o'zi qayta urinib ko'radi.")
                except Exception:
                    pass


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
                asyncio.create_task(send_all(lambda uid: bot.send_message(uid, text)))
            local = datetime.now(TZ)
            if CAL and local.hour == 8 and local.weekday() < 5 and once(f"d:{local.date()}"):
                today = [ev for ev in CAL if ev["imp"] == "High"
                         and datetime.fromtimestamp(ev["t"], TZ).date() == local.date()]
                if today:
                    text = (f"📅 <b>BUGUNGI MUHIM YANGILIKLAR</b> ({len(today)} ta)\n\n"
                            + "\n".join(ev_line(ev) for ev in today)
                            + "\n\n<i>Har biridan 30 daqiqa oldin eslatamiz. To'liq kalendar ilovada.</i>")
                    asyncio.create_task(send_all(lambda uid: bot.send_message(uid, text)))
        except Exception as x:
            print("news_loop:", x)
        await asyncio.sleep(60)


# ───────── Web-ilova API ─────────

async def index(_):
    return web.FileResponse(os.path.join(BASE, "index.html"))


def user_id(init):
    try:
        return safe_parse_webapp_init_data(TOKEN, init).user.id
    except (ValueError, AttributeError):
        return None


async def data(request):
    uid = user_id(request.headers.get("X-Init", ""))
    rows = q("""SELECT c.id, c.cat, c.name, c.link, c.about, c.type, c.verified, c.members, c.photo,
        c.created > strftime('%s','now') - 259200 AS fresh,
        COUNT(l.user) AS likes, COALESCE(MAX(l.user = ?), 0) AS liked
        FROM channels c LEFT JOIN likes l ON l.channel = c.id GROUP BY c.id""", uid)
    return web.json_response({"cats": [dict(r) for r in q("SELECT * FROM cats")],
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


async def click(request):
    try:
        body = await request.json()
        safe_parse_webapp_init_data(TOKEN, body["init"])
        run("UPDATE channels SET clicks=clicks+1 WHERE id=?", int(body["id"]))
    except (ValueError, KeyError, TypeError):
        return web.Response(status=400)
    return web.Response()


def make_bot():
    try:
        from aiogram.client.default import DefaultBotProperties
        return Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    except ImportError:  # eski aiogram versiyasi uchun
        return Bot(TOKEN, parse_mode="HTML")


async def main():
    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/api/data", data),
                    web.get("/api/calendar", calendar),
                    web.get("/api/photo/{name}", photo),
                    web.post("/api/click", click),
                    web.post("/api/like", like)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    bot = make_bot()
    dp = Dispatcher()
    dp.include_routers(public, admin)
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="📊 Ochish", web_app=WebAppInfo(url=URL)))
    except Exception:
        pass
    asyncio.create_task(news_loop(bot))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
