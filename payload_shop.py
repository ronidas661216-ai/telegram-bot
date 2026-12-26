# Combined Payload Shop Bot


# ===== apk_catalog.py =====
from pathlib import Path

MAX_SIZE = 50 * 1024 * 1024
UPLOAD_DIR = Path("apk_catalog")
UPLOAD_DIR.mkdir(exist_ok=True)

def validate_apk(filename, size):
    if not filename or not filename.lower().endswith(".apk"):
        return False, "Only .apk files allowed"

    if size <= 0 or size > MAX_SIZE:
        return False, "APK must be under 50 MB"

    return True, "APK accepted"


# ===== main.py =====
import asyncio, os, sqlite3, hmac, hashlib, json, logging, random, string, time, threading
from io import BytesIO
from urllib.parse import quote
from http.server import BaseHTTPRequestHandler, HTTPServer

import qrcode, qrcode.image.pure, httpx
from dotenv import load_dotenv
from telegram import (Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup,
                      KeyboardButton, LabeledPrice, InputFile)
from telegram.ext import (Application, CommandHandler, MessageHandler, CallbackQueryHandler,
                          PreCheckoutQueryHandler, ContextTypes, filters)

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

TOKEN       = os.getenv("BOT_TOKEN")
ADMIN_ID    = int(os.getenv("ADMIN_ID", "0"))
ADMINS      = {ADMIN_ID} | {int(x) for x in os.getenv("EXTRA_ADMINS", "").split(",") if x.strip()}
BOT_NAME    = os.getenv("BOT_NAME", "Store")
SUPPORT     = os.getenv("SUPPORT", "@support")
CHANNEL_ID  = os.getenv("CHANNEL_ID", "")
CHANNEL_URL = os.getenv("CHANNEL_URL", "")
UPI_ID      = os.getenv("UPI_ID", "")
UPI_NAME    = os.getenv("UPI_NAME", BOT_NAME)
RZP_ID      = os.getenv("RAZORPAY_KEY_ID", "")
RZP_SECRET  = os.getenv("RAZORPAY_KEY_SECRET", "")
RZP_HOOK    = os.getenv("RAZORPAY_WEBHOOK_SECRET", "")
STAR_RATE   = float(os.getenv("STAR_RATE", "1.75"))
REF_BONUS   = int(os.getenv("REF_BONUS", "20"))
PAY_WINDOW  = int(os.getenv("PAY_WINDOW", "15"))
PORT        = int(os.getenv("PORT", "8080"))
DB          = os.getenv("DB_PATH", "data.db")

LOOP = None
BOT_USERNAME = ""
APPLICATION = None

con = sqlite3.connect(DB, check_same_thread=False)
con.row_factory = sqlite3.Row
LOCK = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(uid INTEGER PRIMARY KEY, uname TEXT, name TEXT,
  joined INTEGER, banned INTEGER DEFAULT 0, ref_by INTEGER, ref_count INTEGER DEFAULT 0,
  balance INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT,
  price INTEGER, descr TEXT, file_id TEXT, stock INTEGER DEFAULT -1, sold INTEGER DEFAULT 0,
  active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, uid INTEGER, pid INTEGER, amount INTEGER,
  method TEXT, status TEXT DEFAULT 'pending', created INTEGER, license TEXT, coupon TEXT, utr TEXT);
CREATE TABLE IF NOT EXISTS coupons(code TEXT PRIMARY KEY, percent INTEGER,
  max_uses INTEGER DEFAULT 0, used INTEGER DEFAULT 0, active INTEGER DEFAULT 1);
