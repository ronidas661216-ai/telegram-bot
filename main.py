import asyncio, os, sqlite3, hmac, hashlib, json, logging, random, string, time, threading
from io import BytesIO
from urllib.parse import quote
from http.server import BaseHTTPRequestHandler, HTTPServer

import qrcode, qrcode.image.pure, httpx
from dotenv import load_dotenv
from telegram import (Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup,
                      KeyboardButton, LabeledPrice, InputFile, BotCommand)
from telegram.ext import (Application, CommandHandler, MessageHandler, CallbackQueryHandler,
                          PreCheckoutQueryHandler, ContextTypes, filters)

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

TOKEN       = (os.getenv("BOT_TOKEN") or "").strip()
if not TOKEN:
    raise RuntimeError("BOT_TOKEN missing! Hosting Environment Variables mein BOT_TOKEN set karo.")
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

FAM_KEY     = (os.getenv("FAM_API_KEY") or "fam_0cea3cc3ca7bb8291d6a57e45734a256057adaba").strip()
FAM_BASE    = os.getenv("FAM_BASE", "https://famgateway.in").rstrip("/")
FAM_ON      = bool(FAM_KEY)
FAM_POLL    = max(3, int(os.getenv("FAM_POLL", "4")))
FAM_TRIES   = int(os.getenv("FAM_TRIES", "75"))
PUBLIC_URL  = os.getenv("PUBLIC_URL", "").rstrip("/")
HOOK_PATH   = "/fam-hook"

LOOP = None
BOT_USERNAME = ""
APPLICATION = None
FAM_TASKS = {}

con = sqlite3.connect(DB, check_same_thread=False)
con.row_factory = sqlite3.Row
LOCK = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(uid INTEGER PRIMARY KEY, uname TEXT, name TEXT,
  joined INTEGER, banned INTEGER DEFAULT 0, ref_by INTEGER, ref_count INTEGER DEFAULT 0,
  balance INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT,
  price INTEGER, descr TEXT, file_id TEXT, stock INTEGER DEFAULT -1, sold INTEGER DEFAULT 0,
  active INTEGER DEFAULT 1, category TEXT);
CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, uid INTEGER, pid INTEGER, amount INTEGER,
  method TEXT, status TEXT DEFAULT 'pending', created INTEGER, license TEXT, coupon TEXT, utr TEXT,
  gateway_ref TEXT);
CREATE TABLE IF NOT EXISTS coupons(code TEXT PRIMARY KEY, percent INTEGER,
  max_uses INTEGER DEFAULT 0, used INTEGER DEFAULT 0, active INTEGER DEFAULT 1);
