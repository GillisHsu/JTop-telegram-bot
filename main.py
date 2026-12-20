import os
import json
import html
import asyncio
import gspread
import cloudinary
import cloudinary.uploader
import cloudinary.api
from aiohttp import web
from oauth2client.service_account import ServiceAccountCredentials
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
    CallbackQueryHandler,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler

# ========== 1. 初始化與環境變數 ==========
TOKEN = os.environ["BOT_TOKEN"]
GOOGLE_KEY_JSON = os.environ["GOOGLE_KEY"]
WEBHOOK_URL = os.environ["WEBHOOK_URL"].rstrip("/")
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]
PORT = int(os.environ.get("PORT", "10000"))
WEBHOOK_PATH = "/telegram/webhook"

SHEET_NAME = os.environ.get("SHEET_NAME", "JTop-telegram-bot")
SUPPLIER_SHEET_NAME = os.environ.get("SUPPLIER_SHEET_NAME", "Supplier")
ONDUTY_SHEET_NAME = os.environ.get("ONDUTY_SHEET_NAME", "On-duty")

cloudinary.config(
    cloud_name=os.environ["CLOUDINARY_CLOUD_NAME"],
    api_key=os.environ["CLOUDINARY_API_KEY"],
    api_secret=os.environ["CLOUDINARY_API_SECRET"],
    secure=True,
)

scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
creds = ServiceAccountCredentials.from_json_keyfile_dict(json.loads(GOOGLE_KEY_JSON), scope)
client = gspread.authorize(creds)
spreadsheet = client.open(SHEET_NAME)
supplier_sheet = spreadsheet.worksheet(SUPPLIER_SHEET_NAME)
onduty_sheet = spreadsheet.worksheet(ONDUTY_SHEET_NAME)

user_state = {}
supplier_cache = []
onduty_cache = []

# ========== 2. 雙分頁快取同步 ==========
def refresh_cache():
    global supplier_cache, onduty_cache
    try:
        raw_supplier = supplier_sheet.get_all_records()
        supplier_cache = [r for r in raw_supplier if str(r.get("supplier", "")).strip()]

        raw_onduty = onduty_sheet.get_all_records()
        onduty_cache = [
            {str(k).strip().lower(): v for k, v in r.items()}
            for r in raw_onduty
            if str(r.get("keyword", "") or r.get("supplier", "")).strip()
        ]
        print(f"✨ 緩存同步成功：Supplier {len(supplier_cache)} 筆 / On-duty {len(onduty_cache)} 筆")
    except Exception as e:
        print(f"❌ 同步失敗: {e}")

def find_in_supplier_cache(name):
    n = str(name).strip().lower()
    for i, row in enumerate(supplier_cache, start=2):
        if str(row.get("supplier", "")).strip().lower() == n:
            return i, row
    return None, None

refresh_cache()

# ========== 3. 鍵盤 ==========
def get_main_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ 新增", callback_data='m_add'),
         InlineKeyboardButton("🛠️ 進階管理", callback_data='m_admin_menu')],
        [InlineKeyboardButton("🚫 終止目前流程", callback_data='m_cancel'),
         InlineKeyboardButton("🔄 刷新資料", callback_data='m_ref')]
    ])

def get_admin_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📝 更換名稱", callback_data='m_en_hint'),
         InlineKeyboardButton("🖼️ 更換圖片", callback_data='m_ep_hint')],
        [InlineKeyboardButton("✍️ 更換備註", callback_data='m_ei_hint'),
         InlineKeyboardButton("🗑️ 刪除遊戲商", callback_data='m_del_hint')],
        [InlineKeyboardButton("🚫 終止目前流程", callback_data='m_cancel'),
         InlineKeyboardButton("⬅️ 返回主選單", callback_data='m_main_menu')]
    ])

