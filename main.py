import asyncio
import html
import io
import json
import os
import re
import time

from aiohttp import web
import cloudinary
import cloudinary.uploader
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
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
    BotCommand("cancel", "終止目前流程"),
    BotCommand("refresh", "手動同步快取"),
    BotCommand("add", "新增遊戲商"),
    BotCommand("delete", "刪除遊戲商"),
    BotCommand("editname", "修改遊戲商名稱"),
    BotCommand("editinfo", "修改遊戲商備註"),
    BotCommand("editphoto", "更換遊戲商圖片"),
    BotCommand("duty_list", "常用語關鍵字清單"),
    BotCommand("duty_add", "新增值班常用語"),
    BotCommand("duty_editkw", "修改常用語關鍵字"),
    BotCommand("duty_edit", "修改常用語內容"),
    BotCommand("duty_del", "刪除值班常用語"),
]

HELP_TEXT = (
    "<b>📖 機器人使用說明書</b>\n"
    "點擊按鈕或輸入指令：<b>不帶參數</b>開啟引導；<b>帶參數</b>跳過第一步。\n"
    "範例：<code>/editinfo PG</code>、<code>/duty_edit 風控</code>\n\n"
    "<b>📌 通用指令</b>\n"
    "/start - 顯示此說明與主選單\n"
    "/cancel - 終止目前流程\n"
    "/refresh - 手動同步快取\n\n"
    "<b>🎮 遊戲商管理（Supplier）</b>\n"
    "[直接輸入名稱] - 支援模糊搜尋\n"
    "/add [名稱] - 新增遊戲商（名稱 → 圖片 → 備註）\n"
    "/editname [名稱] - 修改遊戲商名稱\n"
    "/editinfo [名稱] - 修改遊戲商備註\n"
    "/editphoto [名稱] - 更換遊戲商圖片\n"
    "/delete [名稱] - 刪除遊戲商\n\n"
    "<b>📝 值班常用語（On-duty）</b>\n"
    "[直接輸入關鍵字] - 支援模糊搜尋\n"
    "/duty_list - 列出常用語關鍵字清單，點選按鈕帶出內容\n"
    "/duty_add [關鍵字] - 新增常用語（關鍵字 → 內容）\n"
    "/duty_edit [關鍵字] - 修改常用語內容\n"
    "/duty_editkw [關鍵字] - 修改常用語關鍵字\n"
    "/duty_del [關鍵字] - 刪除常用語"
)

SUPPLIER_PICK_PROMPTS = {
    "delete": ("del", "🗑️ 請輸入要刪除的遊戲商名稱："),
    "editname": ("editname_pick", "✏️ 請輸入要修改名稱的遊戲商名稱："),
    "editinfo": ("editinfo_pick", "📝 請輸入要修改備註的遊戲商名稱："),
    "editphoto": ("editphoto_pick", "🖼️ 請輸入要更換圖片的遊戲商名稱："),
}

SUPPLIER_PICK_MAPPING = {
    "editname_pick": "editname",
    "editinfo_pick": "editinfo",
    "editphoto_pick": "editphoto",
}

FLOW_BUTTON_ROUTES = {
    "flow:add": ("supplier", "add", "name", "✍️ 請先輸入新遊戲商名稱："),
    "flow:sup_del": ("supplier", "del", "name", "🗑️ 請輸入要刪除的遊戲商名稱："),
    "flow:sup_editname": ("supplier", "editname_pick", "name", "✏️ 請輸入要修改名稱的遊戲商名稱："),
    "flow:sup_editinfo": ("supplier", "editinfo_pick", "name", "📝 請輸入要修改備註的遊戲商名稱："),
    "flow:sup_editphoto": ("supplier", "editphoto_pick", "name", "🖼️ 請輸入要更換圖片的遊戲商名稱："),
    "flow:duty_add": ("onduty", "add", "keyword", "✍️ 請輸入要新增的常用語關鍵字："),
    "flow:duty_edit": ("onduty", "edit", "keyword", "✏️ 請輸入要修改內容的常用語關鍵字："),
    "flow:duty_editkw": ("onduty", "editkw", "keyword", "🏷️ 請輸入要修改關鍵字的常用語關鍵字："),
    "flow:duty_del": ("onduty", "del", "keyword", "🗑️ 請輸入要刪除的常用語關鍵字："),
}


# ================= 2. 通用傳訊與快取工具 =================
async def send_msg(
    context: ContextTypes.DEFAULT_TYPE,
    uid: int,
    text: str,
    reply_markup=None,
    parse_mode: str = "HTML",
) -> None:
    try:
        await context.bot.send_message(
            chat_id=uid,
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )
    except Exception as e:
        print(f"⚠️ HTML 傳送失敗，改以純文字重送: {e}")
        plain = re.sub(r"<[^>]+>", "", text)
        await context.bot.send_message(
            chat_id=uid,
            text=html.unescape(plain),
            reply_markup=reply_markup,
        )


async def finish_flow(context: ContextTypes.DEFAULT_TYPE, uid: int, text: str) -> None:
    user_state.pop(uid, None)
    refresh_cache()
    await send_msg(context, uid, text)


