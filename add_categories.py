from pathlib import Path

p = Path("main.py")
s = p.read_text()

def rep(old, new, name):
    global s
    if s.count(old) != 1:
        raise SystemExit(f"STOP: {name} match count = {s.count(old)}")
    s = s.replace(old, new, 1)

rep(
'''    con.executescript(SCHEMA)
    con.commit()
''',
'''    con.executescript(SCHEMA)
    con.commit()
    try:
        con.execute("ALTER TABLE products ADD COLUMN category TEXT DEFAULT 'Other'")
        con.commit()
    except sqlite3.OperationalError:
        pass
''', "database")

a = s.index("async def products(update, context):")
b = s.index("\nasync def product_view(", a)
s = s[:a] + '''async def products(update, context):
    if not await guard(update, context):
        return
    rows = q("SELECT category, COUNT(*) AS total FROM products WHERE active=1 GROUP BY category")
    kb = []
    for cat in ("Apps", "Tools", "Games", "Other"):
        count = next((r["total"] for r in rows if r["category"] == cat), 0)
        kb.append([InlineKeyboardButton(f"{cat} ({count})", callback_data=f"cat:{cat}")])
    await update.effective_message.reply_text(
        "<b>🛒 Product Categories</b>\\nCategory choose karo:",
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
    kb.append([InlineKeyboardButton("🔙 Categories", callback_data="back_prod")])
    await qq.message.edit_text(f"<b>🛍 {cat}</b>\\nProducts choose karo:",
                               parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))
''' + s[b:], "customer categories")

rep(
'''    txt = (f"<b>{p['name']}</b>\\n\\n{p['descr'] or '—'}\\n\\n💰 Price: <b>₹{p['price']}</b>\\n"
           f"📦 Stock: {stock}\\n🛡 Lifetime license included")
''',
'''    txt = (f"<b>{p['name']}</b>\\n📂 Category: {p['category'] or 'Other'}\\n\\n"
           f"{p['descr'] or '—'}\\n\\n💰 Price: <b>₹{p['price']}</b>\\n"
           f"📦 Stock: {stock}\\n🛡 Lifetime license included")
''', "product details")

a = s.index("async def back_prod(update, context):")
b = s.index("\nasync def coupon_start(", a)
s = s[:a] + '''async def back_prod(update, context):
    qq = update.callback_query
    await qq.answer()
    rows = q("SELECT category, COUNT(*) AS total FROM products WHERE active=1 GROUP BY category")
    kb = []
    for cat in ("Apps", "Tools", "Games", "Other"):
        count = next((r["total"] for r in rows if r["category"] == cat), 0)
        kb.append([InlineKeyboardButton(f"{cat} ({count})", callback_data=f"cat:{cat}")])
    await qq.message.edit_text("<b>🛒 Product Categories</b>",
                               parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))
''' + s[b:], "back button")

rep(
'''    elif st == "add_name":
        context.user_data.update(st="add_price", name=t)
        await msg.reply_text("1️⃣ Price (sirf number):")
''',
'''    elif st == "add_name":
        context.user_data.update(st="add_category", name=t)
        await msg.reply_text("Category bhejo: Apps, Tools, Games ya Other")
    elif st == "add_category":
        cat = t.strip().title()
        if cat not in ("Apps", "Tools", "Games", "Other"):
            return await msg.reply_text("Apps, Tools, Games ya Other bhejo.")
        context.user_data.update(st="add_price", category=cat)
        await msg.reply_text("Price (sirf number):")
''', "admin category step")

rep(
'''        q("INSERT INTO products(name,price,descr,file_id,stock) VALUES(?,?,?,?,?)",
          (d["name"], d["price"], d["descr"], d.get("file"), int(t)))
''',
'''        q("INSERT INTO products(name,price,descr,file_id,stock,category) VALUES(?,?,?,?,?,?)",
          (d["name"], d["price"], d["descr"], d.get("file"), int(t), d.get("category", "Other")))
''', "save category")

rep(
'''    a.add_handler(CallbackQueryHandler(product_view, pattern="^p:"))
''',
'''    a.add_handler(CallbackQueryHandler(category_view, pattern="^cat:"))
    a.add_handler(CallbackQueryHandler(product_view, pattern="^p:"))
''', "callback registration")

p.write_text(s)
print("Category feature added.")