# ========== 4. 指令定義區 ==========
HELP_TEXT = (
    "<b>📖 機器人使用說明書</b>\n\n"
    "你可以點擊選單按鈕操作，或是輸入指令操作。\n\n"
    "📌 <b>通用指令</b>\n"
    "/start - 開啟主選單\n"
    "/help - 顯示此說明\n"
    "/cancel - 終止目前流程\n"
    "/refresh - 同步雲端資料\n\n"
    "🛠️ <b>快速操作指令</b>\n"
    "/add [名稱] - 啟動新增遊戲商流程\n"
    "/supplier [關鍵字] - 快速搜尋遊戲商\n\n"
    "⚙️ <b>進階管理</b>\n"
    "/delete [名稱] - 刪除該筆資料與圖檔\n"
    "/editname [名稱] - 修改替換名稱\n"
    "/editinfo [名稱] - 修改替換備註\n"
    "/editphoto [名稱] - 啟動換圖流程"
)

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.callback_query.message if update.callback_query else update.message
    await msg.reply_text(HELP_TEXT, reply_markup=get_main_keyboard(), parse_mode='HTML')

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await help_cmd(update, context)

async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_state.pop(update.effective_chat.id, None)
    await update.message.reply_text("🚫 已終止目前所有流程。")

async def refresh_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    refresh_cache()
    await update.message.reply_text("✅ 已成功同步雲端快取資料！")

async def add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_state[update.effective_chat.id] = {"mode": "add"}
    await update.message.reply_text("📸 請傳送「遊戲商群組圖片」來開始新增流程：")

async def supplier_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    kw = " ".join(context.args).strip()
    if not kw:
        return await update.message.reply_text("用法: /supplier [關鍵字]")
    await perform_search(update, kw)

async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name, uid = " ".join(context.args).strip(), update.effective_chat.id
    if name:
        idx, _ = find_in_supplier_cache(name)
        if idx:
            supplier_sheet.delete_rows(idx)
            try:
                cloudinary.uploader.destroy(f"supplier_bot/{name}")
            except Exception:
                pass
            refresh_cache()
            await update.message.reply_text(f"🗑️ 已刪除 {html.escape(name)}", parse_mode='HTML')
        else:
            await update.message.reply_text(f"❌ 找不到「{name}」")
    else:
        user_state[uid] = {"mode": "del_process"}
        await update.message.reply_text("🗑️ <b>刪除流程</b>\n請輸入要刪除的遊戲商：", parse_mode='HTML')

async def editname_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name, uid = " ".join(context.args).strip(), update.effective_chat.id
    if name:
        idx, _ = find_in_supplier_cache(name)
        if idx:
            user_state[uid] = {"mode": "en_step2", "old_name": name}
            await update.message.reply_text(f"🔍 找到【{name}】\n請輸入「新名稱」：")
        else:
            await update.message.reply_text(f"❌ 找不到「{name}」")
    else:
        user_state[uid] = {"mode": "en_step1"}
        await update.message.reply_text("📝 <b>修改名稱</b>\n請輸入要更換名稱的遊戲商：", parse_mode='HTML')

async def editinfo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name, uid = " ".join(context.args).strip(), update.effective_chat.id
    if name:
        idx, row = find_in_supplier_cache(name)
        if idx:
            user_state[uid] = {"mode": "ei_step2", "name": name, "idx": idx}
            info = html.escape(str(row.get('info', '無')))
            await update.message.reply_text(
                f"🔎 <b>找到遊戲商：【{html.escape(name)}】</b>\n"
                f"📝 目前備註：<code>{info}</code>\n\n"
                f"👆 <b>請直接輸入「新備註」內容並送出：</b>",
                parse_mode='HTML'
            )
        else:
            await update.message.reply_text(f"❌ 找不到「{name}」")
    else:
        user_state[uid] = {"mode": "ei_step1"}
        await update.message.reply_text("✍️ <b>修改備註</b>\n請輸入要更換備註的遊戲商：", parse_mode='HTML')