def run_sheet_op(context_label: str, fn) -> tuple[bool, str]:
    try:
        fn()
        return True, ""
    except Exception as e:
        print(f"❌ Google Sheets 操作失敗 ({context_label}): {e}")
        return False, f"❌ 寫入 Google Sheets 失敗（{context_label}），請稍後再試或檢查權限。"


def build_public_id(name: str) -> str:
    cleaned = re.sub(r"[\\/\s]+", "_", name.strip())
    cleaned = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]", "", cleaned) or "item"
    return f"{CLOUDINARY_FOLDER}/{cleaned}_{int(time.time())}"


def extract_public_id_from_url(url: str) -> str:
    if not url or "res.cloudinary.com" not in url:
        return ""
    try:
        path = url.split("/upload/", 1)[1]
        path = re.sub(r"^v\d+/", "", path)
        return path.rsplit(".", 1)[0]
    except Exception:
        return ""


def safe_destroy_photo(public_id: str) -> None:
    if not public_id:
        return
    try:
        cloudinary.uploader.destroy(public_id)
    except Exception as e:
        print(f"⚠️ 刪圖失敗: {e}")


def load_sheet_cache(worksheet, key_field: str) -> list[dict]:
    rows = worksheet.get_all_records()
    return [
        {**{str(k).strip().lower(): v for k, v in r.items()}, "_row": i}
        for i, r in enumerate(rows, start=2)
        if str(r.get(key_field, "")).strip()
    ]


def refresh_cache() -> None:
    global supplier_cache, onduty_cache, last_cache_sync
    try:
        supplier_cache = load_sheet_cache(supplier_sheet, "supplier")
        onduty_cache = load_sheet_cache(onduty_sheet, "keyword")
        last_cache_sync = time.monotonic()
    except Exception as e:
        print(f"❌ 同步失敗: {e}")


def ensure_cache_fresh(force: bool = False) -> None:
    if force or (time.monotonic() - last_cache_sync) >= CACHE_TTL_SECONDS:
        refresh_cache()


def find_cached_row_by_row_idx(cache: list[dict], row_idx: int) -> dict | None:
    for r in cache:
        if int(r.get("_row", -1)) == row_idx:
            return r
    return None


def rank_matches(cache: list[dict], field: str, query: str):
    ensure_cache_fresh()
    target = str(query).strip().lower()
    if not target:
        return []
    exact, prefix, partial = [], [], []
    for pos, row in enumerate(cache):
        low = str(row.get(field, "")).strip().lower()
        if low == target:
            exact.append((pos, row))
        elif low.startswith(target):
            prefix.append((pos, row))
        elif len(target) >= 2 and target in low:
            partial.append((pos, row))
    if exact:
        return exact
    return prefix + partial


def find_supplier(name: str):
    return rank_matches(supplier_cache, "supplier", name)


def find_onduty(keyword: str):
    matches = rank_matches(onduty_cache, "keyword", keyword)
    return matches[0] if matches else (None, None)


def format_copyable_lines(content: str) -> str:
    raw = str(content or "").replace("\r\n", "\n").strip()
    if not raw:
        return "（無內容）"

    formatted = []
    for block in re.split(r"\n\s*\n", raw):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if len(lines) == 1:
            formatted.append(f"<code>{html.escape(lines[0])}</code>")
        else:
            safe_block = "\n".join(html.escape(line) for line in lines)
            formatted.append(f"<pre>{safe_block}</pre>")
    return "\n\n".join(formatted) or "（無內容）"


def format_editable_block(content: str) -> str:
    raw = str(content or "").strip()
    return f"<pre><code>{html.escape(raw)}</code></pre>" if raw else "（無內容）"


def build_duty_edit_prompt(real_kw: str, content: str) -> str:
    return (
        f"正在編輯 <b>{html.escape(real_kw)}</b>\n"
        f"原內容（如需保留，請複製貼上）：\n\n{format_editable_block(content)}\n\n"
        f"✍️ 請輸入新內容，會覆蓋掉原內容（要區隔段落請空一行，不空行會將多句合併為同一段落）："
    )


def build_duty_editkw_prompt(real_kw: str) -> str:
    return (
        f"正在修改關鍵字\n"
        f"原關鍵字（如需保留，請複製貼上）：\n\n{format_editable_block(real_kw)}\n\n"
        f"✍️ 請輸入新關鍵字，會覆蓋原關鍵字（可多行不必區隔段落，支援模糊搜尋，但清單按鈕上會截斷文字）："
    )


def build_sup_editinfo_prompt(sup_name: str, old_info: str) -> str:
    return (
        f"<b>{html.escape(sup_name)}</b> 原備註（如需保留，請複製貼上）：\n\n"
        f"{format_editable_block(old_info)}\n\n"
        f"✍️ 請輸入新備註，會覆蓋原備註："
    )


def build_sup_editname_prompt(sup_name: str) -> str:
    return (
        f"正在修改遊戲商名稱\n"
        f"原名稱（如需保留，請複製貼上）：\n\n{format_editable_block(sup_name)}\n\n"
        f"✍️ 請輸入新名稱，會覆蓋原名稱："
    )


