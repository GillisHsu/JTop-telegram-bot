import asyncio
import html
import io
import json
import os
import re
import time

from aiohttp import web
import cloudinary
import cloudinary.api
import cloudinary.uploader
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ================= 1. 環境變數與初始化 =================
BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
GOOGLE_KEY_JSON = os.environ["GOOGLE_KEY"]
WEBHOOK_URL = os.environ["WEBHOOK_URL"].strip().rstrip("/")
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"].strip()
WEBHOOK_PATH = "/telegram/webhook"
PORT = int(os.environ.get("PORT", "10000"))

SHEET_NAME = os.environ.get("SHEET_NAME", "JTop-telegram-bot").strip()
SUPPLIER_SHEET_NAME = os.environ.get("SUPPLIER_SHEET_NAME", "Supplier").strip()
ONDUTY_SHEET_NAME = os.environ.get("ONDUTY_SHEET_NAME", "On-duty").strip()
CLOUDINARY_FOLDER = os.environ.get("CLOUDINARY_FOLDER", "supplier_bot").strip().strip("/")
CACHE_TTL_SECONDS = int(os.environ.get("CACHE_TTL_SECONDS", "60"))

cloudinary.config(
    cloud_name=os.environ["CLOUDINARY_CLOUD_NAME"].strip(),
    api_key=os.environ["CLOUDINARY_API_KEY"].strip(),
    api_secret=os.environ["CLOUDINARY_API_SECRET"].strip(),
    secure=True,
)

SCOPE = [
    "https://spreadsheets.google.com/feeds",
    "https://www.googleapis.com/auth/drive",
]
creds = ServiceAccountCredentials.from_json_keyfile_dict(json.loads(GOOGLE_KEY_JSON), SCOPE)
client = gspread.authorize(creds)
spreadsheet = client.open(SHEET_NAME)
supplier_sheet = spreadsheet.worksheet(SUPPLIER_SHEET_NAME)
onduty_sheet = spreadsheet.worksheet(ONDUTY_SHEET_NAME)

user_state: dict[int, dict] = {}
supplier_cache: list[dict] = []
onduty_cache: list[dict] = []
last_cache_sync: float = 0.0

BOT_COMMANDS = [
    BotCommand("start", "開啟主選單與說明書"),
    BotCommand("help", "顯示使用說明書"),
    BotCommand("cancel", "終止目前流程"),
    BotCommand("refresh", "強制同步雙分頁快取"),
    BotCommand("add", "新增遊戲商"),
    BotCommand("supplier", "查詢遊戲商"),
    BotCommand("delete", "刪除遊戲商"),
    BotCommand("editname", "修改遊戲商名稱"),
    BotCommand("editinfo", "修改遊戲商備註"),
    BotCommand("editphoto", "更換遊戲商圖片"),
    BotCommand("duty_add", "新增值班常用語"),
    BotCommand("duty_edit", "編輯值班常用語"),
    BotCommand("duty_del", "刪除值班常用語"),
]


# ================= 2. 雙分頁快取與工具函式 =================
def sanitize_public_id(name: str) -> str:
    cleaned = re.sub(r"[\\/\s]+", "_", name.strip())
    cleaned = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]", "", cleaned)
    return cleaned or "item"


def build_public_id(name: str) -> str:
    suffix = f"{int(time.time())}"
    return f"{CLOUDINARY_FOLDER}/{sanitize_public_id(name)}_{suffix}"


def extract_public_id_from_url(url: str) -> str:
    if not url or "res.cloudinary.com" not in url:
        return ""
    try:
        path = url.split("/upload/", 1)[1]
        path = re.sub(r"^v\d+/", "", path)
        return path.rsplit(".", 1)[0]
    except Exception:
        return ""


def refresh_cache() -> None:
    global supplier_cache, onduty_cache, last_cache_sync
    try:
        raw_supplier = supplier_sheet.get_all_records()
        supplier_cache = [
            {str(k).strip().lower(): v for k, v in r.items()}
            for r in raw_supplier
            if str(r.get("supplier", "")).strip()
        ]

        raw_onduty = onduty_sheet.get_all_records()
        onduty_cache = [
            {str(k).strip().lower(): v for k, v in r.items()}
            for r in raw_onduty
            if str(r.get("keyword", "")).strip()
        ]
        last_cache_sync = time.monotonic()
        print(
            f"✨ 緩存同步成功：Supplier {len(supplier_cache)} 筆 / "
            f"On-duty {len(onduty_cache)} 筆"
        )
    except Exception as e:
        print(f"❌ 同步失敗: {e}")