async def editphoto_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name, uid = " ".join(context.args).strip(), update.effective_chat.id
    if name:
        idx, _ = find_in_supplier_cache(name)
        if idx:
            user_state[uid] = {"mode": "edit_photo_process", "name": name}
            await update.message.reply_text(f"📸 找到【{name}】，請直接傳送「新群組圖片」：")
        else:
            await update.message.reply_text(f"❌ 找不到「{name}」")
    else:
        user_state[uid] = {"mode": "ep_process"}
        await update.message.reply_text("🖼️ <b>更換圖片</b>\n請輸入要更換圖片的遊戲商：", parse_mode='HTML')

# ========== 5. 搜尋與訊息處理核心 ==========
async def perform_search(update, kw):
    q = str(kw).strip().lower()

    # 1. 優先搜尋 On-duty 分頁（值班常用語，套用點選複製格式）
    onduty_hits = [
        r for r in onduty_cache
        if q in str(r.get("keyword", "") or r.get("supplier", "")).strip().lower()
    ]
    if onduty_hits:
        r = onduty_hits[0]
        title = html.escape(str(r.get("title") or r.get("keyword") or r.get("supplier") or "值班常用語").strip())
        content = str(r.get("content") or r.get("info") or "").strip()
        lines = [f"<code>{html.escape(line.strip())}</code>" for line in content.splitlines() if line.strip()]
        body = "\n\n".join(lines) if lines else "<code>無內容</code>"
        text = f"📋 <b>{title}</b> (點擊文字可複製)\n\n{body}"
        return await update.message.reply_text(text, parse_mode='HTML')

    # 2. 再搜尋 Supplier 分頁（遊戲商）
    res = [r for r in supplier_cache if q in str(r.get("supplier", "")).strip().lower()]
    if not res:
        return await update.message.reply_text(f"❌ 找不到與「{kw}」相關的資料")

    if len(res) > 1:
        btns = [[InlineKeyboardButton(r['supplier'], callback_data=f"v_{r['supplier']}")] for r in res]
        await update.message.reply_text(
            f"🔍 找到 {len(res)} 筆相似結果，請選擇：",
            reply_markup=InlineKeyboardMarkup(btns)
        )
        return

    r = res[0]
    supplier_name = str(r.get("supplier", ""))
    info_text = str(r.get("info", "") or "無")
    image_url = str(r.get("image_url", "") or "")
    final_text = f"🎮 <b>遊戲商：</b>{html.escape(supplier_name)}\n📝 <b>備註：</b>{html.escape(info_text)}"

    try:
        if image_url.startswith("http"):
            await update.message.reply_photo(photo=image_url, caption=final_text, parse_mode='HTML')
        else:
            await update.message.reply_text(final_text, parse_mode='HTML')
    except Exception as e:
        print(f"發送失敗: {e}")
        await update.message.reply_text(f"🎮 {supplier_name}\n📝 {info_text}")