def inline_keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=data) for label, data in row] for row in rows]
    )


def cancel_btn() -> InlineKeyboardMarkup:
    return inline_keyboard([[("⛔ 終止流程", "cancel_flow")]])


def plain_resend_keyboard(callback_data: str) -> InlineKeyboardMarkup:
    return inline_keyboard(
        [
            [("📋 純文字重送", callback_data)],
            [("⛔ 終止流程", "cancel_flow")],
        ]
    )


async def prompt_duty_edit_by_row(
    context: ContextTypes.DEFAULT_TYPE, uid: int, state: dict, row: dict
) -> None:
    row_idx = int(row["_row"])
    real_kw = str(row.get("keyword", "")).strip()
    state.update({"row_idx": row_idx, "keyword": real_kw, "step": "content"})
    await send_msg(
        context,
        uid,
        build_duty_edit_prompt(real_kw, str(row.get("content", ""))),
        reply_markup=plain_resend_keyboard(f"edit_plain:{row_idx}"),
    )


async def start_duty_edit_lookup(
    context: ContextTypes.DEFAULT_TYPE, uid: int, kw: str, state: dict | None = None
) -> None:
    matches = rank_matches(onduty_cache, "keyword", kw)
    if not matches:
        await send_msg(
            context, uid, f"❌ 找不到「{html.escape(kw)}」", reply_markup=cancel_btn()
        )
        return
    if len(matches) == 1:
        cur_state = state if state is not None else {"flow": "onduty", "action": "edit"}
        user_state[uid] = cur_state
        await prompt_duty_edit_by_row(context, uid, cur_state, matches[0][1])
        return

    rows = [
        [(f"✏️ {str(r.get('keyword', '')).strip()[:22]}", f"edit_pick:{pos}")]
        for pos, r in matches[:8]
    ]
    rows.append([("⛔ 終止流程", "cancel_flow")])
    await send_msg(
        context,
        uid,
        "找到多筆相近關鍵字，請選擇要編輯內容哪一筆：",
        reply_markup=inline_keyboard(rows),
    )


async def prompt_duty_editkw_by_row(
    context: ContextTypes.DEFAULT_TYPE, uid: int, state: dict, row: dict
) -> None:
    row_idx = int(row["_row"])
    real_kw = str(row.get("keyword", "")).strip()
    state.update({"row_idx": row_idx, "keyword": real_kw, "step": "keyword_new"})
    await send_msg(
        context,
        uid,
        build_duty_editkw_prompt(real_kw),
        reply_markup=plain_resend_keyboard(f"editkw_plain:{row_idx}"),
    )


async def start_duty_editkw_lookup(
    context: ContextTypes.DEFAULT_TYPE, uid: int, kw: str, state: dict | None = None
) -> None:
    matches = rank_matches(onduty_cache, "keyword", kw)
    if not matches:
        await send_msg(
            context, uid, f"❌ 找不到「{html.escape(kw)}」", reply_markup=cancel_btn()
        )
        return
    if len(matches) == 1:
        cur_state = state if state is not None else {"flow": "onduty", "action": "editkw"}
        user_state[uid] = cur_state
        await prompt_duty_editkw_by_row(context, uid, cur_state, matches[0][1])
        return

    rows = [
        [(f"🏷️ {str(r.get('keyword', '')).strip()[:22]}", f"editkw_pick:{pos}")]
        for pos, r in matches[:8]
    ]
    rows.append([("⛔ 終止流程", "cancel_flow")])
    await send_msg(
        context,
        uid,
        "找到多筆相近關鍵字，請選擇要修改哪一筆：",
        reply_markup=inline_keyboard(rows),
    )


async def send_onduty_row(
    context: ContextTypes.DEFAULT_TYPE,
    uid: int,
    row: dict,
    pos: int | None = None,
) -> None:
    kw = str(row.get("keyword", "")).strip()
    content = str(row.get("content", ""))
    markup = None
    if pos is not None:
        markup = inline_keyboard([[("📋 純文字重送", f"duty_plain:{pos}")]])
    await send_msg(
        context,
        uid,
        f"📋 <b>{html.escape(kw)}</b>（點擊單行可複製）\n\n{format_copyable_lines(content)}",
        reply_markup=markup,
    )


async def reply_supplier_row(context: ContextTypes.DEFAULT_TYPE, uid: int, row: dict) -> None:
    caption = (
        f"<b>{html.escape(str(row.get('supplier', '')))}</b>\n"
        f"備註：{html.escape(str(row.get('info', '') or '無'))}"
    )
    url = str(row.get("image_url", "")).strip()
    if url:
        await context.bot.send_photo(chat_id=uid, photo=url, caption=caption, parse_mode="HTML")
    else:
        await send_msg(context, uid, caption)


def get_start_keyboard() -> InlineKeyboardMarkup:
    return inline_keyboard(
        [
            [("➕ 新增遊戲商", "flow:add"), ("🎮 遊戲商管理", "menu:supplier")],
            [("📚 值班常用語清單", "duty_list:0"), ("📝 值班常用語管理", "menu:onduty")],
            [("⛔ 終止流程", "cancel_flow"), ("🔄 同步快取", "refresh_cache")],
        ]
    )