def ensure_cache_fresh(force: bool = False) -> None:
    if force or (time.monotonic() - last_cache_sync) >= CACHE_TTL_SECONDS:
        refresh_cache()


def find_in_supplier_cache(name: str):
    ensure_cache_fresh()
    target = str(name).strip().lower()
    exact = []
    partial = []
    for idx, row in enumerate(supplier_cache, start=2):
        sup = str(row.get("supplier", "")).strip().lower()
        if sup == target:
            exact.append((idx, row))
        elif target and target in sup:
            partial.append((idx, row))
    return exact or partial


def find_in_onduty_cache(keyword: str):
    ensure_cache_fresh()
    target = str(keyword).strip().lower()
    for idx, row in enumerate(onduty_cache, start=2):
        kw = str(row.get("keyword", "")).strip().lower()
        if kw == target or (target and target in kw):
            return idx, row
    return None, None


def format_copyable_lines(content: str) -> str:
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if not lines:
        return "（無內容）"
    return "\n\n".join(f"<code>{html.escape(line)}</code>" for line in lines)


def format_onduty_reply(keyword: str, content: str) -> str:
    body = format_copyable_lines(content)
    return f"📋 <b>{html.escape(keyword)}</b>（點擊單行可複製）\n\n{body}"


def get_main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            ["新增遊戲商", "遊戲商管理"],
            ["值班常用語管理", "終止目前流程"],
        ],
        resize_keyboard=True,
    )


def get_onduty_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            ["➕ 新增常用語", "✏️ 編輯常用語"],
            ["🗑️ 刪除常用語", "⛔ 終止目前流程"],
            ["⬅️ 返回主選單"],
        ],
        resize_keyboard=True,
    )


def get_advanced_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            ["🗑️ 刪除遊戲商", "✏️ 改名稱"],
            ["📝 改備註", "🖼️ 換圖片"],
            ["⛔ 終止目前流程", "⬅️ 返回主選單"],
        ],
        resize_keyboard=True,
    )


def get_flow_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("⛔ 終止流程", callback_data="cancel_flow")]]
    )


# ================= 3. 說明書與通用指令 =================
HELP_TEXT = (
    "<b>📖 機器人使用說明書</b>\n"
    "你可以點擊下方選單按鈕操作，或輸入 / 查看指令（資料會自動定時同步）。\n\n"
    "<b>📌 通用指令</b>\n"
    "/start 或 /help - 顯示此說明與主選單\n"
    "/cancel - 終止目前流程\n"
    "/refresh - 手動強制同步 Supplier 與 On-duty 快取\n\n"
    "<b>🎮 遊戲商管理（分頁：Supplier）</b>\n"
    "/add [名稱] - 新增（名稱 → 群組圖片 → 備註）\n"
    "/supplier [關鍵字] - 搜尋遊戲商\n"
    "/delete [名稱] - 刪除遊戲商與圖檔\n"
    "/editname [名稱] - 修改遊戲商名稱\n"
    "/editinfo [名稱] - 修改遊戲商備註\n"
    "/editphoto [名稱] - 更換遊戲商圖片\n\n"
    "<b>📝 值班常用語（分頁：On-duty）</b>\n"
    "直接輸入關鍵字 - 查詢並逐行點選複製常用語\n"
    "/duty_add [關鍵字] - 新增常用語\n"
    "/duty_edit [關鍵字] - 編輯常用語內容（會顯示原內容可複製）\n"
    "/duty_del [關鍵字] - 刪除常用語"
)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    await context.bot.send_message(
        chat_id=uid,
        text=HELP_TEXT,
        reply_markup=get_main_keyboard(),
        parse_mode="HTML",
    )


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await help_cmd(update, context)


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    user_state.pop(uid, None)
    await context.bot.send_message(
        chat_id=uid,
        text="⛔ 已終止目前流程。",
        reply_markup=ReplyKeyboardRemove(),
    )


async def refresh_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    ensure_cache_fresh(force=True)
    await context.bot.send_message(
        chat_id=uid,
        text=f"🔄 已同步：Supplier {len(supplier_cache)} 筆 / On-duty {len(onduty_cache)} 筆",
    )


# ================= 4. Supplier 指令（A: supplier, B: image_url, C: info） =================
async def add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    name = " ".join(context.args).strip()
    if name:
        user_state[uid] = {"flow": "supplier", "action": "add", "step": "photo", "name": name}
        await context.bot.send_message(
            chat_id=uid,
            text=f"已記錄遊戲商名稱：<b>{html.escape(name)}</b>\n📷 請傳送遊戲商群組圖片：",
            reply_markup=get_flow_cancel_keyboard(),
            parse_mode="HTML",
        )
    else:
        user_state[uid] = {"flow": "supplier", "action": "add", "step": "name"}
        await context.bot.send_message(
            chat_id=uid,
            text="✍️ 請先輸入新遊戲商名稱：",
            reply_markup=get_flow_cancel_keyboard(),
        )


