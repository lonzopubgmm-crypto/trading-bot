import asyncio, html, os, sqlite3
from aiohttp import web
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, InlineKeyboardButton as Btn,
                           InlineKeyboardMarkup, Message, WebAppInfo)
from aiogram.utils.web_app import safe_parse_webapp_init_data

load_dotenv()
TOKEN = os.environ["BOT_TOKEN"]
ADMINS = {int(x) for x in os.environ["ADMIN_IDS"].split(",")}
URL = os.environ["WEBAPP_URL"]
PORT = int(os.getenv("PORT", 8080))
BASE = os.path.dirname(os.path.abspath(__file__))

db = sqlite3.connect(os.getenv("DB_PATH", os.path.join(BASE, "data.db")))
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

if "created" not in [r["name"] for r in db.execute("PRAGMA table_info(channels)")]:
    db.execute("ALTER TABLE channels ADD created INTEGER DEFAULT 0")
db.executescript("""
CREATE TABLE IF NOT EXISTS likes(user INTEGER,
  channel INTEGER REFERENCES channels(id) ON DELETE CASCADE, PRIMARY KEY(user,channel));
CREATE TRIGGER IF NOT EXISTS stamp AFTER INSERT ON channels BEGIN
  UPDATE channels SET created=strftime('%s','now') WHERE id=NEW.id; END;
""")

TYPES = {"open": "🌐 Ochiq", "private": "🔒 Private", "request": "📩 Zayafka"}


def run(sql, *args):
    cur = db.execute(sql, args)
    db.commit()
    return cur


def q(sql, *args):
    return db.execute(sql, args).fetchall()


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [Btn(text=t, callback_data=d) for t, d in row] for row in rows])


class S(StatesGroup):
    links = State()
    category = State()
    broadcast = State()


public, admin = Router(), Router()
admin.message.filter(F.from_user.id.in_(ADMINS))
admin.callback_query.filter(F.from_user.id.in_(ADMINS))

MENU = kb([
    [("➕ Kanal qo'shish", "add")],
    [("📋 Kanallar", "list"), ("🗂 Kategoriyalar", "cats")],
    [("📊 Statistika", "stats"), ("📢 Xabar yuborish", "cast")]])


@public.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    run("INSERT OR IGNORE INTO users VALUES(?)", m.from_user.id)
    await m.answer("Trading kanallar ro'yxati 👇", reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[Btn(text="📊 Kanallarni ochish", web_app=WebAppInfo(url=URL))]]))


@admin.message(Command("admin", "cancel"))
async def panel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("⚙️ Admin panel", reply_markup=MENU)


@admin.callback_query(F.data == "add")
async def add(c: CallbackQuery):
    await c.message.answer("Qaysi kategoriyaga?", reply_markup=kb(
        [[(r["name"], f"cat:{r['id']}")] for r in q("SELECT * FROM cats")]))
    await c.answer()


@admin.callback_query(F.data.startswith("cat:"))
async def pick_cat(c: CallbackQuery):
    cat = c.data.split(":")[1]
    await c.message.edit_text("Kanal turi?", reply_markup=kb(
        [[(v, f"type:{cat}:{k}")] for k, v in TYPES.items()]))
    await c.answer()


@admin.callback_query(F.data.startswith("type:"))
async def pick_type(c: CallbackQuery, state: FSMContext):
    _, cat, kind = c.data.split(":")
    await state.set_state(S.links)
    await state.update_data(cat=int(cat), kind=kind)
    await c.message.edit_text(
        "Kanallarni yuboring, har biri alohida qatorda:\n\n"
        "Nomi | https://t.me/havola | qisqa tavsif\n\n"
        "Tavsif shart emas. Tugatgach /cancel bosing.")
    await c.answer()


@admin.message(S.links, F.text)
async def save_links(m: Message, state: FSMContext):
    data, ok, bad = await state.get_data(), 0, []
    for line in filter(str.strip, m.text.splitlines()):
        p = [x.strip() for x in line.split("|", 2)]
        if len(p) < 2 or not p[0] or not p[1].startswith("https://t.me/"):
            bad.append(line)
            continue
        run("INSERT INTO channels(cat,name,link,about,type) VALUES(?,?,?,?,?)",
            data["cat"], p[0], p[1], p[2] if len(p) > 2 else "", data["kind"])
        ok += 1
    text = f"✅ Qo'shildi: {ok}"
    if bad:
        text += "\n❌ Format xato:\n" + "\n".join(bad)[:3000]
    await m.answer(text + "\n\nYana yuboring yoki /cancel")


@admin.callback_query(F.data == "list")
async def list_cats(c: CallbackQuery):
    await c.message.answer("Kategoriyani tanlang", reply_markup=kb(
        [[(r["name"], f"ls:{r['id']}:0")] for r in q("SELECT * FROM cats")]))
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
    await c.message.edit_text("Kanalni tanlang" if rows else "Bu yerda kanal yo'q",
                              reply_markup=kb(buttons))
    await c.answer()


@admin.callback_query(F.data.startswith("ch:"))
async def channel(c: CallbackQuery):
    rows = q("SELECT * FROM channels WHERE id=?", c.data.split(":")[1])
    if not rows:
        return await c.answer("Topilmadi")
    r = rows[0]
    moves = [[(f"↪️ {x['name']}", f"mv:{r['id']}:{x['id']}")]
             for x in q("SELECT * FROM cats WHERE id!=?", r["cat"])]
    await c.message.edit_text(
        f"{html.escape(r['name'])}\n{html.escape(r['link'])}\n{TYPES[r['type']]}",
        reply_markup=kb(moves + [[("🗑 O'chirish", f"del:{r['id']}")]]))
    await c.answer()