def get_onduty_menu_keyboard() -> InlineKeyboardMarkup:
    return inline_keyboard(
        [
            [("➕ 新增常用語", "flow:duty_add"), ("✏️ 修改常用語內容", "flow:duty_edit")],
            [("🗑️ 刪除常用語", "flow:duty_del"), ("🏷️ 修改常用語關鍵字", "flow:duty_editkw")],
            [("⬅️ 返回主選單", "menu:main"), ("⛔ 終止流程", "cancel_flow")],
        ]
    )


def get_supplier_menu_keyboard() -> InlineKeyboardMarkup:
    return inline_keyboard(
        [
            [("✏️ 修改遊戲商名稱", "flow:sup_editname"), ("📝 修改遊戲商備註", "flow:sup_editinfo")],
            [("🖼️ 更換遊戲商圖片", "flow:sup_editphoto"), ("🗑️ 刪除遊戲商", "flow:sup_del")],
            [("⬅️ 返回主選單", "menu:main"), ("⛔ 終止流程", "cancel_flow")],
        ]
    )


def build_duty_list_markup(page: int = 0, page_size: int = 12) -> tuple[str, InlineKeyboardMarkup]:
    ensure_cache_fresh()
    total = len(onduty_cache)
    if total == 0:
        return "目前 On-duty 沒有任何 keyword。", inline_keyboard(
            [[("⬅️ 返回主選單", "menu:main")]]
        )

    max_page = max(0, (total - 1) // page_size)
    page = max(0, min(page, max_page))
    start, end = page * page_size, min(total, (page + 1) * page_size)

    rows, current = [], []
    for pos in range(start, end):
        kw = str(onduty_cache[pos].get("keyword", "")).strip()
        label = kw if len(kw) <= 18 else f"{kw[:17]}…"
        current.append((label, f"duty:{pos}"))
        if len(current) == 2:
            rows.append(current)
            current = []
    if current:
        rows.append(current)

    nav = []
    if page > 0:
        nav.append(("⬅️ 上一頁", f"duty_list:{page - 1}"))
    if page < max_page:
        nav.append(("下一頁 ➡️", f"duty_list:{page + 1}"))
    if nav:
        rows.append(nav)

    rows.append([("📝 值班常用語管理", "menu:onduty"), ("⬅️ 返回主選單", "menu:main")])
    text = (
        f"<b>📚 值班常用語清單</b>（第 {page + 1}/{max_page + 1} 頁，共 {total} 筆）\n"
        f"點擊下方關鍵字直接帶出內容："
    )
    return text, inline_keyboard(rows)


async def upload_tg_photo(msg, name: str) -> str:
    tg_file = await msg.photo[-1].get_file()
    buf = io.BytesIO()
    await tg_file.download_to_memory(out=buf)
    buf.seek(0)
    res = cloudinary.uploader.upload(buf, public_id=build_public_id(name), overwrite=True)
    return res["secure_url"]


# ================= 3. 指令 =================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_msg(
        context, update.effective_chat.id, HELP_TEXT, reply_markup=get_start_keyboard()
    )


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    user_state.pop(uid, None)
    await send_msg(context, uid, "⛔ 已終止目前流程。", reply_markup=ReplyKeyboardRemove())


async def refresh_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    ensure_cache_fresh(force=True)
    await send_msg(
        context,
        uid,
        f"🔄 已同步：Supplier {len(supplier_cache)} 筆 / On-duty {len(onduty_cache)} 筆",
    )


async def duty_list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text, markup = build_duty_list_markup(page=0)
    await send_msg(context, update.effective_chat.id, text, reply_markup=markup)


async def add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    name = " ".join(context.args).strip()
    if name:
        user_state[uid] = {"flow": "supplier", "action": "add", "step": "photo", "name": name}
        await send_msg(
            context,
            uid,
            f"已記錄名稱：<b>{html.escape(name)}</b>\n📷 請傳送遊戲商群組圖片：",
            reply_markup=cancel_btn(),
        )
    else:
        user_state[uid] = {"flow": "supplier", "action": "add", "step": "name"}
        await send_msg(context, uid, "✍️ 請先輸入新遊戲商名稱：", reply_markup=cancel_btn())


async def send_supplier_result(context: ContextTypes.DEFAULT_TYPE, uid: int, kw: str) -> None:
    matches = find_supplier(kw)
    if not matches:
        await send_msg(context, uid, f"❌ 找不到遊戲商「{html.escape(kw)}」")
        return
    if len(matches) > 1:
        rows = [[(str(r.get("supplier", "")), f"sup:{pos}")] for pos, r in matches[:10]]
        await send_msg(context, uid, "請選擇遊戲商：", reply_markup=inline_keyboard(rows))
        return
    await reply_supplier_row(context, uid, matches[0][1])