async def handle_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid, msg = update.effective_chat.id, update.message
    if not msg:
        return

    if msg.photo and uid in user_state:
        st = user_state[uid]
        path = f"/tmp/{uid}.jpg"
        await (await context.bot.get_file(msg.photo[-1].file_id)).download_to_drive(path)
        if st["mode"] == "add":
            user_state[uid]["path"] = path
            await msg.reply_text("✍️ 請輸入新遊戲商名稱：")
        elif st["mode"] == "edit_photo_process":
            cloudinary.uploader.upload(
                path, folder="supplier_bot", public_id=st["name"], display_name=st["name"], overwrite=True
            )
            user_state.pop(uid)
            await msg.reply_text(f"✅ 【{st['name']}】群組圖片更新完成！")
        return

    if msg.text:
        txt = msg.text.strip()
        if txt.startswith('/'):
            return

        if uid in user_state:
            st = user_state[uid]
            if st["mode"] == "add":
                if "name" not in st:
                    if find_in_supplier_cache(txt)[0]:
                        return await msg.reply_text("⚠️ 名稱已存在")
                    user_state[uid]["name"] = txt
                    await msg.reply_text(f"📝 請輸入【{txt}】的備註：")
                else:
                    res = cloudinary.uploader.upload(
                        st["path"], folder="supplier_bot", public_id=st["name"], display_name=st["name"]
                    )
                    supplier_sheet.append_row([st["name"], res["secure_url"], txt])
                    refresh_cache()
                    user_state.pop(uid)
                    await msg.reply_text("✅ 新增成功！")
            elif st["mode"] == "en_step1":
                idx, _ = find_in_supplier_cache(txt)
                if idx:
                    user_state[uid] = {"mode": "en_step2", "old_name": txt}
                    await msg.reply_text(f"🔍 找到【{txt}】，請輸入「新名稱」：")
                else:
                    await msg.reply_text("❌ 找不到此遊戲商，請重新輸入：")
            elif st["mode"] == "en_step2":
                old_name = st["old_name"]
                idx, _ = find_in_supplier_cache(old_name)
                if not idx:
                    user_state.pop(uid, None)
                    return await msg.reply_text("❌ 找不到原遊戲商，流程已取消。")
                supplier_sheet.update_cell(idx, 1, txt)
                try:
                    cloudinary.uploader.rename(f"supplier_bot/{old_name}", f"supplier_bot/{txt}", overwrite=True)
                    cloudinary.api.update(f"supplier_bot/{txt}", display_name=txt)
                    new_url = f"https://res.cloudinary.com/{os.environ['CLOUDINARY_CLOUD_NAME']}/image/upload/supplier_bot/{txt}"
                    supplier_sheet.update_cell(idx, 2, new_url)
                except Exception:
                    pass
                refresh_cache()
                user_state.pop(uid)
                await msg.reply_text(f"✅ 已將名稱改為【{txt}】")
            elif st["mode"] == "ei_step1":
                idx, row = find_in_supplier_cache(txt)
                if idx:
                    user_state[uid] = {"mode": "ei_step2", "name": txt, "idx": idx}
                    await msg.reply_text(
                        f"🔎 <b>找到【{html.escape(txt)}】</b>\n目前備註：<code>{html.escape(str(row.get('info', '無')))}</code>\n\n👆 請輸入新備註：",
                        parse_mode='HTML'
                    )
                else:
                    await msg.reply_text("❌ 找不到此遊戲商，請重新輸入：")
            elif st["mode"] == "ei_step2":
                supplier_sheet.update_cell(st["idx"], 3, txt)
                refresh_cache()
                user_state.pop(uid)
                await msg.reply_text(
                    f"✅ 備註更新成功！\n【{html.escape(st['name'])}】的新備註為：\n<code>{html.escape(txt)}</code>",
                    parse_mode='HTML'
                )
            elif st["mode"] == "del_process":
                idx, _ = find_in_supplier_cache(txt)
                if idx:
                    supplier_sheet.delete_rows(idx)
                    try:
                        cloudinary.uploader.destroy(f"supplier_bot/{txt}")
                    except Exception:
                        pass
                    refresh_cache()
                    user_state.pop(uid)
                    await msg.reply_text(f"🗑️ 已刪除 {txt}")
                else:
                    await msg.reply_text("❌ 找不到此遊戲商")
            elif st["mode"] == "ep_process":
                idx, _ = find_in_supplier_cache(txt)
                if idx:
                    user_state[uid] = {"mode": "edit_photo_process", "name": txt}
                    await msg.reply_text(f"📸 找到【{txt}】，請傳送新群組圖片：")
                else:
                    await msg.reply_text("❌ 找不到此遊戲商")
        else:
            await perform_search(update, txt)

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid, data = query.message.chat_id, query.data

    if data == 'm_cancel':
        user_state.pop(uid, None)
        await query.message.reply_text("🚫 已終止目前流程。")
    elif data == 'm_admin_menu':
        await query.edit_message_text("🛠️ <b>進階管理模式</b>", reply_markup=get_admin_keyboard(), parse_mode='HTML')
    elif data == 'm_main_menu':
        await query.edit_message_text(HELP_TEXT, reply_markup=get_main_keyboard(), parse_mode='HTML')
    elif data == 'm_add':
        user_state[uid] = {"mode": "add"}
        await query.message.reply_text("📸 請傳送遊戲商群組圖片：")
    elif data == 'm_en_hint':
        user_state[uid] = {"mode": "en_step1"}
        await query.message.reply_text("📝 <b>修改名稱</b>\n請輸入要更換名稱的遊戲商：", parse_mode='HTML')
    elif data == 'm_ei_hint':
        user_state[uid] = {"mode": "ei_step1"}
        await query.message.reply_text("✍️ <b>修改備註</b>\n請輸入要更換備註的遊戲商", parse_mode='HTML')
    elif data == 'm_ep_hint':
        user_state[uid] = {"mode": "ep_process"}
        await query.message.reply_text("🖼️ <b>更換圖片</b>\n請輸入要更換圖片的遊戲商", parse_mode='HTML')
    elif data == 'm_del_hint':
        user_state[uid] = {"mode": "del_process"}
        await query.message.reply_text("🗑️ <b>刪除流程</b>\n請輸入要刪除的遊戲商", parse_mode='HTML')
    elif data == 'm_ref':
        refresh_cache()
        await query.message.reply_text("✅ 已成功同步雲端快取資料！")
    elif data.startswith('v_'):
        _, row = find_in_supplier_cache(data[2:])
        if row:
            await query.message.reply_photo(
                photo=row["image_url"],
                caption=f"🎮 {row['supplier']}\n📝 {row['info']}"
            )