async def supplier_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    kw = " ".join(context.args).strip()
    if not kw:
        await context.bot.send_message(chat_id=uid, text="用法：/supplier [關鍵字]")
        return
    await send_supplier_result(context, uid, kw)


async def send_supplier_result(context: ContextTypes.DEFAULT_TYPE, uid: int, kw: str) -> None:
    matches = find_in_supplier_cache(kw)
    if not matches:
        await context.bot.send_message(
            chat_id=uid,
            text=f"❌ 找不到遊戲商「{html.escape(kw)}」",
            parse_mode="HTML",
        )
        return

    if len(matches) > 1:
        buttons = [
            [
                InlineKeyboardButton(
                    str(row.get("supplier", "")),
                    callback_data=f"sup:{idx}",
                )
            ]
            for idx, row in matches[:10]
        ]
        await context.bot.send_message(
            chat_id=uid,
            text="請選擇遊戲商：",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    _, row = matches[0]
    await reply_supplier_row(context, uid, row)


async def reply_supplier_row(context: ContextTypes.DEFAULT_TYPE, uid: int, row: dict) -> None:
    name = html.escape(str(row.get("supplier", "")))
    info = html.escape(str(row.get("info", "") or "無"))
    image_url = str(row.get("image_url", "")).strip()
    caption = f"<b>{name}</b>\n備註：{info}"
    if image_url:
        await context.bot.send_photo(
            chat_id=uid,
            photo=image_url,
            caption=caption,
            parse_mode="HTML",
        )
    else:
        await context.bot.send_message(chat_id=uid, text=caption, parse_mode="HTML")


async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    name = " ".join(context.args).strip()
    if not name:
        await context.bot.send_message(chat_id=uid, text="用法：/delete [名稱]")
        return
    matches = find_in_supplier_cache(name)
    if not matches:
        await context.bot.send_message(
            chat_id=uid,
            text=f"❌ 找不到「{html.escape(name)}」",
            parse_mode="HTML",
        )
        return

    row_idx, row = matches[0]
    public_id = extract_public_id_from_url(str(row.get("image_url", "")).strip())
    supplier_sheet.delete_rows(row_idx)
    if public_id:
        try:
            cloudinary.uploader.destroy(public_id)
        except Exception as e:
            print(f"⚠️ 刪圖失敗: {e}")
    refresh_cache()
    await context.bot.send_message(
        chat_id=uid,
        text=f"🗑️ 已刪除遊戲商：<b>{html.escape(str(row.get('supplier', name)))}</b>",
        reply_markup=ReplyKeyboardRemove(),
        parse_mode="HTML",
    )


async def editname_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    name = " ".join(context.args).strip()
    if not name:
        await context.bot.send_message(chat_id=uid, text="用法：/editname [名稱]")
        return
    matches = find_in_supplier_cache(name)
    if not matches:
        await context.bot.send_message(
            chat_id=uid,
            text=f"❌ 找不到「{html.escape(name)}」",
            parse_mode="HTML",
        )
        return
    row_idx, row = matches[0]
    old_name = str(row.get("supplier", name))
    user_state[uid] = {
        "flow": "supplier",
        "action": "editname",
        "row_idx": row_idx,
        "old_name": old_name,
    }
    await context.bot.send_message(
        chat_id=uid,
        text=(
            f"原名稱：<code>{html.escape(old_name)}</code>\n"
            f"✍️ 請輸入新名稱："
        ),
        reply_markup=get_flow_cancel_keyboard(),
        parse_mode="HTML",
    )


async def editinfo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    name = " ".join(context.args).strip()
    if not name:
        await context.bot.send_message(chat_id=uid, text="用法：/editinfo [名稱]")
        return
    matches = find_in_supplier_cache(name)
    if not matches:
        await context.bot.send_message(
            chat_id=uid,
            text=f"❌ 找不到「{html.escape(name)}」",
            parse_mode="HTML",
        )
        return
    row_idx, row = matches[0]
    sup_name = str(row.get("supplier", name))
    old_info = str(row.get("info", "") or "無")
    user_state[uid] = {
        "flow": "supplier",
        "action": "editinfo",
        "row_idx": row_idx,
        "name": sup_name,
    }
    await context.bot.send_message(
        chat_id=uid,
        text=(
            f"<b>{html.escape(sup_name)}</b> 原備註：\n"
            f"{format_copyable_lines(old_info)}\n\n"
            f"✍️ 請輸入新備註："
        ),
        reply_markup=get_flow_cancel_keyboard(),
        parse_mode="HTML",
    )


async def editphoto_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    name = " ".join(context.args).strip()
    if not name:
        await context.bot.send_message(chat_id=uid, text="用法：/editphoto [名稱]")
        return
    matches = find_in_supplier_cache(name)
    if not matches:
        await context.bot.send_message(
            chat_id=uid,
            text=f"❌ 找不到「{html.escape(name)}」",
            parse_mode="HTML",
        )
        return
    row_idx, row = matches[0]
    user_state[uid] = {
        "flow": "supplier",
        "action": "editphoto",
        "row_idx": row_idx,
        "name": row.get("supplier", name),
        "old_public_id": extract_public_id_from_url(str(row.get("image_url", "")).strip()),
    }
    await context.bot.send_message(
        chat_id=uid,
        text=f"📷 請傳送 <b>{html.escape(str(row.get('supplier', name)))}</b> 的新圖片：",
        reply_markup=get_flow_cancel_keyboard(),
        parse_mode="HTML",
    )


# ================= 5. On-duty 指令（A: keyword, B: content） =================
async def duty_add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    kw = " ".join(context.args).strip()
    if kw:
        user_state[uid] = {
            "flow": "onduty",
            "action": "add",
            "step": "content",
            "keyword": kw,
        }
        await context.bot.send_message(
            chat_id=uid,
            text=f"已記錄關鍵字：<b>{html.escape(kw)}</b>\n✍️ 請輸入常用語內容：",
            reply_markup=get_flow_cancel_keyboard(),
            parse_mode="HTML",
        )
    else:
        user_state[uid] = {"flow": "onduty", "action": "add", "step": "keyword"}
        await context.bot.send_message(
            chat_id=uid,
            text="✍️ 請輸入要新增的 On-duty 關鍵字：",
            reply_markup=get_flow_cancel_keyboard(),
        )


async def duty_edit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    kw = " ".join(context.args).strip()
    if not kw:
        user_state[uid] = {"flow": "onduty", "action": "edit", "step": "keyword"}
        await context.bot.send_message(
            chat_id=uid,
            text="✏️ 請輸入要編輯的 On-duty 關鍵字：",
            reply_markup=get_flow_cancel_keyboard(),
        )
        return

    row_idx, row = find_in_onduty_cache(kw)
    if not row_idx:
        await context.bot.send_message(
            chat_id=uid,
            text=f"❌ 找不到關鍵字「{html.escape(kw)}」",
            parse_mode="HTML",
        )
        return

    real_kw = str(row.get("keyword", kw))
    old_content = str(row.get("content", ""))
    user_state[uid] = {
        "flow": "onduty",
        "action": "edit",
        "step": "content",
        "row_idx": row_idx,
        "keyword": real_kw,
    }
    await context.bot.send_message(
        chat_id=uid,
        text=(
            f"正在編輯 <b>{html.escape(real_kw)}</b>\n"
            f"原內容（點擊單行可複製）：\n\n{format_copyable_lines(old_content)}\n\n"
            f"✍️ 請輸入新的常用語內容："
        ),
        reply_markup=get_flow_cancel_keyboard(),
        parse_mode="HTML",
    )


async def duty_del_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    kw = " ".join(context.args).strip()
    if not kw:
        user_state[uid] = {"flow": "onduty", "action": "del", "step": "keyword"}
        await context.bot.send_message(
            chat_id=uid,
            text="🗑️ 請輸入要刪除的 On-duty 關鍵字：",
            reply_markup=get_flow_cancel_keyboard(),
        )
        return

    row_idx, row = find_in_onduty_cache(kw)
    if not row_idx:
        await context.bot.send_message(
            chat_id=uid,
            text=f"❌ 找不到關鍵字「{html.escape(kw)}」",
            parse_mode="HTML",
        )
        return

    onduty_sheet.delete_rows(row_idx)
    refresh_cache()
    await context.bot.send_message(
        chat_id=uid,
        text=f"🗑️ 已刪除 On-duty：<b>{html.escape(str(row.get('keyword', kw)))}</b>",
        reply_markup=ReplyKeyboardRemove(),
        parse_mode="HTML",
    )


# ================= 6. Callback 與訊息分流 =================
async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    ensure_cache_fresh()
    uid = update.effective_chat.id
    data = query.data or ""
    if data == "cancel_flow":
        user_state.pop(uid, None)
        await context.bot.send_message(
            chat_id=uid,
            text="⛔ 已終止目前流程。",
            reply_markup=ReplyKeyboardRemove(),
        )
        return
    if data.startswith("sup:"):
        try:
            row_idx = int(data.split(":", 1)[1])
            row = supplier_cache[row_idx - 2]
            await reply_supplier_row(context, uid, row)
        except Exception:
            await context.bot.send_message(
                chat_id=uid,
                text="❌ 找不到該筆資料，請重新查詢。",
            )


async def handle_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return
    uid = update.effective_chat.id
    text = (msg.text or "").strip()

    ensure_cache_fresh()

    # 層級切換按鈕（僅此三顆帶鍵盤）
    if text == "⬅️ 返回主選單":
        user_state.pop(uid, None)
        await context.bot.send_message(
            chat_id=uid,
            text="已返回主選單。",
            reply_markup=get_main_keyboard(),
        )
        return
    if text == "值班常用語管理":
        user_state.pop(uid, None)
        await context.bot.send_message(
            chat_id=uid,
            text="請選擇 On-duty 操作：",
            reply_markup=get_onduty_keyboard(),
        )
        return
    if text == "遊戲商管理":
        user_state.pop(uid, None)
        await context.bot.send_message(
            chat_id=uid,
            text="請選擇 Supplier 進階管理：",
            reply_markup=get_advanced_keyboard(),
        )
        return

    # 主選單快捷鍵
    if text == "新增遊戲商":
        user_state[uid] = {"flow": "supplier", "action": "add", "step": "name"}
        await context.bot.send_message(
            chat_id=uid,
            text="✍️ 請先輸入新遊戲商名稱：",
            reply_markup=get_flow_cancel_keyboard(),
        )
        return
    if text == "終止目前流程":
        await cancel_cmd(update, context)
        return

    # On-duty 子選單快捷鍵
    if text == "➕ 新增常用語":
        user_state[uid] = {"flow": "onduty", "action": "add", "step": "keyword"}
        await context.bot.send_message(
            chat_id=uid,
            text="✍️ 請輸入要新增的 On-duty 關鍵字：",
            reply_markup=get_flow_cancel_keyboard(),
        )
        return
    if text == "✏️ 編輯常用語":
        user_state[uid] = {"flow": "onduty", "action": "edit", "step": "keyword"}
        await context.bot.send_message(
            chat_id=uid,
            text="✏️ 請輸入要編輯的 On-duty 關鍵字：",
            reply_markup=get_flow_cancel_keyboard(),
        )
        return
    if text == "🗑️ 刪除常用語":
        user_state[uid] = {"flow": "onduty", "action": "del", "step": "keyword"}
        await context.bot.send_message(
            chat_id=uid,
            text="🗑️ 請輸入要刪除的 On-duty 關鍵字：",
            reply_markup=get_flow_cancel_keyboard(),
        )
        return

    # Supplier 進階管理子選單快捷鍵
    if text == "🗑️ 刪除遊戲商":
        user_state[uid] = {"flow": "supplier", "action": "del", "step": "name"}
        await context.bot.send_message(
            chat_id=uid,
            text="🗑️ 請輸入要刪除的遊戲商名稱：",
            reply_markup=get_flow_cancel_keyboard(),
        )
        return
    if text == "✏️ 改名稱":
        user_state[uid] = {"flow": "supplier", "action": "editname_pick", "step": "name"}
        await context.bot.send_message(
            chat_id=uid,
            text="✏️ 請輸入要改名的遊戲商名稱：",
            reply_markup=get_flow_cancel_keyboard(),
        )
        return
    if text == "📝 改備註":
        user_state[uid] = {"flow": "supplier", "action": "editinfo_pick", "step": "name"}
        await context.bot.send_message(
            chat_id=uid,
            text="📝 請輸入要改備註的遊戲商名稱：",
            reply_markup=get_flow_cancel_keyboard(),
        )
        return
    if text == "🖼️ 換圖片":
        user_state[uid] = {"flow": "supplier", "action": "editphoto_pick", "step": "name"}
        await context.bot.send_message(
            chat_id=uid,
            text="🖼️ 請輸入要換圖的遊戲商名稱：",
            reply_markup=get_flow_cancel_keyboard(),
        )
        return

    state = user_state.get(uid)
    if state:
        flow = state.get("flow")
        action = state.get("action")
        step = state.get("step")

        # --- On-duty 流程 ---
        if flow == "onduty":
            if action == "add":
                if step == "keyword":
                    if not text:
                        await context.bot.send_message(
                            chat_id=uid,
                            text="❌ 關鍵字不可為空，請重新輸入：",
                            reply_markup=get_flow_cancel_keyboard(),
                        )
                        return
                    state["keyword"] = text
                    state["step"] = "content"
                    await context.bot.send_message(
                        chat_id=uid,
                        text="✍️ 請輸入常用語內容：",
                        reply_markup=get_flow_cancel_keyboard(),
                    )
                    return
                if step == "content":
                    if not text:
                        await context.bot.send_message(
                            chat_id=uid,
                            text="❌ 內容不可為空，請重新輸入：",
                            reply_markup=get_flow_cancel_keyboard(),
                        )
                        return
                    onduty_sheet.append_row([state["keyword"], text])
                    refresh_cache()
                    user_state.pop(uid, None)
                    await context.bot.send_message(
                        chat_id=uid,
                        text=f"✅ 已新增 On-duty：<b>{html.escape(state['keyword'])}</b>",
                        reply_markup=ReplyKeyboardRemove(),
                        parse_mode="HTML",
                    )
                    return

            if action == "edit":
                if step == "keyword":
                    row_idx, row = find_in_onduty_cache(text)
                    if not row_idx:
                        await context.bot.send_message(
                            chat_id=uid,
                            text=f"❌ 找不到關鍵字「{html.escape(text)}」",
                            reply_markup=get_flow_cancel_keyboard(),
                            parse_mode="HTML",
                        )
                        return
                    real_kw = str(row.get("keyword", text))
                    old_content = str(row.get("content", ""))
                    state["row_idx"] = row_idx
                    state["keyword"] = real_kw
                    state["step"] = "content"
                    await context.bot.send_message(
                        chat_id=uid,
                        text=(
                            f"正在編輯 <b>{html.escape(real_kw)}</b>\n"
                            f"原內容（點擊單行可複製）：\n\n{format_copyable_lines(old_content)}\n\n"
                            f"✍️ 請輸入新的常用語內容："
                        ),
                        reply_markup=get_flow_cancel_keyboard(),
                        parse_mode="HTML",
                    )
                    return
                if step == "content":
                    if not text:
                        await context.bot.send_message(
                            chat_id=uid,
                            text="❌ 內容不可為空，請重新輸入：",
                            reply_markup=get_flow_cancel_keyboard(),
                        )
                        return
                    onduty_sheet.update_cell(state["row_idx"], 2, text)
                    refresh_cache()
                    user_state.pop(uid, None)
                    await context.bot.send_message(
                        chat_id=uid,
                        text=f"✅ 已更新 On-duty：<b>{html.escape(str(state['keyword']))}</b>",
                        reply_markup=ReplyKeyboardRemove(),
                        parse_mode="HTML",
                    )
                    return

            if action == "del" and step == "keyword":
                row_idx, row = find_in_onduty_cache(text)
                if not row_idx:
                    await context.bot.send_message(
                        chat_id=uid,
                        text=f"❌ 找不到關鍵字「{html.escape(text)}」",
                        reply_markup=get_flow_cancel_keyboard(),
                        parse_mode="HTML",
                    )
                    return
                onduty_sheet.delete_rows(row_idx)
                refresh_cache()
                user_state.pop(uid, None)
                await context.bot.send_message(
                    chat_id=uid,
                    text=f"🗑️ 已刪除 On-duty：<b>{html.escape(str(row.get('keyword', text)))}</b>",
                    reply_markup=ReplyKeyboardRemove(),
                    parse_mode="HTML",
                )
                return

        # --- Supplier 流程 ---
        if flow == "supplier":
            if action == "add":
                if step == "name":
                    if not text:
                        await context.bot.send_message(
                            chat_id=uid,
                            text="❌ 名稱不可為空，請重新輸入：",
                            reply_markup=get_flow_cancel_keyboard(),
                        )
                        return
                    state["name"] = text
                    state["step"] = "photo"
                    await context.bot.send_message(
                        chat_id=uid,
                        text="📷 請傳送遊戲商群組圖片：",
                        reply_markup=get_flow_cancel_keyboard(),
                    )
                    return
                if step == "photo":
                    if not msg.photo:
                        await context.bot.send_message(
                            chat_id=uid,
                            text="❌ 請傳送圖片（或按下方終止流程）：",
                            reply_markup=get_flow_cancel_keyboard(),
                        )
                        return
                    tg_file = await msg.photo[-1].get_file()
                    buf = io.BytesIO()
                    await tg_file.download_to_memory(out=buf)
                    buf.seek(0)
                    public_id = build_public_id(state["name"])
                    upload_res = cloudinary.uploader.upload(
                        buf,
                        public_id=public_id,
                        overwrite=True,
                    )
                    state["image_url"] = upload_res["secure_url"]
                    state["step"] = "info"
                    await context.bot.send_message(
                        chat_id=uid,
                        text="📝 請輸入備註（無備註請輸入「無」）：",
                        reply_markup=get_flow_cancel_keyboard(),
                    )
                    return
                if step == "info":
                    info = text or "無"
                    supplier_sheet.append_row([state["name"], state["image_url"], info])
                    refresh_cache()
                    user_state.pop(uid, None)
                    await context.bot.send_message(
                        chat_id=uid,
                        text=f"✅ 已新增遊戲商：<b>{html.escape(state['name'])}</b>",
                        reply_markup=ReplyKeyboardRemove(),
                        parse_mode="HTML",
                    )
                    return

            if action == "del":
                matches = find_in_supplier_cache(text)
                if not matches:
                    await context.bot.send_message(
                        chat_id=uid,
                        text=f"❌ 找不到「{html.escape(text)}」",
                        reply_markup=get_flow_cancel_keyboard(),
                        parse_mode="HTML",
                    )
                    return
                row_idx, row = matches[0]
                public_id = extract_public_id_from_url(str(row.get("image_url", "")).strip())
                supplier_sheet.delete_rows(row_idx)
                if public_id:
                    try:
                        cloudinary.uploader.destroy(public_id)
                    except Exception as e:
                        print(f"⚠️ 刪圖失敗: {e}")
                refresh_cache()
                user_state.pop(uid, None)
                await context.bot.send_message(
                    chat_id=uid,
                    text=f"🗑️ 已刪除遊戲商：<b>{html.escape(str(row.get('supplier', text)))}</b>",
                    reply_markup=ReplyKeyboardRemove(),
                    parse_mode="HTML",
                )
                return

            if action in ("editname_pick", "editinfo_pick", "editphoto_pick"):
                matches = find_in_supplier_cache(text)
                if not matches:
                    await context.bot.send_message(
                        chat_id=uid,
                        text=f"❌ 找不到「{html.escape(text)}」",
                        reply_markup=get_flow_cancel_keyboard(),
                        parse_mode="HTML",
                    )
                    return
                row_idx, row = matches[0]
                sup_name = str(row.get("supplier", text))
                if action == "editname_pick":
                    user_state[uid] = {
                        "flow": "supplier",
                        "action": "editname",
                        "row_idx": row_idx,
                        "old_name": sup_name,
                    }
                    await context.bot.send_message(
                        chat_id=uid,
                        text=(
                            f"原名稱：<code>{html.escape(sup_name)}</code>\n"
                            f"✍️ 請輸入新名稱："
                        ),
                        reply_markup=get_flow_cancel_keyboard(),
                        parse_mode="HTML",
                    )
                elif action == "editinfo_pick":
                    old_info = str(row.get("info", "") or "無")
                    user_state[uid] = {
                        "flow": "supplier",
                        "action": "editinfo",
                        "row_idx": row_idx,
                        "name": sup_name,
                    }
                    await context.bot.send_message(
                        chat_id=uid,
                        text=(
                            f"<b>{html.escape(sup_name)}</b> 原備註：\n\n"
                            f"{format_copyable_lines(old_info)}\n\n"
                            f"✍️ 請輸入新備註："
                        ),
                        reply_markup=get_flow_cancel_keyboard(),
                        parse_mode="HTML",
                    )
                else:
                    user_state[uid] = {
                        "flow": "supplier",
                        "action": "editphoto",
                        "row_idx": row_idx,
                        "name": sup_name,
                        "old_public_id": extract_public_id_from_url(
                            str(row.get("image_url", "")).strip()
                        ),
                    }
                    await context.bot.send_message(
                        chat_id=uid,
                        text=f"📷 請傳送 <b>{html.escape(sup_name)}</b> 的新圖片：",
                        reply_markup=get_flow_cancel_keyboard(),
                        parse_mode="HTML",
                    )
                return

            if action == "editname":
                if not text:
                    await context.bot.send_message(
                        chat_id=uid,
                        text="❌ 新名稱不可為空：",
                        reply_markup=get_flow_cancel_keyboard(),
                    )
                    return
                supplier_sheet.update_cell(state["row_idx"], 1, text)
                refresh_cache()
                user_state.pop(uid, None)
                await context.bot.send_message(
                    chat_id=uid,
                    text=f"✅ 已更新名稱為：<b>{html.escape(text)}</b>",
                    reply_markup=ReplyKeyboardRemove(),
                    parse_mode="HTML",
                )
                return

            if action == "editinfo":
                supplier_sheet.update_cell(state["row_idx"], 3, text or "無")
                refresh_cache()
                user_state.pop(uid, None)
                await context.bot.send_message(
                    chat_id=uid,
                    text="✅ 已更新備註。",
                    reply_markup=ReplyKeyboardRemove(),
                )
                return

            if action == "editphoto":
                if not msg.photo:
                    await context.bot.send_message(
                        chat_id=uid,
                        text="❌ 請傳送新圖片（或按下方終止流程）：",
                        reply_markup=get_flow_cancel_keyboard(),
                    )
                    return
                tg_file = await msg.photo[-1].get_file()
                buf = io.BytesIO()
                await tg_file.download_to_memory(out=buf)
                buf.seek(0)
                public_id = build_public_id(state["name"])
                upload_res = cloudinary.uploader.upload(
                    buf,
                    public_id=public_id,
                    overwrite=True,
                )
                supplier_sheet.update_cell(state["row_idx"], 2, upload_res["secure_url"])
                old_pid = state.get("old_public_id")
                if old_pid:
                    try:
                        cloudinary.uploader.destroy(old_pid)
                    except Exception as e:
                        print(f"⚠️ 刪舊圖失敗: {e}")
                refresh_cache()
                user_state.pop(uid, None)
                await context.bot.send_message(
                    chat_id=uid,
                    text="✅ 已更換圖片。",
                    reply_markup=ReplyKeyboardRemove(),
                )
                return

    # 一般查詢：先查 On-duty（不帶引用、逐行複製、依 Sheet 順序），再查 Supplier
    if text:
        key = text.lower()
        for row in onduty_cache:
            kw = str(row.get("keyword", "")).strip()
            if kw.lower() == key:
                content = str(row.get("content", ""))
                await context.bot.send_message(
                    chat_id=uid,
                    text=format_onduty_reply(kw, content),
                    parse_mode="HTML",
                )
                return
        await send_supplier_result(context, uid, text)


# ================= 7. Webhook 啟動 =================
async def main() -> None:
    refresh_cache()
    ptb_app = Application.builder().token(BOT_TOKEN).build()

    ptb_app.add_handler(CommandHandler("start", start_cmd))
    ptb_app.add_handler(CommandHandler("help", help_cmd))
    ptb_app.add_handler(CommandHandler("cancel", cancel_cmd))
    ptb_app.add_handler(CommandHandler("refresh", refresh_cmd))

    ptb_app.add_handler(CommandHandler("add", add_cmd))
    ptb_app.add_handler(CommandHandler("supplier", supplier_cmd))
    ptb_app.add_handler(CommandHandler("delete", delete_cmd))
    ptb_app.add_handler(CommandHandler("editname", editname_cmd))
    ptb_app.add_handler(CommandHandler("editinfo", editinfo_cmd))
    ptb_app.add_handler(CommandHandler("editphoto", editphoto_cmd))

    ptb_app.add_handler(CommandHandler("duty_add", duty_add_cmd))
    ptb_app.add_handler(CommandHandler("duty_edit", duty_edit_cmd))
    ptb_app.add_handler(CommandHandler("duty_del", duty_del_cmd))

    ptb_app.add_handler(CallbackQueryHandler(callback_handler))
    ptb_app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_all))

    await ptb_app.initialize()
    await ptb_app.start()
    await ptb_app.bot.set_my_commands(BOT_COMMANDS)
    await ptb_app.bot.set_webhook(
        url=f"{WEBHOOK_URL}{WEBHOOK_PATH}",
        secret_token=WEBHOOK_SECRET,
        drop_pending_updates=True,
    )

    async def health(request: web.Request) -> web.Response:
        return web.Response(text="OK", status=200)

    async def webhook(request: web.Request) -> web.Response:
        secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
        if secret != WEBHOOK_SECRET:
            return web.Response(status=403, text="Forbidden")
        data = await request.json()
        update = Update.de_json(data, ptb_app.bot)
        await ptb_app.process_update(update)
        return web.Response(text="OK", status=200)

    web_app = web.Application()
    web_app.router.add_get("/", health)
    web_app.router.add_get("/health", health)
    web_app.router.add_post(WEBHOOK_PATH, webhook)

    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"🚀 Webhook 啟動於 Port {PORT}")

    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await runner.cleanup()
        await ptb_app.stop()
        await ptb_app.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