async def start_supplier_edit(
    context: ContextTypes.DEFAULT_TYPE, uid: int, action: str, name: str
) -> None:
    matches = find_supplier(name)
    if not matches:
        await send_msg(context, uid, f"❌ 找不到「{html.escape(name)}」", reply_markup=cancel_btn())
        return
    _, row = matches[0]
    row_idx = int(row["_row"])
    sup_name = str(row.get("supplier", name))

    if action == "delete":
        ok, err = run_sheet_op("刪除遊戲商", lambda: supplier_sheet.delete_rows(row_idx))
        if not ok:
            await send_msg(context, uid, err, reply_markup=cancel_btn())
            return
        safe_destroy_photo(extract_public_id_from_url(str(row.get("image_url", "")).strip()))
        await finish_flow(context, uid, f"🗑️ 已刪除遊戲商：<b>{html.escape(sup_name)}</b>")
    elif action == "editname":
        user_state[uid] = {"flow": "supplier", "action": "editname", "row_idx": row_idx}
        await send_msg(
            context,
            uid,
            build_sup_editname_prompt(sup_name),
            reply_markup=plain_resend_keyboard(f"sup_name_plain:{row_idx}"),
        )
    elif action == "editinfo":
        old_info = str(row.get("info", "") or "無")
        user_state[uid] = {"flow": "supplier", "action": "editinfo", "row_idx": row_idx}
        await send_msg(
            context,
            uid,
            build_sup_editinfo_prompt(sup_name, old_info),
            reply_markup=plain_resend_keyboard(f"sup_info_plain:{row_idx}"),
        )
    else:
        user_state[uid] = {
            "flow": "supplier",
            "action": "editphoto",
            "row_idx": row_idx,
            "name": sup_name,
            "old_pid": extract_public_id_from_url(str(row.get("image_url", "")).strip()),
        }
        await send_msg(
            context,
            uid,
            f"📷 請傳送 <b>{html.escape(sup_name)}</b> 的新圖片：",
            reply_markup=cancel_btn(),
        )


def make_supplier_cmd(action: str):
    async def cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = update.effective_chat.id
        name = " ".join(context.args).strip()
        if not name:
            pick_action, prompt = SUPPLIER_PICK_PROMPTS[action]
            user_state[uid] = {"flow": "supplier", "action": pick_action, "step": "name"}
            await send_msg(context, uid, prompt, reply_markup=cancel_btn())
            return
        await start_supplier_edit(context, uid, action, name)

    return cmd


delete_cmd = make_supplier_cmd("delete")
editname_cmd = make_supplier_cmd("editname")
editinfo_cmd = make_supplier_cmd("editinfo")
editphoto_cmd = make_supplier_cmd("editphoto")


async def duty_add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    kw = " ".join(context.args).strip()
    if kw:
        user_state[uid] = {"flow": "onduty", "action": "add", "step": "content", "keyword": kw}
        await send_msg(
            context,
            uid,
            f"已記錄關鍵字：<b>{html.escape(kw)}</b>\n✍️ 請輸入此值班常用語的內容（要區隔段落請空一行，不空行會將多句合併為同一段落）：",
            reply_markup=cancel_btn(),
        )
    else:
        user_state[uid] = {"flow": "onduty", "action": "add", "step": "keyword"}
        await send_msg(
            context,
            uid,
            "✍️ 請輸入要新增的值班常用語關鍵字（可多行不必區隔段落，會支援模糊搜尋，但清單按鈕上會截斷文字）：",
            reply_markup=cancel_btn(),
        )


async def duty_edit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    kw = " ".join(context.args).strip()
    if not kw:
        user_state[uid] = {"flow": "onduty", "action": "edit", "step": "keyword"}
        await send_msg(context, uid, "✏️ 請輸入要編輯內容的值班常用語關鍵字：", reply_markup=cancel_btn())
        return
    await start_duty_edit_lookup(context, uid, kw)


async def duty_editkw_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    kw = " ".join(context.args).strip()
    if not kw:
        user_state[uid] = {"flow": "onduty", "action": "editkw", "step": "keyword"}
        await send_msg(context, uid, "🏷️ 請輸入要修改關鍵字的值班常用語關鍵字：", reply_markup=cancel_btn())
        return
    await start_duty_editkw_lookup(context, uid, kw)


async def duty_del_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_chat.id
    kw = " ".join(context.args).strip()
    if not kw:
        user_state[uid] = {"flow": "onduty", "action": "del", "step": "keyword"}
        await send_msg(context, uid, "🗑️ 請輸入要刪除的值班常用語關鍵字：", reply_markup=cancel_btn())
        return
    _, row = find_onduty(kw)
    if not row:
        await send_msg(context, uid, f"❌ 找不到關鍵字「{html.escape(kw)}」")
        return
    row_idx = int(row["_row"])
    ok, err = run_sheet_op("刪除值班常用語", lambda: onduty_sheet.delete_rows(row_idx))
    if not ok:
        await send_msg(context, uid, err, reply_markup=cancel_btn())
        return
    await finish_flow(
        context, uid, f"🗑️ 已刪除值班常用語：<b>{html.escape(str(row.get('keyword', kw)))}</b>"
    )