# ========== 6. Webhook + 健康檢查伺服器 ==========
def build_ptb_app():
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CommandHandler("refresh", refresh_cmd))
    app.add_handler(CommandHandler("add", add_cmd))
    app.add_handler(CommandHandler("supplier", supplier_cmd))
    app.add_handler(CommandHandler("delete", delete_cmd))
    app.add_handler(CommandHandler("editname", editname_cmd))
    app.add_handler(CommandHandler("editinfo", editinfo_cmd))
    app.add_handler(CommandHandler("editphoto", editphoto_cmd))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.PHOTO, handle_all))
    return app

async def main():
    ptb_app = build_ptb_app()

    async def health(request):
        return web.Response(text="OK", status=200)

    async def webhook(request):
        secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
        if secret != WEBHOOK_SECRET:
            return web.Response(status=403, text="Forbidden")
        data = await request.json()
        update = Update.de_json(data, ptb_app.bot)
        await ptb_app.process_update(update)
        return web.Response(text="OK", status=200)

    web_app = web.Application()
    web_app.router.add_get("/", health)
    web_app.router.add_head("/", health)
    web_app.router.add_get("/health", health)
    web_app.router.add_head("/health", health)
    web_app.router.add_post(WEBHOOK_PATH, webhook)

    scheduler = AsyncIOScheduler(timezone="Asia/Taipei")
    scheduler.add_job(refresh_cache, "interval", hours=6)

    await ptb_app.initialize()
    await ptb_app.bot.set_webhook(
        url=f"{WEBHOOK_URL}{WEBHOOK_PATH}",
        secret_token=WEBHOOK_SECRET,
        drop_pending_updates=True,
    )
    await ptb_app.start()
    scheduler.start()

    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"🌐 Webhook 啟動於 Port {PORT} -> {WEBHOOK_URL}{WEBHOOK_PATH}")

    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        scheduler.shutdown(wait=False)
        await runner.cleanup()
        await ptb_app.stop()
        await ptb_app.shutdown()

if __name__ == "__main__":
    asyncio.run(main())