@admin.callback_query(F.data.startswith("mv:"))
async def move(c: CallbackQuery):
    _, ch, cat = c.data.split(":")
    run("UPDATE channels SET cat=? WHERE id=?", cat, ch)
    await c.message.edit_text("✅ Ko'chirildi")
    await c.answer()


@admin.callback_query(F.data.startswith("del:"))
async def delete(c: CallbackQuery):
    run("DELETE FROM channels WHERE id=?", c.data.split(":")[1])
    await c.message.edit_text("🗑 O'chirildi")
    await c.answer()


@admin.callback_query(F.data == "cats")
async def cats(c: CallbackQuery):
    rows = [[(f"🗑 {r['name']}", f"askcat:{r['id']}")] for r in q("SELECT * FROM cats")]
    await c.message.answer("Kategoriyalar (o'chirish uchun bosing)",
                           reply_markup=kb(rows + [[("➕ Yangi kategoriya", "newcat")]]))
    await c.answer()


@admin.callback_query(F.data.startswith("askcat:"))
async def ask_cat(c: CallbackQuery):
    cat = c.data.split(":")[1]
    await c.message.edit_text("Kategoriya ichidagi kanallar ham o'chadi. Aniqmi?",
                              reply_markup=kb([[("Ha, o'chir", f"delcat:{cat}")]]))
    await c.answer()


@admin.callback_query(F.data.startswith("delcat:"))
async def del_cat(c: CallbackQuery):
    run("DELETE FROM cats WHERE id=?", c.data.split(":")[1])
    await c.message.edit_text("🗑 O'chirildi")
    await c.answer()


@admin.callback_query(F.data == "newcat")
async def new_cat(c: CallbackQuery, state: FSMContext):
    await state.set_state(S.category)
    await c.message.answer("Yuboring: Nomi | izoh")
    await c.answer()


@admin.message(S.category, F.text)
async def save_cat(m: Message, state: FSMContext):
    name, _, note = m.text.partition("|")
    run("INSERT INTO cats(name,note) VALUES(?,?)", name.strip()[:40], note.strip())
    await state.clear()
    await m.answer("✅ Kategoriya qo'shildi", reply_markup=MENU)


@admin.callback_query(F.data == "stats")
async def stats(c: CallbackQuery):
    users = q("SELECT COUNT(*) FROM users")[0][0]
    total = q("SELECT COUNT(*) FROM channels")[0][0]
    top = q("SELECT name,clicks FROM channels ORDER BY clicks DESC LIMIT 10")
    lines = "\n".join(f"{html.escape(r['name'])}: {r['clicks']}" for r in top)
    await c.message.answer(f"👥 Foydalanuvchi: {users}\n📣 Kanal: {total}\n\n"
                           f"Eng ko'p bosilgan:\n{lines}")
    await c.answer()


@admin.callback_query(F.data == "cast")
async def cast(c: CallbackQuery, state: FSMContext):
    await state.set_state(S.broadcast)
    await c.message.answer("Hammaga yuboriladigan xabarni jo'nating. Bekor qilish: /cancel")
    await c.answer()


@admin.message(S.broadcast)
async def broadcast(m: Message, state: FSMContext):
    await state.clear()
    sent = 0
    for r in q("SELECT id FROM users"):
        try:
            try:
                await m.copy_to(r["id"])
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
                await m.copy_to(r["id"])
            sent += 1
        except Exception:
            pass  # botni bloklaganlar
        await asyncio.sleep(0.05)
    await m.answer(f"✅ Yuborildi: {sent}")


async def index(_):
    return web.FileResponse(os.path.join(BASE, "index.html"))


def user_id(init):
    try:
        return safe_parse_webapp_init_data(TOKEN, init).user.id
    except (ValueError, AttributeError):
        return None


async def data(request):
    uid = user_id(request.headers.get("X-Init", ""))
    rows = q("""SELECT c.id, c.cat, c.name, c.link, c.about, c.type,
        c.created > strftime('%s','now') - 259200 AS fresh,
        COUNT(l.user) AS likes, COALESCE(MAX(l.user = ?), 0) AS liked
        FROM channels c LEFT JOIN likes l ON l.channel = c.id GROUP BY c.id""", uid)
    return web.json_response({"cats": [dict(r) for r in q("SELECT * FROM cats")],
                              "channels": [dict(r) for r in rows]})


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
        "likes": q("SELECT COUNT(*) FROM likes WHERE channel=?", ch)[0][0],
        "liked": len(q("SELECT 1 FROM likes WHERE user=? AND channel=?", uid, ch))})


async def click(request):
    try:
        body = await request.json()
        safe_parse_webapp_init_data(TOKEN, body["init"])
        run("UPDATE channels SET clicks=clicks+1 WHERE id=?", int(body["id"]))
    except (ValueError, KeyError, TypeError):
        return web.Response(status=400)
    return web.Response()


async def main():
    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/api/data", data),
                    web.post("/api/click", click),
                    web.post("/api/like", like)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    bot = Bot(TOKEN)
    dp = Dispatcher()
    dp.include_routers(public, admin)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