"""

def q(sql, args=(), one=False):
    with LOCK:
        cur = con.execute(sql, args)
        rows = cur.fetchall()
        con.commit()
    return (rows[0] if rows else None) if one else rows

def oid():
    return "ORD" + format(int(time.time()), "x").upper() + "".join(random.choices(string.digits, k=4))

def lic():
    a = string.ascii_uppercase + string.digits
    return "-".join("".join(random.choices(a, k=4)) for _ in range(3))

def ensure_user(u, ref=None):
    row = q("SELECT uid FROM users WHERE uid=?", (u.id,), one=True)
    if row:
        q("UPDATE users SET uname=?, name=? WHERE uid=?", (u.username, u.first_name, u.id))
        return
    q("INSERT INTO users(uid,uname,name,joined,ref_by) VALUES(?,?,?,?,?)",
      (u.id, u.username, u.first_name, int(time.time()), ref))
    if ref and ref != u.id and q("SELECT uid FROM users WHERE uid=?", (ref,), one=True):
        q("UPDATE users SET ref_count=ref_count+1, balance=balance+? WHERE uid=?", (REF_BONUS, ref))

def is_banned(uid):
    r = q("SELECT banned FROM users WHERE uid=?", (uid,), one=True)
    return bool(r and r["banned"])

async def joined(context, uid):
    if not CHANNEL_ID:
        return True
    try:
        m = await context.bot.get_chat_member(CHANNEL_ID, uid)
        return m.status not in ("left", "kicked")
    except Exception:
        return True

def main_menu(uid):
    kb = [[KeyboardButton("🛒 Products")], [KeyboardButton("👤 Profile"), KeyboardButton("📦 Orders")],
          [KeyboardButton("🎟 Coupon"), KeyboardButton("ℹ️ Support")]]
    if uid in ADMINS:
        kb.append([KeyboardButton("⚙️ Admin Panel")])
    return ReplyKeyboardMarkup(kb, resize_keyboard=True)

async def guard(update, context):
    uid = update.effective_user.id
    msg = update.effective_message
    if is_banned(uid):
        await msg.reply_text("🚫 Aapko ban kiya gaya hai. Support se contact karo.")
        return False
    if not await joined(context, uid):
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("📢 Join Channel", url=CHANNEL_URL or f"https://t.me/{CHANNEL_ID.lstrip('@')}"),
            InlineKeyboardButton("✅ Joined", callback_data="recheck")]])
        await msg.reply_text("⚠️ Pehle channel join karo, phir 'Joined' dabao.", reply_markup=kb)
        return False
    return True

def cancel_job(context, order):
    if context.job_queue:
        for j in context.job_queue.get_jobs_by_name(f"t:{order}"):
            j.schedule_removal()

async def start(update, context):
    context.user_data.clear()
    msg, u = update.effective_message, update.effective_user
    ref = None
    if context.args and context.args[0].isdigit():
        ref = int(context.args[0])
    ensure_user(u, ref)
    if not await guard(update, context):
        return
    await msg.reply_text(
        f"<b>👋 {BOT_NAME} me swagat hai!</b>\n\n"
        "Yahan premium tools, apps aur payloads milte hain — instant delivery, lifetime license.\n\n"
        "Neeche menu se product choose karo.", parse_mode="HTML", reply_markup=main_menu(u.id))

async def cb_recheck(update, context):
    qq = update.callback_query
    if await joined(context, qq.from_user.id):
        await qq.message.delete()
        await qq.message.reply_text("✅ Verified! Menu se continue karo.", reply_markup=main_menu(qq.from_user.id))
    else:
        await qq.answer("❌ Abhi join nahi kiya.", show_alert=True)

async def cmd_id(update, context):
    await update.message.reply_text(f"Your ID: <code>{update.effective_user.id}</code>", parse_mode="HTML")

async def products(update, context):
    if not await guard(update, context):
        return
    rows = q("SELECT * FROM products WHERE active=1 ORDER BY id DESC")
    if not rows:
        return await update.message.reply_text("📭 Abhi koi product nahi hai.")
    kb = []
    for r in rows:
        tag = "♾" if r["stock"] == -1 else ("✅" if r["stock"] > 0 else "❌")
        kb.append([InlineKeyboardButton(f"{tag} {r['name']} — ₹{r['price']}", callback_data=f"p:{r['id']}")])
    await update.message.reply_text("<b>🛒 Available Products</b>\nEk product par tap karo:",
                                    parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))

async def product_view(update, context):
    qq = update.callback_query
    await qq.answer()
    p = q("SELECT * FROM products WHERE id=?", (int(qq.data[2:]),), one=True)
    if not p or not p["active"]:
        return await qq.answer("Unavailable", show_alert=True)
    stock = "♾ Unlimited" if p["stock"] == -1 else (f"{p['stock']} left" if p["stock"] > 0 else "Out of stock")
    txt = (f"<b>{p['name']}</b>\n\n{p['descr'] or '—'}\n\n💰 Price: <b>₹{p['price']}</b>\n"
           f"📦 Stock: {stock}\n🛡 Lifetime license included")
    kb = []
    if p["stock"] != 0:
        kb.append([InlineKeyboardButton("💳 Buy Now", callback_data=f"buy:{p['id']}")])
    kb.append([InlineKeyboardButton("🎟 Apply Coupon", callback_data=f"cp:{p['id']}")])
    kb.append([InlineKeyboardButton("🔙 Back", callback_data="back_prod")])
    await qq.message.edit_text(txt, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))

async def back_prod(update, context):
    qq = update.callback_query
    await qq.answer()
    rows = q("SELECT * FROM products WHERE active=1 ORDER BY id DESC")
    kb = [[InlineKeyboardButton(f"{r['name']} — ₹{r['price']}", callback_data=f"p:{r['id']}")] for r in rows]
    if not kb:
        kb = [[InlineKeyboardButton("—", callback_data="noop")]]
    await qq.message.edit_text("<b>🛒 Products</b>", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))

async def coupon_start(update, context):
    qq = update.callback_query
    await qq.answer()
    context.user_data["st"] = "coupon"
    context.user_data["pid"] = int(qq.data[3:])
    await qq.message.reply_text("🎟 Coupon code bhejo:")

async def buy(update, context):
    qq = update.callback_query
    await qq.answer()
    parts = qq.data.split(":")
    pid = int(parts[1])
    code = parts[2] if len(parts) > 2 else None
    p = q("SELECT * FROM products WHERE id=?", (pid,), one=True)
    if not p or p["stock"] == 0:
        return await qq.answer("Out of stock", show_alert=True)
    price = p["price"]
    if code:
        c = q("SELECT * FROM coupons WHERE code=? AND active=1", (code,), one=True)
        if c:
            price = max(1, price - price * c["percent"] // 100)
    order = oid()
    q("INSERT INTO orders(id,uid,pid,amount,created,coupon) VALUES(?,?,?,?,?,?)",
      (order, qq.from_user.id, pid, price, int(time.time()), code))
    u = q("SELECT balance FROM users WHERE uid=?", (qq.from_user.id,), one=True)
    bal = u["balance"] if u else 0
    kb = []
    if bal >= price:
        kb.append([InlineKeyboardButton(f"💰 Pay from Balance (₹{bal})", callback_data=f"paybal:{order}")])
    if UPI_ID:
        kb.append([InlineKeyboardButton("📱 UPI / QR (auto)", callback_data=f"upi:{order}")])
    if RZP_ID:
        kb.append([InlineKeyboardButton("💳 Card / NetBanking", callback_data=f"rzp:{order}")])
    kb.append([InlineKeyboardButton("⭐ Telegram Stars", callback_data=f"star:{order}")])
    kb.append([InlineKeyboardButton("❌ Cancel", callback_data=f"cancel:{order}")])
    context.user_data.pop("st", None)
    await qq.message.edit_text(
        f"🧾 <b>Order:</b> <code>{order}</code>\n📦 {p['name']}\n💰 Amount: <b>₹{price}</b>\n\n"
        "Payment method choose karo:", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))

async def cancel(update, context):
    qq = update.callback_query
    await qq.answer()
    o = qq.data.split(":")[1]
    cancel_job(context, o)
    q("UPDATE orders SET status='cancelled' WHERE id=?", (o,))
    await qq.message.edit_text("❌ Order cancel ho gaya.")

async def pay_balance(update, context):
    qq = update.callback_query
    o = q("SELECT * FROM orders WHERE id=?", (qq.data.split(":")[1],), one=True)
    u = q("SELECT balance FROM users WHERE uid=?", (qq.from_user.id,), one=True)
    if u["balance"] < o["amount"]:
        return await qq.answer("Balance kam hai", show_alert=True)
    await qq.answer()
    q("UPDATE users SET balance=balance-? WHERE uid=?", (o["amount"], qq.from_user.id))
    q("UPDATE orders SET status='paid', method='balance' WHERE id=?", (o["id"],))
    cancel_job(context, o["id"])
    await qq.message.edit_text("✅ Payment ho gaya. Delivery ho rahi hai...")
    await deliver(context, o["id"])

async def pay_upi(update, context):
    qq = update.callback_query
    await qq.answer()
    o = q("SELECT * FROM orders WHERE id=?", (qq.data.split(":")[1],), one=True)
    link = f"upi://pay?pa={UPI_ID}&pn={quote(UPI_NAME)}&am={o['amount']}&cu=INR&tn={quote(o['id'])}"
    img = qrcode.make(link, image_factory=qrcode.image.pure.PyPNGImage)
    bio = BytesIO(); img.save(bio); bio.seek(0)
    await qq.message.reply_photo(InputFile(bio, "qr.png"),
        caption=(f"📱 <b>₹{o['amount']} pay karo</b>\nUPI ID: <code>{UPI_ID}</code>\n"
                 f"Note: <code>{o['id']}</code>\n\n"
                 "Payment ke baad <b>screenshot ya UTR (12 digit)</b> bhejo - admin verify karke delivery karega."
                 f"⏳ {PAY_WINDOW} min me payment na aaye to order auto-reject."),
        parse_mode="HTML")
    context.user_data["st"] = "shot"
    context.user_data["order"] = o["id"]
    if context.job_queue:
        context.job_queue.run_once(timeout_job, PAY_WINDOW * 60, data=o["id"], name=f"t:{o['id']}")

async def timeout_job(context):
    order = context.job.data
    o = q("SELECT * FROM orders WHERE id=?", (order,), one=True)
    if not o or o["status"] not in ("pending",):
        return
    q("UPDATE orders SET status='rejected' WHERE id=?", (order,))
    try:
        await context.bot.send_message(o["uid"],
            f"❌ Order <code>{order}</code> reject ho gaya — {PAY_WINDOW} min me payment confirm nahi hui.\n"
            "Dobara try karo ya support se baat karo.", parse_mode="HTML")
    except Exception:
        pass

async def auto_confirm(update, context, order, utr=None, shot=None):
    msg = update.effective_message
    o = q("SELECT * FROM orders WHERE id=?", (order,), one=True)
    if not o:
        return await msg.reply_text("Order nahi mila.")
    if o["status"] in ("delivered", "paid", "review"):
        return await msg.reply_text("Ye order already submit ho chuka hai.")
    q("UPDATE orders SET status='review', method='upi', utr=? WHERE id=?", (utr, order))
    cancel_job(context, order)
    context.user_data.pop("st", None)
    context.user_data.pop("tries", None)
    await msg.reply_text(
        "Proof mil gaya. Admin verify karega - 5 se 10 min me delivery. "
        "Fake proof par order revert ho jayega.")
    u = q("SELECT * FROM users WHERE uid=?", (o["uid"],), one=True)
    cap = (f"<b>Payment proof - REVIEW</b>\nOrder <code>{order}</code>\n"
           f"User: {u['name'] if u else '?'} (<code>{o['uid']}</code>)\n"
           f"Amount: Rs {o['amount']}\nUTR: <code>{utr or '-'}</code>")
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("Approve", callback_data=f"apv:{order}"),
        InlineKeyboardButton("Revert", callback_data=f"rev:{order}")]])
    for a in ADMINS:
        try:
            if shot:
                await context.bot.send_photo(a, shot, caption=cap, parse_mode="HTML", reply_markup=kb)
            else:
                await context.bot.send_message(a, cap, parse_mode="HTML", reply_markup=kb)
        except Exception:
            pass



async def pay_shot(update, context):
    if context.user_data.get("st") != "shot":
        return
    msg = update.message
    order = context.user_data.get("order")
    fid = msg.photo[-1].file_id if msg.photo else msg.document.file_id
    await auto_confirm(update, context, order, shot=fid)

async def pay_stars(update, context):
    qq = update.callback_query
    await qq.answer()
    o = q("SELECT * FROM orders WHERE id=?", (qq.data.split(":")[1],), one=True)
    p = q("SELECT name FROM products WHERE id=?", (o["pid"],), one=True)
    stars = max(1, round(o["amount"] / STAR_RATE))
    await context.bot.send_invoice(qq.from_user.id, title=p["name"], description=f"Order {o['id']}",
        payload=o["id"], provider_token="", currency="XTR", prices=[LabeledPrice(p["name"], stars)])

async def precheckout(update, context):
    await update.pre_checkout_query.answer(ok=True)

async def stars_paid(update, context):
    o = update.message.successful_payment.invoice_payload
    q("UPDATE orders SET status='paid', method='stars' WHERE id=?", (o,))
    cancel_job(context, o)
    await update.message.reply_text("✅ Stars payment received!")
    await deliver(context, o)

async def pay_rzp(update, context):
    qq = update.callback_query
    await qq.answer()
    o = q("SELECT * FROM orders WHERE id=?", (qq.data.split(":")[1],), one=True)
    async with httpx.AsyncClient() as cl:
        r = await cl.post("https://api.razorpay.com/v1/orders", auth=(RZP_ID, RZP_SECRET),
                          json={"amount": o["amount"] * 100, "currency": "INR", "receipt": o["id"]})
    if r.status_code != 200:
        return await qq.answer("Gateway error, UPI try karo", show_alert=True)
    await qq.message.reply_text(f"💳 <b>₹{o['amount']}</b> pay karo:", parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Open Payment Page", url=r.json()["short_url"])]]))

async def deliver(context, order_id):
    o = q("SELECT * FROM orders WHERE id=?", (order_id,), one=True)
    if not o or o["status"] == "delivered":
        return
    p = q("SELECT * FROM products WHERE id=?", (o["pid"],), one=True)
    key = lic()
    q("UPDATE orders SET status='delivered', license=? WHERE id=?", (key, order_id))
    q("UPDATE products SET sold=sold+1 WHERE id=?", (o["pid"],))
    if p["stock"] > 0:
        q("UPDATE products SET stock=stock-1 WHERE id=?", (o["pid"],))
    if o["coupon"]:
        q("UPDATE coupons SET used=used+1 WHERE code=?", (o["coupon"],))
    cap = (f"✅ <b>Order Delivered</b>\n\n📦 {p['name']}\n🔑 License: <code>{key}</code>\n"
           f"🧾 {o['id']}\n\nSupport: {SUPPORT}")
    try:
        if p["file_id"]:
            await context.bot.send_document(o["uid"], p["file_id"], caption=cap, parse_mode="HTML")
        else:
            await context.bot.send_message(o["uid"], cap, parse_mode="HTML")
    except Exception as e:
        logging.warning(f"deliver fail: {e}")

async def _note(msg, text):
    try:
        if msg.caption is not None:
            await msg.edit_caption((msg.caption or "") + text)
        else:
            await msg.edit_text((msg.text or "") + text, parse_mode="HTML")
    except Exception:
        pass


async def revert(update, context):
    qq = update.callback_query
    if qq.from_user.id not in ADMINS:
        return await qq.answer("Admin only", show_alert=True)
    o = q("SELECT * FROM orders WHERE id=?", (qq.data.split(":")[1],), one=True)
    if not o:
        return await qq.answer("Order nahi mila", show_alert=True)
    if o["status"] == "rejected":
        return await qq.answer("Already rejected", show_alert=True)
    if o["status"] == "delivered":
        q("UPDATE products SET sold=CASE WHEN sold>0 THEN sold-1 ELSE 0 END, "
          "stock=CASE WHEN stock=-1 THEN -1 ELSE stock+1 END WHERE id=?", (o["pid"],))
    q("UPDATE orders SET status='rejected' WHERE id=?", (o["id"],))
    cancel_job(context, o["id"])
    try:
        await context.bot.send_message(o["uid"],
            f"Order <code>{o['id']}</code> reject kar diya gaya - payment verify nahi hua. {SUPPORT} contact karo.",
            parse_mode="HTML")
    except Exception:
        pass
    await _note(qq.message, "\n\nReverted")
    await qq.answer("Reverted")



async def approve(update, context):
    qq = update.callback_query
    if qq.from_user.id not in ADMINS:
        return await qq.answer("Admin only", show_alert=True)
    oid_ = qq.data.split(":")[1]
    o = q("SELECT * FROM orders WHERE id=?", (oid_,), one=True)
    if not o:
        return await qq.answer("Order nahi mila", show_alert=True)
    if o["status"] == "delivered":
        return await qq.answer("Already delivered", show_alert=True)
    q("UPDATE orders SET status='paid' WHERE id=?", (oid_,))
    cancel_job(context, oid_)
    await deliver(context, oid_)
    await _note(qq.message, "\n\nApproved")
    await qq.answer("Delivered")



async def profile(update, context):
    u = update.effective_user
    row = q("SELECT * FROM users WHERE uid=?", (u.id,), one=True)
    await update.message.reply_text(
        f"👤 <b>{u.first_name}</b>\n🆔 <code>{u.id}</code>\n💰 Balance: ₹{row['balance']}\n"
        f"👥 Referrals: {row['ref_count']}\n\n🔗 Referral link:\n"
        f"<code>https://t.me/{BOT_USERNAME}?start={u.id}</code>", parse_mode="HTML")

async def my_orders(update, context):
    rows = q("SELECT * FROM orders WHERE uid=? ORDER BY created DESC LIMIT 10", (update.effective_user.id,))
    if not rows:
        return await update.message.reply_text("📭 Koi order nahi.")
    ic = {"pending": "🕓", "review": "🔍", "paid": "💳", "delivered": "✅", "rejected": "❌", "cancelled": "🚫"}
    txt = "\n".join(f"{ic.get(r['status'],'•')} <code>{r['id']}</code> — ₹{r['amount']} — {r['status']}" for r in rows)
    await update.message.reply_text(f"<b>📦 Aapke orders</b>\n\n{txt}", parse_mode="HTML")

ADMIN_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("📊 Stats", callback_data="a:stats")],
    [InlineKeyboardButton("➕ Add Product", callback_data="a:add")],
    [InlineKeyboardButton("📦 Products", callback_data="a:prods")],
    [InlineKeyboardButton("🎟 Coupons", callback_data="a:coups")],
    [InlineKeyboardButton("📢 Broadcast", callback_data="a:bc")],
    [InlineKeyboardButton("💾 Backup", callback_data="a:backup")],
    [InlineKeyboardButton("🚫 Ban / Unban", callback_data="a:ban")]])

async def admin_panel(update, context):
    if update.effective_user.id not in ADMINS:
        return await update.message.reply_text("🚫 Admin only.")
    await update.message.reply_text("<b>⚙️ Admin Panel</b>", parse_mode="HTML", reply_markup=ADMIN_KB)

async def a_back(update, context):
    await update.callback_query.answer()
    await update.callback_query.message.edit_text("<b>⚙️ Admin Panel</b>", parse_mode="HTML", reply_markup=ADMIN_KB)

async def a_stats(update, context):
    qq = update.callback_query; await qq.answer()
    u = q("SELECT COUNT(*) c FROM users", one=True)["c"]
    s = q("SELECT COUNT(*) c FROM orders WHERE status='delivered'", one=True)["c"]
    rev = q("SELECT COALESCE(SUM(amount),0) t FROM orders WHERE status='delivered'", one=True)["t"]
    await qq.message.edit_text(f"📊 <b>Stats</b>\n👥 Users: {u}\n✅ Sales: {s}\n💰 Revenue: ₹{rev}",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙", callback_data="a:back")]]))

async def a_add(update, context):
    qq = update.callback_query
    if qq.from_user.id not in ADMINS:
        return await qq.answer("Admin only", show_alert=True)
    await qq.answer()
    context.user_data["st"] = "add_name"
    await qq.message.reply_text("1) Product ka naam bhejo:")



async def a_prods(update, context):
    qq = update.callback_query; await qq.answer()
    rows = q("SELECT * FROM products ORDER BY id DESC")
    kb = [[InlineKeyboardButton(f"{'🟢' if r['active'] else '🔴'} {r['name']} ₹{r['price']}",
                                callback_data=f"ae:{r['id']}")] for r in rows]
    kb.append([InlineKeyboardButton("🔙", callback_data="a:back")])
    await qq.message.edit_text("📦 Products:", reply_markup=InlineKeyboardMarkup(kb))

async def a_edit(update, context):
    qq = update.callback_query; await qq.answer()
    r = q("SELECT * FROM products WHERE id=?", (int(qq.data[3:]),), one=True)
    await qq.message.edit_text(
        f"📦 <b>{r['name']}</b>\n₹{r['price']} • stock {r['stock']} • sold {r['sold']}\n\n{r['descr'] or ''}",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Toggle", callback_data=f"at:{r['id']}")],
            [InlineKeyboardButton("➕10 Stock", callback_data=f"as:{r['id']}")],
            [InlineKeyboardButton("🗑 Delete", callback_data=f"ad:{r['id']}")],
            [InlineKeyboardButton("🔙", callback_data="a:prods")]]))

async def a_toggle(update, context):
    await update.callback_query.answer("Toggled")
    q("UPDATE products SET active=1-active WHERE id=?", (int(update.callback_query.data[3:]),))

async def a_stock(update, context):
    await update.callback_query.answer("+10")
    q("UPDATE products SET stock=CASE WHEN stock=-1 THEN 10 ELSE stock+10 END WHERE id=?",
      (int(update.callback_query.data[3:]),))

async def a_del(update, context):
    qq = update.callback_query; await qq.answer()
    q("DELETE FROM products WHERE id=?", (int(qq.data[3:]),))
    await qq.message.edit_text("🗑 Deleted.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙", callback_data="a:prods")]]))

async def a_coups(update, context):
    qq = update.callback_query; await qq.answer()
    rows = q("SELECT * FROM coupons")
    txt = "\n".join(f"<code>{r['code']}</code> {r['percent']}% ({r['used']}/{r['max_uses'] or '∞'})" for r in rows) or "—"
    await qq.message.edit_text(f"🎟 <b>Coupons</b>\n{txt}", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ New", callback_data="a:newc")],
        [InlineKeyboardButton("🔙", callback_data="a:back")]]))

async def a_newc(update, context):
    qq = update.callback_query; await qq.answer()
    context.user_data["st"] = "c_code"
    await qq.message.reply_text("Coupon code bhejo:")

async def a_bc(update, context):
    qq = update.callback_query; await qq.answer()
    context.user_data["st"] = "bc"
    await qq.message.reply_text("📢 Broadcast message bhejo:")

async def a_backup(update, context):
    qq = update.callback_query; await qq.answer("Sending")
    await qq.message.reply_document(InputFile(DB, f"backup_{int(time.time())}.db"))

async def a_ban(update, context):
    qq = update.callback_query; await qq.answer()
    context.user_data["st"] = "ban"
    await qq.message.reply_text("User ID bhejo (ban/unban toggle):")

async def text_router(update, context):
    st = context.user_data.get("st")
    msg = update.message
    t = msg.text or ""
    if st == "shot":
        utr = t.strip()
        if not (utr.isdigit() and len(utr) == 12):
            return await msg.reply_text("❌ 12 digit ka UTR bhejo, ya payment screenshot bhejo.")
        if q("SELECT id FROM orders WHERE utr=?", (utr,), one=True):
            return await msg.reply_text("⚠️ Ye UTR pehle use ho chuka hai.")
        await auto_confirm(update, context, context.user_data.get("order"), utr=utr)
    elif st == "coupon":
        context.user_data.pop("st", None)
        p = q("SELECT * FROM products WHERE id=?", (context.user_data.get("pid"),), one=True)
        c = q("SELECT * FROM coupons WHERE code=? AND active=1", (t.strip().upper(),), one=True)
        if not c or (c["max_uses"] and c["used"] >= c["max_uses"]):
            return await msg.reply_text("❌ Invalid ya expire coupon.", reply_markup=main_menu(msg.from_user.id))
        new = max(1, p["price"] - p["price"] * c["percent"] // 100)
        await msg.reply_text(f"✅ Coupon lag gaya! Naya price: <b>₹{new}</b> ({c['percent']}% off)",
            parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("💳 Buy Now", callback_data=f"buy:{p['id']}:{c['code']}")]]))
    elif st == "add_name":
        context.user_data.update(st="add_price", name=t)
        await msg.reply_text("2️⃣ Price (sirf number):")
    elif st == "add_price":
        if not t.isdigit():
            return await msg.reply_text("❌ Sirf number bhejo.")
        context.user_data.update(st="add_descr", price=int(t))
        await msg.reply_text("3️⃣ Description bhejo:")
    elif st == "add_descr":
        context.user_data.update(st="add_file", descr=t)
        await msg.reply_text("4️⃣ File bhejo (APK / document / photo / video) ya 'skip':")
    elif st == "add_file":
        if t.lower() != "skip":
            return await msg.reply_text("❌ File ya 'skip' bhejo.")
        context.user_data.update(st="add_stock", file=None)
        await msg.reply_text("5️⃣ Stock (number, unlimited = -1):")
    elif st == "add_stock":
        if not t.lstrip("-").isdigit():
            return await msg.reply_text("❌ Number bhejo.")
        d = context.user_data
        q("INSERT INTO products(name,price,descr,file_id,stock) VALUES(?,?,?,?,?)",
          (d["name"], d["price"], d["descr"], d.get("file"), int(t)))
        await msg.reply_text(f"✅ <b>{d['name']}</b> add ho gaya.", parse_mode="HTML")
        context.user_data.pop("st", None)
    elif st == "c_code":
        context.user_data.update(st="c_pct", code=t.strip().upper())
        await msg.reply_text("Discount % (1-100):")
    elif st == "c_pct":
        if not t.isdigit():
            return await msg.reply_text("Number bhejo.")
        context.user_data.update(st="c_uses", pct=int(t))
        await msg.reply_text("Max uses (0 = unlimited):")
    elif st == "c_uses":
        d = context.user_data
        q("INSERT OR REPLACE INTO coupons(code,percent,max_uses) VALUES(?,?,?)",
          (d["code"], d["pct"], int(t) if t.isdigit() else 0))
        await msg.reply_text(f"✅ Coupon <code>{d['code']}</code> ({d['pct']}%) ban gaya.", parse_mode="HTML")
        context.user_data.pop("st", None)
    elif st == "ban":
        context.user_data.pop("st", None)
        if not t.isdigit():
            return await msg.reply_text("ID bhejo.")
        uid = int(t)
        q("UPDATE users SET banned=1-banned WHERE uid=?", (uid,))
        r = q("SELECT banned FROM users WHERE uid=?", (uid,), one=True)
        await msg.reply_text(f"{'🚫 Banned' if r and r['banned'] else '✅ Unbanned'}: <code>{uid}</code>", parse_mode="HTML")
    elif st == "bc":
        context.user_data.pop("st", None)
        users = q("SELECT uid FROM users WHERE banned=0")
        await msg.reply_text(f"🚀 Sending to {len(users)} users...")
        ok = 0
        for u in users:
            try:
                await msg.copy_to(u["uid"]); ok += 1
                await asyncio.sleep(0.05)
            except Exception:
                pass
        await msg.reply_text(f"✅ Done: {ok}/{len(users)}")

ALLOWED_EXT = ("apk", "zip", "pdf", "txt", "jpg", "jpeg", "png", "mp4", "mp3")

def _pick_file(msg):
    return (msg.document or msg.video or msg.audio
            or msg.animation or (msg.photo[-1] if msg.photo else None))

PROOF_MAX_TRIES = 5
PROOF_MAX_MB = 8
PROOF_MIN_BYTES = 12000


async def _handle_proof(update, context):
    msg = update.message
    order = context.user_data.get("order")
    o = q("SELECT * FROM orders WHERE id=?", (order,), one=True) if order else None
    if not o:
        context.user_data.pop("st", None)
        return await msg.reply_text("Order nahi mila, dobara order karo.")
    if o["status"] != "pending":
        context.user_data.pop("st", None)
        return await msg.reply_text(f"Ye order ab '{o['status']}' hai.")

    tries = context.user_data.get("tries", 0)
    if tries >= PROOF_MAX_TRIES:
        context.user_data.pop("st", None)
        return await msg.reply_text("Bahut tries ho gaye. Order dobara kholo.")

    doc = msg.document
    photo = msg.photo[-1] if msg.photo else None
    f = doc or photo
    if not f:
        context.user_data["tries"] = tries + 1
        return await msg.reply_text("Payment screenshot ka photo bhejo, ya 12 digit UTR bhejo.")

    if doc and not (doc.mime_type or "").startswith("image/"):
        context.user_data["tries"] = tries + 1
        return await msg.reply_text("Ye screenshot nahi hai. Image bhejo - APK/ZIP/PDF nahi.")

    if (f.file_size or 0) < PROOF_MIN_BYTES:
        context.user_data["tries"] = tries + 1
        return await msg.reply_text("File bahut chhoti hai, poora screenshot bhejo.")

    if (f.file_size or 0) > PROOF_MAX_MB * 1024 * 1024:
        return await msg.reply_text(f"Screenshot {PROOF_MAX_MB} MB se chhota bhejo.")

    if q("SELECT 1 FROM proofs WHERE fid=?", (f.file_unique_id,), one=True):
        context.user_data["tries"] = tries + 1
        return await msg.reply_text("Ye screenshot pehle use ho chuka hai.")

    q("INSERT INTO proofs(fid, uid, ts) VALUES(?,?,?)",
      (f.file_unique_id, msg.from_user.id, int(time.time())))
    await auto_confirm(update, context, order, shot=f.file_id)


async def media_router(update, context):
    msg = update.message
    st = context.user_data.get("st")

    if st == "shot":
        return await _handle_proof(update, context)

    if st == "add_file":
        f = _pick_file(msg)
        if not f:
            return await msg.reply_text("APK / document / photo / video bhejo, ya 'skip' likho.")
        name = getattr(f, "file_name", "") or ""
        size = getattr(f, "file_size", 0) or 0
        logging.info("Upload received: name=%r size=%s", name, size)

        if msg.document:
            if not name or "." not in name:
                return await msg.reply_text("File ka valid naam hona chahiye.")
            ext = name.rsplit(".", 1)[-1].lower()
            if ext not in ALLOWED_EXT:
                return await msg.reply_text(
                    f"{name} allowed type nahi hai. Allowed: {', '.join(ALLOWED_EXT)}")
        context.user_data.update(st="add_stock", file=f.file_id)
        await msg.reply_text(
            f"File set: <code>{name or 'file'}</code>\n"
            "5) Stock bhejo (number, unlimited = -1)", parse_mode="HTML")



def run_webhook():
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/razorpay/webhook":
                return self.send_response(404)
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            exp = hmac.new(RZP_HOOK.encode(), body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(exp, self.headers.get("X-Razorpay-Signature", "")):
                return self.send_response(400)
            data = json.loads(body)
            if data.get("event") == "payment.captured":
                rec = data["payload"]["payment"]["entity"].get("receipt")
                if rec:
                    q("UPDATE orders SET status='paid', method='razorpay' WHERE id=?", (rec,))
                    asyncio.run_coroutine_threadsafe(deliver(APPLICATION, rec), LOOP)
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
        def log_message(self, *a): pass
    HTTPServer(("0.0.0.0", PORT), H).serve_forever()

async def post_init(app):
    global BOT_USERNAME, LOOP
    LOOP = asyncio.get_running_loop()
    q("CREATE TABLE IF NOT EXISTS proofs(fid TEXT PRIMARY KEY, uid INTEGER, ts INTEGER)")
    BOT_USERNAME = (await app.bot.get_me()).username
    threading.Thread(target=run_webhook, daemon=True).start()
    logging.info(f"@{BOT_USERNAME} started | UPI: {UPI_ID} | window {PAY_WINDOW}m")

def main():
    global APPLICATION
    con.executescript(SCHEMA)
    con.commit()
    try:
        con.execute("ALTER TABLE orders ADD COLUMN utr TEXT")
        con.commit()
    except Exception:
        pass
    APPLICATION = Application.builder().token(TOKEN).post_init(post_init).build()
    a = APPLICATION
    a.add_handler(CommandHandler("start", start))
    a.add_handler(CommandHandler("id", cmd_id))
    a.add_handler(CommandHandler("admin", admin_panel))
    a.add_handler(MessageHandler(filters.TEXT & filters.Regex("^🛒 Products$"), products))
    a.add_handler(MessageHandler(filters.TEXT & filters.Regex("^👤 Profile$"), profile))
    a.add_handler(MessageHandler(filters.TEXT & filters.Regex("^📦 Orders$"), my_orders))
    a.add_handler(MessageHandler(filters.TEXT & filters.Regex("^🎟 Coupon$"),
                                 lambda u, c: u.message.reply_text("Product kholo → 'Apply Coupon' dabao.")))
    a.add_handler(MessageHandler(filters.TEXT & filters.Regex("^ℹ️ Support$"),
                                 lambda u, c: u.message.reply_text(f"Help: {SUPPORT}")))
    a.add_handler(MessageHandler(filters.TEXT & filters.Regex("^⚙️ Admin Panel$"), admin_panel))
    a.add_handler(CallbackQueryHandler(cb_recheck, pattern="^recheck$"))
    a.add_handler(CallbackQueryHandler(product_view, pattern="^p:"))
    a.add_handler(CallbackQueryHandler(back_prod, pattern="^back_prod$"))
    a.add_handler(CallbackQueryHandler(coupon_start, pattern="^cp:"))
    a.add_handler(CallbackQueryHandler(buy, pattern="^buy:"))
    a.add_handler(CallbackQueryHandler(cancel, pattern="^cancel:"))
    a.add_handler(CallbackQueryHandler(pay_balance, pattern="^paybal:"))
    a.add_handler(CallbackQueryHandler(pay_upi, pattern="^upi:"))
    a.add_handler(CallbackQueryHandler(pay_stars, pattern="^star:"))
    a.add_handler(CallbackQueryHandler(pay_rzp, pattern="^rzp:"))
    a.add_handler(CallbackQueryHandler(approve, pattern="^apv:"))
    a.add_handler(CallbackQueryHandler(revert, pattern="^rev:"))
    a.add_handler(CallbackQueryHandler(a_back, pattern="^a:back$"))
    a.add_handler(CallbackQueryHandler(a_stats, pattern="^a:stats$"))
    a.add_handler(CallbackQueryHandler(a_add, pattern="^a:add$"))
    a.add_handler(CallbackQueryHandler(a_prods, pattern="^a:prods$"))
    a.add_handler(CallbackQueryHandler(a_edit, pattern="^ae:"))
    a.add_handler(CallbackQueryHandler(a_toggle, pattern="^at:"))
    a.add_handler(CallbackQueryHandler(a_stock, pattern="^as:"))
    a.add_handler(CallbackQueryHandler(a_del, pattern="^ad:"))
    a.add_handler(CallbackQueryHandler(a_coups, pattern="^a:coups$"))
    a.add_handler(CallbackQueryHandler(a_newc, pattern="^a:newc$"))
    a.add_handler(CallbackQueryHandler(a_bc, pattern="^a:bc$"))
    a.add_handler(CallbackQueryHandler(a_backup, pattern="^a:backup$"))
    a.add_handler(CallbackQueryHandler(a_ban, pattern="^a:ban$"))
    a.add_handler(PreCheckoutQueryHandler(precheckout))
    a.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, stars_paid))
    a.add_handler(MessageHandler(filters.PHOTO | filters.VIDEO | filters.AUDIO | filters.ANIMATION | filters.Document.ALL, media_router))
    a.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
    logging.info("Polling...")
    a.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    asyncio.set_event_loop(asyncio.new_event_loop())
    main()