# ================= 4. Callback 與訊息分流 =================
async def handle_callback_cache_item(
    context: ContextTypes.DEFAULT_TYPE, uid: int, data: str, prefix: str, cache: list[dict], sender
) -> None:
    try:
        row = cache[int(data.removeprefix(prefix))]
        await sender(context, uid, row)
    except Exception:
        await send_msg(context, uid, "❌ 找不到該筆資料，請重新查詢。")


async def send_plain_by_row_idx(
    context: ContextTypes.DEFAULT_TYPE,
    uid: int,
    row_idx: int,
    cache: list[dict],
    field: str,
    worksheet,
    col_idx: int,
    title: str,
) -> None:
    cached = find_cached_row_by_row_idx(cache, row_idx)
    if cached is not None:
        raw = str(cached.get(field, "") or "")
    else:
        raw = str(worksheet.cell(row_idx, col_idx).value or "")
    text = raw.replace("\r\n", "\n").strip() or "（無內容）"
    await context.bot.send_message(chat_id=uid, text=f"{title}\n\n{text}")


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    ensure_cache_fresh()
    uid = update.effective_chat.id
    data = query.data or ""

    if data == "cancel_flow":
        await cancel_cmd(update, context)
    elif data == "refresh_cache":
        await refresh_cmd(update, context)
    elif data == "menu:main":
        user_state.pop(uid, None)
        await send_msg(context, uid, HELP_TEXT, reply_markup=get_start_keyboard())
    elif data == "menu:onduty":
        user_state.pop(uid, None)
        await send_msg(context, uid, "請選擇 On-duty 操作：", reply_markup=get_onduty_menu_keyboard())
    elif data == "menu:supplier":
        user_state.pop(uid, None)
        await send_msg(
            context, uid, "請選擇 Supplier 進階管理：", reply_markup=get_supplier_menu_keyboard()
        )
    elif data.startswith("duty_list:"):
        text, markup = build_duty_list_markup(page=int(data.removeprefix("duty_list:")))
        try:
            await query.edit_message_text(text=text, reply_markup=markup, parse_mode="HTML")
        except Exception:
            await send_msg(context, uid, text, reply_markup=markup)
    elif data in FLOW_BUTTON_ROUTES:
        flow, action, step, prompt = FLOW_BUTTON_ROUTES[data]
        user_state[uid] = {"flow": flow, "action": action, "step": step}
        await send_msg(context, uid, prompt, reply_markup=cancel_btn())
    elif data.startswith("edit_pick:"):
        try:
            row = onduty_cache[int(data.removeprefix("edit_pick:"))]
            state = user_state.setdefault(uid, {"flow": "onduty", "action": "edit"})
            await prompt_duty_edit_by_row(context, uid, state, row)
        except Exception:
            await send_msg(
                context, uid, "❌ 找不到該筆關鍵字，請重新操作。", reply_markup=cancel_btn()
            )
    elif data.startswith("editkw_pick:"):
        try:
            row = onduty_cache[int(data.removeprefix("editkw_pick:"))]
            state = user_state.setdefault(uid, {"flow": "onduty", "action": "editkw"})
            await prompt_duty_editkw_by_row(context, uid, state, row)
        except Exception:
            await send_msg(
                context, uid, "❌ 找不到該筆關鍵字，請重新操作。", reply_markup=cancel_btn()
            )
    elif data.startswith("editkw_plain:"):
        try:
            row_idx = int(data.removeprefix("editkw_plain:"))
            await send_plain_by_row_idx(
                context, uid, row_idx, onduty_cache, "keyword", onduty_sheet, 1, "🏷️ 原關鍵字（純文字）"
            )
        except Exception:
            await send_msg(context, uid, "❌ 找不到原關鍵字，請重新操作。", reply_markup=cancel_btn())
    elif data.startswith("edit_plain:"):
        try:
            row_idx = int(data.removeprefix("edit_plain:"))
            await send_plain_by_row_idx(
                context, uid, row_idx, onduty_cache, "content", onduty_sheet, 2, "📄 原內容（純文字）"
            )
        except Exception:
            await send_msg(context, uid, "❌ 找不到原內容，請重新操作。", reply_markup=cancel_btn())
    elif data.startswith("sup_name_plain:"):
        try:
            row_idx = int(data.removeprefix("sup_name_plain:"))
            await send_plain_by_row_idx(
                context, uid, row_idx, supplier_cache, "supplier", supplier_sheet, 1, "✏️ 原名稱（純文字）"
            )
        except Exception:
            await send_msg(context, uid, "❌ 找不到原名稱，請重新操作。", reply_markup=cancel_btn())
    elif data.startswith("sup_info_plain:"):
        try:
            row_idx = int(data.removeprefix("sup_info_plain:"))
            await send_plain_by_row_idx(
                context, uid, row_idx, supplier_cache, "info", supplier_sheet, 3, "📝 原備註（純文字）"
            )
        except Exception:
            await send_msg(context, uid, "❌ 找不到原備註，請重新操作。", reply_markup=cancel_btn())
    elif data.startswith("duty_plain:"):
        try:
            row = onduty_cache[int(data.removeprefix("duty_plain:"))]
            kw = str(row.get("keyword", "")).strip()
            content = str(row.get("content", "")).replace("\r\n", "\n").strip() or "（無內容）"
            await context.bot.send_message(
                chat_id=uid,
                text=f"📋 {kw}（純文字）\n\n{content}",
            )
        except Exception:
            await send_msg(context, uid, "❌ 快取已更新或找不到該筆資料，請重新查詢。")
    elif data.startswith("duty:"):
        try:
            pos = int(data.removeprefix("duty:"))
            await send_onduty_row(context, uid, onduty_cache[pos], pos=pos)
        except Exception:
            await send_msg(context, uid, "❌ 找不到該筆資料，請重新查詢。")
    elif data.startswith("sup:"):
        await handle_callback_cache_item(
            context, uid, data, "sup:", supplier_cache, reply_supplier_row
        )