"""

def q(sql, args=(), one=False):
    with LOCK:
        cur = con.execute(sql, args)
        rows = cur.fetchall()
        con.commit()
    return (rows[0] if rows else None) if one else rows

with LOCK:
    con.executescript(SCHEMA)
    con.commit()
for _s in ("ALTER TABLE products ADD COLUMN category TEXT",
           "ALTER TABLE orders ADD COLUMN gateway_ref TEXT"):
    try:
        q(_s)
    except Exception:
        pass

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
        return m.status in ("member", "administrator", "creator")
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

def cancel_poll(order):
    t = FAM_TASKS.pop(order, None)
    if t:
        t.cancel()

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

async def noop(update, context):
    await update.callback_query.answer()

async def products(update, context):
    if not await guard(update, context):
        return
    rows = q("SELECT * FROM products WHERE active=1 ORDER BY id DESC")
    kb = []
    for r in rows:
        tag = "♾" if r["stock"] == -1 else ("✅" if r["stock"] > 0 else "❌")
        kb.append([InlineKeyboardButton(f"{tag} {r['name']} — ₹{r['price']}", callback_data=f"p:{r['id']}")])
    if not kb:
        return await update.message.reply_text("Abhi koi product available nahi hai.")
    await update.message.reply_text("<b>🛒 Available Products</b>\nProduct choose karo:",
                                    parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))

async def category_view(update, context):
    qq = update.callback_query
    await qq.answer()
    cat = qq.data[4:]
    if cat not in ("Apps", "Tools", "Games", "Other"):
        return
    rows = q("SELECT * FROM products WHERE active=1 AND category=? ORDER BY id DESC", (cat,))
    kb = []
    for r in rows:
        tag = "♾" if r["stock"] == -1 else ("✅" if r["stock"] > 0 else "❌")
        kb.append([InlineKeyboardButton(f"{tag} {r['name']} — ₹{r['price']}", callback_data=f"p:{r['id']}")])
    if not kb:
        kb.append([InlineKeyboardButton("No products yet", callback_data="noop")])
    kb.append([InlineKeyboardButton("🔙 Back", callback_data="back_prod")])
    await qq.message.edit_text(f"<b>🛍 {cat}</b>\nProducts choose karo:",
                               parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))

async def remove_dart_animation(bot, chat_id, message_id):
    await asyncio.sleep(3)
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
        logging.info("Animation message deleted: %s", message_id)
    except Exception:
        logging.exception("Animation deletion failed: %s", message_id)


async def product_view(update, context):
    qq = update.callback_query
    await qq.answer()
    p = q("SELECT * FROM products WHERE id=?", (int(qq.data[2:]),), one=True)
    if not p or not p["active"]:
        return await qq.answer("Unavailable", show_alert=True)

    try:
        dart = await context.bot.send_message(
            chat_id=qq.message.chat_id,
            text="✨"
        )
        context.application.create_task(
            remove_dart_animation(
                context.bot, dart.chat_id, dart.message_id
            )
        )
    except Exception:
        logging.exception("Temporary emoji failed")

    stock = "♾ Unlimited" if p["stock"] == -1 else (f"{p['stock']} left" if p["stock"] > 0 else "Out of stock")
    txt = (f"<b>{p['name']}</b>\n📂 Category: {p['category'] or 'Other'}\n\n"
           f"{p['descr'] or '—'}\n\n💰 Price: <b>₹{p['price']}</b>\n"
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
    kb = []
    for r in rows:
        tag = "♾" if r["stock"] == -1 else ("✅" if r["stock"] > 0 else "❌")
        kb.append([InlineKeyboardButton(f"{tag} {r['name']} — ₹{r['price']}", callback_data=f"p:{r['id']}")])
    if not kb:
        return await qq.message.edit_text("Abhi koi product available nahi hai.")
    await qq.message.edit_text("<b>🛒 Available Products</b>\nProduct choose karo:",
                               parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))

async def coupon_start(update, context):
    qq = update.callback_query
    await qq.answer()
    context.user_data["st"] = "coupon"
    context.user_data["pid"] = int(qq.data[3:])
    await qq.message.reply_text("🎟 Coupon code bhejo:")

def make_order(uid, pid, code):
    p = q("SELECT * FROM products WHERE id=?", (pid,), one=True)
    if not p or p["stock"] == 0:
        return None, None, None
    price = p["price"]
    if code:
        c = q("SELECT * FROM coupons WHERE code=? AND active=1", (code,), one=True)
        if c and (c["max_uses"] == 0 or c["used"] < c["max_uses"]):
            price = max(1, price - price * c["percent"] // 100)
        else:
            code = None
    order = oid()
    q("INSERT INTO orders(id,uid,pid,amount,created,coupon) VALUES(?,?,?,?,?,?)",
      (order, uid, pid, price, int(time.time()), code))
    return order, price, p

def pay_kb(uid, order, price):
    kb = []
    u = q("SELECT balance FROM users WHERE uid=?", (uid,), one=True)
    bal = u["balance"] if u else 0
    if bal >= price:
        kb.append([InlineKeyboardButton(f"💰 Pay from Balance (₹{bal})", callback_data=f"paybal:{order}")])
    if FAM_ON:
        kb.append([InlineKeyboardButton("⚡ UPI Auto (instant)", callback_data=f"fam:{order}")])
    if RZP_ID:
        kb.append([InlineKeyboardButton("💳 Card / NetBanking", callback_data=f"rzp:{order}")])
    kb.append([InlineKeyboardButton("⭐ Telegram Stars", callback_data=f"star:{order}")])
    kb.append([InlineKeyboardButton("❌ Cancel", callback_data=f"cancel:{order}")])
    return InlineKeyboardMarkup(kb)

def pay_text(order, name, price):
    return (f"🧾 <b>Order:</b> <code>{order}</code>\n📦 {name}\n💰 Amount: <b>₹{price}</b>\n\n"
            "Payment method choose karo:")

async def buy(update, context):
    qq = update.callback_query
    await qq.answer()
    parts = qq.data.split(":")
    pid = int(parts[1])
    code = parts[2] if len(parts) > 2 else None
    order, price, p = make_order(qq.from_user.id, pid, code)
    if not order:
        return await qq.answer("Out of stock", show_alert=True)
    context.user_data.pop("st", None)
    await qq.message.edit_text(pay_text(order, p["name"], price), parse_mode="HTML",
                               reply_markup=pay_kb(qq.from_user.id, order, price))

async def apply_coupon(update, context, code):
    pid = context.user_data.pop("pid", None)
    context.user_data.pop("st", None)
    if not pid:
        return await update.message.reply_text("Product nahi mila.")
    order, price, p = make_order(update.effective_user.id, pid, code)
    if not order:
        return await update.message.reply_text("Out of stock.")
    await update.message.reply_text(pay_text(order, p["name"], price), parse_mode="HTML",
                                    reply_markup=pay_kb(update.effective_user.id, order, price))

async def cancel(update, context):
    qq = update.callback_query
    await qq.answer()

    o = qq.data.split(":", 1)[1]

    try:
        cancel_job(context, o)
        cancel_poll(o)
        q("UPDATE orders SET status='cancelled' WHERE id=?", (o,))

        if qq.message.photo:
            await qq.message.delete()
            await context.bot.send_message(qq.from_user.id, "❌ Order cancel ho gaya.")
        else:
            await qq.message.delete()
            await context.bot.send_message(qq.from_user.id, "❌ Order cancel ho gaya.")

    except Exception:
        logging.exception("Cancel callback failed for order %s", o)
        await qq.answer("Cancel mein error aaya. Dobara try karo.", show_alert=True)

async def pay_balance(update, context):
    qq = update.callback_query
    o = q("SELECT * FROM orders WHERE id=?", (qq.data.split(":")[1],), one=True)
    u = q("SELECT balance FROM users WHERE uid=?", (qq.from_user.id,), one=True)
    if not o or not u or u["balance"] < o["amount"]:
        return await qq.answer("Balance kam hai", show_alert=True)
    await qq.answer()
    q("UPDATE users SET balance=balance-? WHERE uid=?", (o["amount"], qq.from_user.id))
    q("UPDATE orders SET status='paid', method='balance' WHERE id=?", (o["id"],))
    cancel_job(context, o["id"])
    await qq.message.edit_text("✅ Payment ho gaya. Delivery ho rahi hai...")
    await deliver(context.bot, o["id"])

def _fg_headers():
    return {"X-Api-Key": FAM_KEY, "Content-Type": "application/json"}

async def fam_status(fg_id):
    try:
        async with httpx.AsyncClient(timeout=15) as cl:
            r = await cl.get(f"{FAM_BASE}/api/verify-order.php",
                             params={"api_key": FAM_KEY, "order_id": fg_id},
                             headers={"X-Api-Key": FAM_KEY})
        if r.status_code != 200:
            return {"status": "pending", "utr": None}
        j = r.json()
        d = j.get("data") or {}
        return {"status": (d.get("status") or j.get("status") or "pending").lower(),
                "utr": d.get("utr") or j.get("utr")}
    except Exception as e:
        logging.warning(f"fam status fail: {e}")
        return {"status": "pending", "utr": None}

async def pay_fam(update, context):
    qq = update.callback_query
    await qq.answer()
    o = q("SELECT * FROM orders WHERE id=?", (qq.data.split(":", 1)[1],), one=True)
    if not o:
        return await qq.message.reply_text("Order nahi mila.")
    if o["status"] != "pending":
        return await qq.message.reply_text("Ye order already process ho chuka hai.")
    if o["amount"] < 1:
        return await qq.message.reply_text("Amount ₹1 se kam hai, gateway support nahi karta.")

    body = {"api_key": FAM_KEY, "amount": float(o["amount"]),
            "customer_name": (qq.from_user.full_name or "Customer")[:60]}
    if PUBLIC_URL:
        body["webhook_url"] = f"{PUBLIC_URL}{HOOK_PATH}"
        body["redirect_url"] = f"{PUBLIC_URL}{HOOK_PATH}"

    try:
        async with httpx.AsyncClient(timeout=25) as cl:
            r = await cl.post(f"{FAM_BASE}/api/create-order", headers=_fg_headers(), json=body)
    except Exception as e:
        logging.warning(f"fam create fail: {e}")
        return await qq.message.reply_text("⚙️ Gateway se connect nahi hua. Thodi der baad try karo.")

    if r.status_code != 200:
        logging.warning(f"fam create {r.status_code}: {r.text[:200]}")
        return await qq.message.reply_text("⚙️ Gateway error. Thodi der baad try karo.")

    d = r.json().get("data") or r.json()
    fg_id = d.get("order_id")
    if not fg_id:
        return await qq.message.reply_text("⚙️ Gateway ne order ID nahi di. Thodi der baad try karo.")

    payable = d.get("payable_amount") or o["amount"]
    q("UPDATE orders SET status='await', method='fam', gateway_ref=? WHERE id=?", (fg_id, o["id"]))
    cancel_job(context, o["id"])

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🌐 Pay Page kholo", url=d["checkout_url"])],
        [InlineKeyboardButton("🔄 Status Check", callback_data=f"famchk:{o['id']}")],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"cancel:{o['id']}")],
    ])
    cap = (f"⚡ <b>₹{payable} pay karo</b>\n"
           f"UPI ID: <code>{d.get('upi_id', '-')}</code>\n"
           f"Note: <code>{fg_id}</code>\n\n"
           "QR scan karo ya niche link kholo. Payment aate hi <b>auto delivery</b> ho jayegi — "
           f"screenshot bhejne ki zarurat nahi.\n⏳ {PAY_WINDOW} min me pay na karo to order expire.\n\n"
           f"<code>{d.get('upi_intent', '')}</code>")
    try:
        await qq.message.reply_photo(d["qr_url"], caption=cap, parse_mode="HTML", reply_markup=kb)
    except Exception:
        await qq.message.reply_text(cap, parse_mode="HTML", reply_markup=kb)

    FAM_TASKS[o["id"]] = asyncio.create_task(fam_watch(context, o["id"], fg_id))

async def fam_watch(context, order, fg_id):
    try:
        for _ in range(FAM_TRIES):
            await asyncio.sleep(FAM_POLL)
            o = q("SELECT * FROM orders WHERE id=?", (order,), one=True)
            if not o or o["status"] not in ("await", "pending"):
                return
            st = await fam_status(fg_id)
            if st["status"] == "success":
                q("UPDATE orders SET status='paid', method='fam', utr=? WHERE id=?", (st["utr"], order))
                try:
                    await context.bot.send_message(o["uid"],
                        f"✅ Payment received! Order <code>{order}</code> deliver ho raha hai...",
                        parse_mode="HTML")
                except Exception:
                    pass
                return await deliver(context.bot, order)
            if st["status"] == "expired":
                break
        o = q("SELECT * FROM orders WHERE id=?", (order,), one=True)
        if o and o["status"] in ("await", "pending"):
            q("UPDATE orders SET status='rejected' WHERE id=?", (order,))
            try:
                await context.bot.send_message(o["uid"],
                    f"❌ Order <code>{order}</code> expire ho gaya — payment nahi mili. Dobara try karo.",
                    parse_mode="HTML")
            except Exception:
                pass
    except asyncio.CancelledError:
        pass
    finally:
        FAM_TASKS.pop(order, None)

async def famchk(update, context):
    qq = update.callback_query
    o = q("SELECT * FROM orders WHERE id=?", (qq.data.split(":", 1)[1],), one=True)
    if not o or not o["gateway_ref"]:
        return await qq.answer("Order nahi mila", show_alert=True)
    if o["status"] == "delivered":
        return await qq.answer("✅ Delivered", show_alert=True)
    st = await fam_status(o["gateway_ref"])
    if st["status"] == "success":
        return await qq.answer("✅ Payment mil gayi, delivery ho rahi hai", show_alert=True)
    await qq.answer("⏳ Payment abhi nahi aayi. Pay karke 10-15 sec wait karo.", show_alert=True)

async def _note(msg, text):
    try:
        if msg.caption is not None:
            await msg.edit_caption((msg.caption or "") + text)
        else:
            await msg.edit_text((msg.text or "") + text, parse_mode="HTML")
    except Exception:
        pass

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
    await deliver(context.bot, o)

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

async def deliver(bot, order_id):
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
            await bot.send_document(o["uid"], p["file_id"], caption=cap, parse_mode="HTML")
        else:
            await bot.send_message(o["uid"], cap, parse_mode="HTML")
    except Exception as e:
        logging.warning(f"deliver fail: {e}")

async def approve(update, context):
    qq = update.callback_query
    if qq.from_user.id not in ADMINS:
        return await qq.answer("Admin only", show_alert=True)
    o = q("SELECT * FROM orders WHERE id=?", (qq.data.split(":")[1],), one=True)
    if not o:
        return await qq.answer("Order nahi mila", show_alert=True)
    if o["status"] == "delivered":
        return await qq.answer("Already delivered", show_alert=True)
    q("UPDATE orders SET status='paid' WHERE id=?", (o["id"],))
    await deliver(context.bot, o["id"])
    await qq.answer("Approved")
    await _note(qq.message, "\n\n✅ APPROVED")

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
    cancel_poll(o["id"])
    try:
        await context.bot.send_message(o["uid"],
            f"Order <code>{o['id']}</code> reject ho gaya. Payment verify nahi hui. "
            f"Support: {SUPPORT}", parse_mode="HTML")
    except Exception:
        pass
    await qq.answer("Reverted")
    await _note(qq.message, "\n\n❌ REVERTED")

async def profile(update, context):
    u = q("SELECT * FROM users WHERE uid=?", (update.effective_user.id,), one=True)
    if not u:
        return
    bought = q("SELECT COUNT(*) c FROM orders WHERE uid=? AND status='delivered'", (u["uid"],), one=True)
    await update.message.reply_text(
        f"<b>👤 Profile</b>\n\nID: <code>{u['uid']}</code>\nName: {u['name'] or '-'}\n"
        f"💰 Balance: ₹{u['balance']}\n👥 Referrals: {u['ref_count']} (₹{REF_BONUS} each)\n"
        f"📦 Purchases: {bought['c']}\n\n"
        f"🔗 Referral link:\n<code>https://t.me/{BOT_USERNAME}?start={u['uid']}</code>",
        parse_mode="HTML")

async def my_orders(update, context):
    rows = q("SELECT * FROM orders WHERE uid=? ORDER BY created DESC LIMIT 10",
             (update.effective_user.id,))
    if not rows:
        return await update.message.reply_text("Koi order nahi hai.")
    txt = "<b>📦 Your Orders</b>\n\n"
    for r in rows:
        txt += f"<code>{r['id']}</code> — ₹{r['amount']} — {r['status']}\n"
    await update.message.reply_text(txt, parse_mode="HTML")

async def support(update, context):
    await update.message.reply_text(f"ℹ️ Support: {SUPPORT}\nOrder ID ke saath message karo.")

async def cmd_coupon(update, context):
    context.user_data["st"] = "coupon"
    context.user_data.pop("pid", None)
    await update.message.reply_text("🎟 Coupon code bhejo:")

def adm_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add Product", callback_data="adm:add")],
        [InlineKeyboardButton("📦 My Products", callback_data="adm:prods"),
         InlineKeyboardButton("🧾 Pending", callback_data="adm:pends")],
        [InlineKeyboardButton("🎟 New Coupon", callback_data="adm:newcp"),
         InlineKeyboardButton("🎟 Coupons", callback_data="adm:cps")],
        [InlineKeyboardButton("👥 Users", callback_data="adm:users"),
         InlineKeyboardButton("💰 Add Balance", callback_data="adm:bal")],
        [InlineKeyboardButton("📢 Broadcast", callback_data="adm:bc")],
    ])

async def admin_panel(update, context):
    if update.effective_user.id not in ADMINS:
        return await update.message.reply_text("Admin only.")
    await update.message.reply_text("<b>⚙️ Admin Panel</b>", parse_mode="HTML", reply_markup=adm_kb())

async def adm_route(update, context):
    qq = update.callback_query
    await qq.answer()
    if qq.from_user.id not in ADMINS:
        return await qq.answer("Admin only", show_alert=True)
    act = qq.data.split(":", 1)[1]

    if act == "add":
        context.user_data["st"] = "p_name"
        return await qq.message.reply_text("Product name bhejo:")

    if act == "prods":
        rows = q("SELECT * FROM products ORDER BY id DESC LIMIT 20")
        if not rows:
            return await qq.message.reply_text("Koi product nahi hai.")
        for r in rows:
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("🔄 On/Off", callback_data=f"pt:{r['id']}"),
                InlineKeyboardButton("🗑 Delete", callback_data=f"pdel:{r['id']}")]])
            await qq.message.reply_text(
                f"<code>{r['id']}</code> <b>{r['name']}</b> — ₹{r['price']} | "
                f"{r['category'] or 'Other'} | stock {r['stock']} | sold {r['sold']} | "
                f"{'ON' if r['active'] else 'OFF'}", parse_mode="HTML", reply_markup=kb)
        return

    if act == "pends":
        rows = q("SELECT * FROM orders WHERE status IN ('review','pending') ORDER BY created DESC LIMIT 15")
        if not rows:
            return await qq.message.reply_text("Koi pending order nahi hai.")
        for r in rows:
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("Approve", callback_data=f"apv:{r['id']}"),
                InlineKeyboardButton("Revert", callback_data=f"rev:{r['id']}")]])
            await qq.message.reply_text(
                f"<code>{r['id']}</code> — ₹{r['amount']} — {r['status']} — uid <code>{r['uid']}</code>",
                parse_mode="HTML", reply_markup=kb)
        return

    if act == "newcp":
        context.user_data["st"] = "c_code"
        return await qq.message.reply_text("Coupon code bhejo (jaise SAVE20):")

    if act == "cps":
        rows = q("SELECT * FROM coupons ORDER BY code")
        if not rows:
            return await qq.message.reply_text("Koi coupon nahi hai.")
        txt = "<b>🎟 Coupons</b>\n\n" + "\n".join(
            f"<code>{r['code']}</code> — {r['percent']}% — used {r['used']}/{r['max_uses'] or '∞'}"
            for r in rows)
        return await qq.message.reply_text(txt, parse_mode="HTML")

    if act == "users":
        c = q("SELECT COUNT(*) c FROM users", one=True)
        b = q("SELECT COUNT(*) c FROM users WHERE banned=1", one=True)
        return await qq.message.reply_text(f"👥 Total: {c['c']}\n🚫 Banned: {b['c']}")

    if act == "bal":
        context.user_data["st"] = "bal_uid"
        return await qq.message.reply_text("User ID bhejo:")

    if act == "bc":
        context.user_data["st"] = "bc"
        return await qq.message.reply_text("Broadcast message bhejo:")

async def prod_toggle(update, context):
    qq = update.callback_query
    pid = int(qq.data.split(":")[1])
    q("UPDATE products SET active=CASE WHEN active=1 THEN 0 ELSE 1 END WHERE id=?", (pid,))
    p = q("SELECT active FROM products WHERE id=?", (pid,), one=True)
    await qq.answer(f"Ab {'ON' if p['active'] else 'OFF'} hai", show_alert=True)

async def prod_del(update, context):
    qq = update.callback_query
    await qq.answer()
    q("DELETE FROM products WHERE id=?", (int(qq.data.split(":")[1]),))
    await qq.message.reply_text("🗑 Product delete ho gaya.")

async def p_cat(update, context):
    qq = update.callback_query
    await qq.answer()
    context.user_data["c"] = qq.data[3:]
    context.user_data["st"] = "p_stock"
    await qq.message.reply_text(f"Category: {qq.data[3:]}\nStock bhejo (-1 = unlimited):")

async def router(update, context):
    st = context.user_data.get("st")
    if not st:
        return
    msg, u = update.message, update.effective_user

    if st == "coupon":
        return await apply_coupon(update, context, (msg.text or "").strip().upper())

    if st == "shot":
        return await pay_shot(update, context)

    if u.id not in ADMINS:
        return

    txt = (msg.text or "").strip()

    if st == "p_name":
        context.user_data["n"] = txt
        context.user_data["st"] = "p_price"
        return await msg.reply_text("Price (₹, sirf number):")

    if st == "p_price":
        if not txt.isdigit():
            return await msg.reply_text("Sirf number bhejo.")
        context.user_data["pr"] = int(txt)
        context.user_data["st"] = "p_descr"
        return await msg.reply_text("Description bhejo (/skip se khali chhod do):")

    if st == "p_descr":
        context.user_data["d"] = "" if txt == "/skip" else txt
        context.user_data["st"] = "p_cat"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("Apps", callback_data="pc:Apps"),
             InlineKeyboardButton("Tools", callback_data="pc:Tools")],
            [InlineKeyboardButton("Games", callback_data="pc:Games"),
             InlineKeyboardButton("Other", callback_data="pc:Other")]])
        return await msg.reply_text("Category choose karo:", reply_markup=kb)

    if st == "p_stock":
        if not txt.lstrip("-").isdigit():
            return await msg.reply_text("Number bhejo (-1 = unlimited):")
        context.user_data["s"] = int(txt)
        context.user_data["st"] = "p_file"
        return await msg.reply_text("Delivery file bhejo (document), ya /skip:")

    if st == "p_file":
        fid = msg.document.file_id if msg.document else None
        q("INSERT INTO products(name,price,descr,file_id,stock,category) VALUES(?,?,?,?,?,?)",
          (context.user_data["n"], context.user_data["pr"], context.user_data["d"],
           fid, context.user_data["s"], context.user_data["c"]))
        pid = q("SELECT id FROM products ORDER BY id DESC LIMIT 1", one=True)["id"]
        for k in ("st", "n", "pr", "d", "s", "c"):
            context.user_data.pop(k, None)
        return await msg.reply_text(f"✅ Product add ho gaya. ID: <code>{pid}</code>", parse_mode="HTML")

    if st == "c_code":
        context.user_data["cc"] = txt.upper()
        context.user_data["st"] = "c_pct"
        return await msg.reply_text("Discount percent (1-90):")

    if st == "c_pct":
        if not txt.isdigit() or not 1 <= int(txt) <= 90:
            return await msg.reply_text("1 se 90 ke beech number bhejo.")
        context.user_data["cp"] = int(txt)
        context.user_data["st"] = "c_uses"
        return await msg.reply_text("Max uses (0 = unlimited):")

    if st == "c_uses":
        if not txt.isdigit():
            return await msg.reply_text("Number bhejo.")
        q("INSERT OR REPLACE INTO coupons(code,percent,max_uses,used,active) VALUES(?,?,?,0,1)",
          (context.user_data["cc"], context.user_data["cp"], int(txt)))
        code = context.user_data["cc"]
        for k in ("st", "cc", "cp"):
            context.user_data.pop(k, None)
        return await msg.reply_text(f"✅ Coupon <code>{code}</code> ban gaya.", parse_mode="HTML")

    if st == "bal_uid":
        if not txt.lstrip("-").isdigit():
            return await msg.reply_text("User ID number bhejo.")
        context.user_data["bu"] = int(txt)
        context.user_data["st"] = "bal_amt"
        return await msg.reply_text("Amount (₹, minus ke liye -50):")

    if st == "bal_amt":
        if not txt.lstrip("-").isdigit():
            return await msg.reply_text("Number bhejo.")
        amt, uid = int(txt), context.user_data["bu"]
        q("UPDATE users SET balance=balance+? WHERE uid=?", (amt, uid))
        for k in ("st", "bu"):
            context.user_data.pop(k, None)
        await msg.reply_text(f"✅ ₹{amt} uid <code>{uid}</code> me adjust.", parse_mode="HTML")
        try:
            await context.bot.send_message(uid, f"💰 Balance update: ₹{amt}")
        except Exception:
            pass
        return

    if st == "bc":
        context.user_data.pop("st", None)
        rows = q("SELECT uid FROM users")
        sent = 0
        for r in rows:
            try:
                await context.bot.copy_message(r["uid"], msg.chat_id, msg.message_id)
                sent += 1
                await asyncio.sleep(0.05)
            except Exception:
                pass
        return await msg.reply_text(f"📢 Broadcast done: {sent}/{len(rows)}")

def fam_verify(body: bytes, sig: str) -> bool:
    if not sig or not FAM_KEY:
        return False
    exp = hmac.new(FAM_KEY.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(exp, sig.strip())

class HookHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"fam-hook up")

    def do_POST(self):
        if self.path.rstrip("/") != HOOK_PATH:
            self.send_response(404); self.end_headers(); return
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        if not fam_verify(body, self.headers.get("X-FamGateway-Signature", "")):
            self.send_response(401); self.end_headers(); self.wfile.write(b"bad sig"); return
        try:
            d = json.loads(body)
        except Exception:
            self.send_response(400); self.end_headers(); return
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")

        fg_id = d.get("order_id")
        if d.get("event") != "payment.success" or not fg_id:
            return
        o = q("SELECT * FROM orders WHERE gateway_ref=?", (fg_id,), one=True)
        if not o or o["status"] == "delivered":
            return
        q("UPDATE orders SET status='paid', method='fam', utr=? WHERE id=?", (d.get("utr"), o["id"]))
        asyncio.run_coroutine_threadsafe(deliver(APPLICATION.bot, o["id"]), LOOP)

def start_hook():
    if not PUBLIC_URL:
        return
    srv = HTTPServer(("0.0.0.0", PORT), HookHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    logging.info(f"FamGateway webhook: {PUBLIC_URL}{HOOK_PATH}")

async def post_init(app):
    global LOOP, BOT_USERNAME, APPLICATION
    LOOP = asyncio.get_running_loop()
    APPLICATION = app
    me = await app.bot.get_me()
    BOT_USERNAME = me.username
    await app.bot.set_my_commands([
        BotCommand("start", "Start"), BotCommand("id", "My ID"),
        BotCommand("products", "Products"), BotCommand("orders", "My orders")])
    start_hook()
    logging.info(f"@{BOT_USERNAME} up")

def main():
    asyncio.set_event_loop(asyncio.new_event_loop())
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("products", products))
    app.add_handler(CommandHandler("orders", my_orders))
    app.add_handler(CommandHandler("coupon", cmd_coupon))

    app.add_handler(CallbackQueryHandler(cb_recheck, pattern=r"^recheck$"))
    app.add_handler(CallbackQueryHandler(back_prod, pattern=r"^back_prod$"))
    app.add_handler(CallbackQueryHandler(noop, pattern=r"^noop$"))
    app.add_handler(CallbackQueryHandler(category_view, pattern=r"^cat:"))
    app.add_handler(CallbackQueryHandler(product_view, pattern=r"^p:"))
    app.add_handler(CallbackQueryHandler(coupon_start, pattern=r"^cp:"))
    app.add_handler(CallbackQueryHandler(buy, pattern=r"^buy:"))
    app.add_handler(CallbackQueryHandler(cancel, pattern=r"^cancel:"))
    app.add_handler(CallbackQueryHandler(pay_balance, pattern=r"^paybal:"))
    app.add_handler(CallbackQueryHandler(pay_fam, pattern=r"^fam:"))
    app.add_handler(CallbackQueryHandler(famchk, pattern=r"^famchk:"))
    app.add_handler(CallbackQueryHandler(pay_stars, pattern=r"^star:"))
    app.add_handler(CallbackQueryHandler(pay_rzp, pattern=r"^rzp:"))
    app.add_handler(CallbackQueryHandler(approve, pattern=r"^apv:"))
    app.add_handler(CallbackQueryHandler(revert, pattern=r"^rev:"))
    app.add_handler(CallbackQueryHandler(adm_route, pattern=r"^adm:"))
    app.add_handler(CallbackQueryHandler(prod_toggle, pattern=r"^pt:"))
    app.add_handler(CallbackQueryHandler(prod_del, pattern=r"^pdel:"))
    app.add_handler(CallbackQueryHandler(p_cat, pattern=r"^pc:"))

    app.add_handler(PreCheckoutQueryHandler(precheckout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, stars_paid))

    app.add_handler(MessageHandler(filters.Regex(r"^🛒 Products$"), products))
    app.add_handler(MessageHandler(filters.Regex(r"^👤 Profile$"), profile))
    app.add_handler(MessageHandler(filters.Regex(r"^📦 Orders$"), my_orders))
    app.add_handler(MessageHandler(filters.Regex(r"^🎟 Coupon$"), cmd_coupon))
    app.add_handler(MessageHandler(filters.Regex(r"^ℹ️ Support$"), support))
    app.add_handler(MessageHandler(filters.Regex(r"^⚙️ Admin Panel$"), admin_panel))

    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, router))

    logging.info("Bot polling start...")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)

if __name__ == "__main__":
    main()