async def handle_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return
    uid = update.effective_chat.id
    text = (msg.text or "").strip()
    ensure_cache_fresh()

    state = user_state.get(uid)
    if state:
        flow, action, step = state.get("flow"), state.get("action"), state.get("step")

        if flow == "onduty":
            if action == "add" and step == "keyword":
                if not text:
                    await send_msg(context, uid, "❌ 關鍵字不可為空：", reply_markup=cancel_btn())
                    return
                state.update({"keyword": text, "step": "content"})
                await send_msg(
                    context,
                    uid,
                    "✍️ 請輸入值班常用語內容（要區隔段落請空一行，不空行會將多句合併為同一段落）：",
                    reply_markup=cancel_btn(),
                )
                return
            if action == "add" and step == "content":
                if not text:
                    await send_msg(context, uid, "❌ 內容不可為空：", reply_markup=cancel_btn())
                    return
                ok, err = run_sheet_op("新增值班常用語", lambda: onduty_sheet.append_row([state["keyword"], text]))
                if not ok:
                    await send_msg(context, uid, err, reply_markup=cancel_btn())
                    return
                await finish_flow(
                    context, uid, f"✅ 已新增值班常用語：<b>{html.escape(state['keyword'])}</b>"
                )
                return
            if action == "edit" and step == "keyword":
                await start_duty_edit_lookup(context, uid, text, state)
                return
            if action == "edit" and step == "content":
                if not text:
                    await send_msg(context, uid, "❌ 內容不可為空：", reply_markup=cancel_btn())
                    return
                ok, err = run_sheet_op(
                    "更新值班常用語內容", lambda: onduty_sheet.update_cell(state["row_idx"], 2, text)
                )
                if not ok:
                    await send_msg(context, uid, err, reply_markup=cancel_btn())
                    return
                await finish_flow(
                    context, uid, f"✅ 已更新值班常用語：<b>{html.escape(state['keyword'])}</b>"
                )
                return
            if action == "editkw" and step == "keyword":
                await start_duty_editkw_lookup(context, uid, text, state)
                return
            if action == "editkw" and step == "keyword_new":
                if not text:
                    await send_msg(context, uid, "❌ 新關鍵字不可為空：", reply_markup=cancel_btn())
                    return
                ok, err = run_sheet_op(
                    "更新值班常用語關鍵字", lambda: onduty_sheet.update_cell(state["row_idx"], 1, text)
                )
                if not ok:
                    await send_msg(context, uid, err, reply_markup=cancel_btn())
                    return
                await finish_flow(
                    context,
                    uid,
                    f"✅ 已將值班常用語關鍵字從 <code>{html.escape(state['keyword'])}</code> 改為 <b>{html.escape(text)}</b>",
                )
                return
            if action == "del" and step == "keyword":
                _, row = find_onduty(text)
                if not row:
                    await send_msg(
                        context, uid, f"❌ 找不到「{html.escape(text)}」", reply_markup=cancel_btn()
                    )
                    return
                row_idx = int(row["_row"])
                ok, err = run_sheet_op("刪除值班常用語", lambda: onduty_sheet.delete_rows(row_idx))
                if not ok:
                    await send_msg(context, uid, err, reply_markup=cancel_btn())
                    return
                await finish_flow(
                    context,
                    uid,
                    f"🗑️ 已刪除值班常用語：<b>{html.escape(str(row.get('keyword', text)))}</b>",
                )
                return

        if flow == "supplier":
            if action == "search_pick":
                user_state.pop(uid, None)
                await send_supplier_result(context, uid, text)
                return
            if action == "add" and step == "name":
                if not text:
                    await send_msg(context, uid, "❌ 名稱不可為空：", reply_markup=cancel_btn())
                    return
                state.update({"name": text, "step": "photo"})
                await send_msg(context, uid, "📷 請傳送遊戲商群組圖片：", reply_markup=cancel_btn())
                return
            if action == "add" and step == "photo":
                if not msg.photo:
                    await send_msg(context, uid, "❌ 請傳送圖片：", reply_markup=cancel_btn())
                    return
                try:
                    image_url = await upload_tg_photo(msg, state["name"])
                except Exception as e:
                    print(f"❌ 上傳圖片失敗: {e}")
                    await send_msg(context, uid, "❌ 上傳圖片失敗，請重傳：", reply_markup=cancel_btn())
                    return
                state.update({"image_url": image_url, "step": "info"})
                await send_msg(
                    context, uid, "📝 請輸入備註（無備註請輸入「無」）：", reply_markup=cancel_btn()
                )
                return
            if action == "add" and step == "info":
                ok, err = run_sheet_op(
                    "新增遊戲商",
                    lambda: supplier_sheet.append_row([state["name"], state["image_url"], text or "無"]),
                )
                if not ok:
                    await send_msg(context, uid, err, reply_markup=cancel_btn())
                    return
                await finish_flow(
                    context, uid, f"✅ 已新增遊戲商：<b>{html.escape(state['name'])}</b>"
                )
                return
            if action == "del":
                await start_supplier_edit(context, uid, "delete", text)
                return
            if action in SUPPLIER_PICK_MAPPING:
                await start_supplier_edit(context, uid, SUPPLIER_PICK_MAPPING[action], text)
                return
            if action == "editname":
                if not text:
                    await send_msg(context, uid, "❌ 新名稱不可為空：", reply_markup=cancel_btn())
                    return
                ok, err = run_sheet_op(
                    "更新遊戲商名稱", lambda: supplier_sheet.update_cell(state["row_idx"], 1, text)
                )
                if not ok:
                    await send_msg(context, uid, err, reply_markup=cancel_btn())
                    return
                await finish_flow(context, uid, f"✅ 已更新名稱為：<b>{html.escape(text)}</b>")
                return
            if action == "editinfo":
                ok, err = run_sheet_op(
                    "更新遊戲商備註",
                    lambda: supplier_sheet.update_cell(state["row_idx"], 3, text or "無"),
                )
                if not ok:
                    await send_msg(context, uid, err, reply_markup=cancel_btn())
                    return
                await finish_flow(context, uid, "✅ 已更新備註。")
                return
            if action == "editphoto":
                if not msg.photo:
                    await send_msg(context, uid, "❌ 請傳送新圖片：", reply_markup=cancel_btn())
                    return
                try:
                    url = await upload_tg_photo(msg, state["name"])
                except Exception as e:
                    print(f"❌ 上傳新圖片失敗: {e}")
                    await send_msg(context, uid, "❌ 上傳新圖片失敗，請重傳：", reply_markup=cancel_btn())
                    return
                ok, err = run_sheet_op(
                    "更新遊戲商圖片", lambda: supplier_sheet.update_cell(state["row_idx"], 2, url)
                )
                if not ok:
                    await send_msg(context, uid, err, reply_markup=cancel_btn())
                    return
                safe_destroy_photo(state.get("old_pid", ""))
                await finish_flow(context, uid, "✅ 已更換圖片。")
                return

    if not text:
        return

    duty_hits = rank_matches(onduty_cache, "keyword", text)
    sup_hits = rank_matches(supplier_cache, "supplier", text)

    if len(duty_hits) == 1 and not sup_hits:
        pos, row = duty_hits[0]
        await send_onduty_row(context, uid, row, pos=pos)
        return
    if len(sup_hits) == 1 and not duty_hits:
        await reply_supplier_row(context, uid, sup_hits[0][1])
        return
    if duty_hits or sup_hits:
        rows = [
            [(f"📝 {str(r.get('keyword', '')).strip()[:22]}", f"duty:{pos}")]
            for pos, r in duty_hits[:8]
        ] + [
            [(f"🎮 {str(r.get('supplier', '')).strip()[:22]}", f"sup:{pos}")]
            for pos, r in sup_hits[:8]
        ]
        await send_msg(context, uid, "找到多筆相近資料，請選擇：", reply_markup=inline_keyboard(rows))
        return

    await send_msg(
        context, uid, f"❌ 找不到「{html.escape(text)}」（Supplier 與 On-duty 皆無符合）"
    )


# ================= 5. Webhook 啟動 =================
async def main() -> None:
    refresh_cache()
    ptb_app = Application.builder().token(BOT_TOKEN).build()

    handlers = [
        CommandHandler("start", start_cmd),
        CommandHandler("cancel", cancel_cmd),
        CommandHandler("refresh", refresh_cmd),
        CommandHandler("duty_list", duty_list_cmd),
        CommandHandler("add", add_cmd),
        CommandHandler("delete", delete_cmd),
        CommandHandler("editname", editname_cmd),
        CommandHandler("editinfo", editinfo_cmd),
        CommandHandler("editphoto", editphoto_cmd),
        CommandHandler("duty_add", duty_add_cmd),
        CommandHandler("duty_edit", duty_edit_cmd),
        CommandHandler("duty_editkw", duty_editkw_cmd),
        CommandHandler("duty_del", duty_del_cmd),
        CallbackQueryHandler(callback_handler),
        MessageHandler(filters.ALL & ~filters.COMMAND, handle_all),
    ]
    for h in handlers:
        ptb_app.add_handler(h)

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
        if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
            return web.Response(status=403, text="Forbidden")
        update = Update.de_json(await request.json(), ptb_app.bot)
        await ptb_app.process_update(update)
        return web.Response(text="OK", status=200)

    web_app = web.Application()
    web_app.router.add_get("/", health)
    web_app.router.add_get("/health", health)
    web_app.router.add_post(WEBHOOK_PATH, webhook)

    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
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
