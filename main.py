import os
import logging
import asyncio
import time
from dataclasses import dataclass, field
from typing import Dict, Optional, Any

from dotenv import load_dotenv
from telegram import (
    Update, InlineKeyboardMarkup, InlineKeyboardButton, InputFile
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters, ConversationHandler
)

load_dotenv()
logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO
)
log = logging.getLogger("vpn-shop-bot")

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "0"))
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "dev-secret")
PORT = int(os.getenv("PORT", "10000"))
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL")
WEBHOOK_URL = os.getenv("WEBHOOK_URL", RENDER_EXTERNAL_URL)

# Persian helpers
def toman(n: int) -> str:
    s = f"{n:,}".replace(",", "٬")
    return f"{s} تومان"

def now_id() -> str:
    return str(int(time.time() * 1000))

# --- Pricing model ---
SINGLE_PLANS = [
    ("25 گیگ تک‌کاربره", 99_000),
    ("30 گیگ", 119_000),
    ("60 گیگ", 219_000),
    ("نامحدود تک‌کاربره", 289_000),
]
DOUBLE_PLANS = [
    ("30 گیگ (دوکاربره)", 129_000),
    ("60 گیگ (دوکاربره)", 229_000),
    ("نامحدود (دوکاربره)", 319_000),
]
VOLUME_PRICE_PER_GB = 4_000

# --- Conversation states ---
CAT, PLAN_SINGLE, PLAN_DOUBLE, PLAN_VOLUME_INPUT, WAITING_RECEIPT = range(5)

@dataclass
class Order:
    id: str
    user_id: int
    username: Optional[str]
    category: str  # single|double|volume
    plan_title: Optional[str] = None
    volume_gb: Optional[int] = None
    price: int = 0
    status: str = "initiated"  # initiated|awaiting_receipt|pending_admin|approved|rejected|delivered
    admin_msg_id: Optional[int] = None

orders: Dict[str, Order] = {}
user_active_order: Dict[int, str] = {}  # user_id -> order_id
admin_deliver_target: Optional[str] = None  # await next admin message for delivery

CARD_NUMBER = "6219861864838379"
CARD_NAME = "به نام امیررضا بیگلری"

# --- UI Builders ---
def cat_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("۱) کانفیگ تک‌کاربره", callback_data="cat:single")],
        [InlineKeyboardButton("۲) کانفیگ دوکاربره", callback_data="cat:double")],
        [InlineKeyboardButton("۳) کاربر آزاد (حجمی)", callback_data="cat:volume")],
    ])

def plans_keyboard(plans, prefix):
    rows = []
    for i, (title, price) in enumerate(plans, start=1):
        rows.append([InlineKeyboardButton(f"{i}) {title} — {toman(price)}", callback_data=f"plan:{prefix}:{i-1}")])
    rows.append([InlineKeyboardButton("⬅️ بازگشت", callback_data="back:cat")])
    return InlineKeyboardMarkup(rows)

def confirm_keyboard(order_id: str):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ ثبت سفارش", callback_data=f"confirm:{order_id}")],
        [InlineKeyboardButton("❌ انصراف", callback_data="cancel")]
    ])

def admin_decision_kb(order_id: str):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ تایید", callback_data=f"approve:{order_id}"),
            InlineKeyboardButton("❌ رد", callback_data=f"reject:{order_id}")
        ],
        [InlineKeyboardButton("📦 آماده ارسال (deliver)", callback_data=f"prepdeliver:{order_id}")]
    ])

# --- Start / Help ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "سلام! به ربات فروش VPN خوش آمدی. یکی از گزینه‌های زیر را انتخاب کن:",
        reply_markup=cat_keyboard()
    )
    return CAT

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "/start - شروع\n"
        "/help - راهنما\n"
        "/orders - سفارش‌های اخیر (ادمین)\n"
        "/deliver <order_id> - ارسال کانفیگ به مشتری (ادمین)\n"
    )

# --- Category selection ---
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "back:cat":
        await query.edit_message_text("به منوی اصلی برگشتیم. دسته‌بندی را انتخاب کن:", reply_markup=cat_keyboard())
        return CAT

    if data.startswith("cat:"):
        cat = data.split(":")[1]
        if cat == "single":
            await query.edit_message_text("پلن تک‌کاربره را انتخاب کن:", reply_markup=plans_keyboard(SINGLE_PLANS, "single"))
            return PLAN_SINGLE
        elif cat == "double":
            await query.edit_message_text("پلن دوکاربره را انتخاب کن:", reply_markup=plans_keyboard(DOUBLE_PLANS, "double"))
            return PLAN_DOUBLE
        elif cat == "volume":
            await query.edit_message_text("حجم مورد نظر خود را به گیگ وارد کنید (مثلاً 40):")
            context.user_data["category"] = "volume"
            return PLAN_VOLUME_INPUT

    if data.startswith("plan:"):
        _, prefix, idxs = data.split(":")
        idx = int(idxs)
        if prefix == "single":
            title, price = SINGLE_PLANS[idx]
            cat = "single"
        else:
            title, price = DOUBLE_PLANS[idx]
            cat = "double"

        order_id = now_id()
        user = update.effective_user
        order = Order(
            id=order_id,
            user_id=user.id,
            username=user.username,
            category=cat,
            plan_title=title,
            price=price,
            status="initiated"
        )
        orders[order_id] = order
        user_active_order[user.id] = order_id

        summary = f"🧾 خلاصه سفارش:\nدسته: {'تک‌کاربره' if cat=='single' else 'دوکاربره'}\nپلن: {title}\nمبلغ: {toman(price)}"
        await query.edit_message_text(summary, reply_markup=confirm_keyboard(order_id))
        return CAT

    if data.startswith("confirm:"):
        order_id = data.split(":")[1]
        order = orders.get(order_id)
        if not order:
            await query.edit_message_text("سفارش یافت نشد.")
            return CAT
        order.status = "awaiting_receipt"
        text = (
            "برای تکمیل خرید، مبلغ را به کارت زیر واریز کنید و سپس **رسید را به صورت عکس** ارسال نمایید:\n\n"
            f"💳 {CARD_NUMBER}\n{CARD_NAME}\n\n"
            "پس از ارسال رسید، سفارش شما بررسی می‌شود."
        )
        await query.edit_message_text(text, parse_mode="Markdown")
        return WAITING_RECEIPT

    if data.startswith("approve:") or data.startswith("reject:"):
        order_id = data.split(":")[1]
        order = orders.get(order_id)
        if not order or update.effective_user.id != ADMIN_CHAT_ID:
            return
        if data.startswith("approve:"):
            order.status = "approved"
            await context.bot.send_message(chat_id=order.user_id, text="✅ سفارش شما ثبت شد و به زودی کانفیگ برای شما ارسال می‌شود.")
            await query.edit_message_reply_markup(reply_markup=None)
        else:
            order.status = "rejected"
            await context.bot.send_message(chat_id=order.user_id, text="❌ پرداخت شما تایید نشد. لطفاً با پشتیبانی تماس بگیرید.")
            await query.edit_message_reply_markup(reply_markup=None)

    if data.startswith("prepdeliver:"):
        # Convenience: set deliver target for admin
        order_id = data.split(":")[1]
        if update.effective_user.id != ADMIN_CHAT_ID:
            return
        context.bot_data["deliver_target"] = order_id
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(f"حالت ارسال فعال شد. پیام/فایل بعدی شما برای order_id={order_id} به مشتری ارسال می‌شود. یا از /deliver {order_id} استفاده کنید.")

# --- Volume plan input ---
async def on_volume_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.effective_message.text.strip()
    if not text.isdigit():
        await update.effective_message.reply_text("عدد صحیح به گیگ وارد کنید. مثال: 40")
        return PLAN_VOLUME_INPUT
    gb = int(text)
    if gb <= 0:
        await update.effective_message.reply_text("حجم باید بزرگتر از صفر باشد.")
        return PLAN_VOLUME_INPUT
    price = gb * VOLUME_PRICE_PER_GB
    order_id = now_id()
    user = update.effective_user
    order = Order(
        id=order_id,
        user_id=user.id,
        username=user.username,
        category="volume",
        plan_title=f"{gb} گیگ (کاربر آزاد)",
        volume_gb=gb,
        price=price,
        status="initiated"
    )
    orders[order_id] = order
    user_active_order[user.id] = order_id
    summary = f"🧾 خلاصه سفارش:\nدسته: کاربر آزاد (حجمی)\nپلن: {gb} گیگ\nمبلغ: {toman(price)}"
    await update.effective_message.reply_text(summary, reply_markup=confirm_keyboard(order_id))
    return CAT

# --- Receipt handling ---
async def on_photo_or_doc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    order_id = user_active_order.get(user_id)
    if not order_id:
        return
    order = orders.get(order_id)
    if not order or order.status != "awaiting_receipt":
        return

    # Get file info (photo or doc)
    file_id = None
    if update.message.photo:
        file_id = update.message.photo[-1].file_id
    elif update.message.document and update.message.document.mime_type.startswith("image/"):
        file_id = update.message.document.file_id

    if not file_id:
        await update.effective_message.reply_text("لطفاً رسید را به صورت «عکس» ارسال کنید.")
        return

    order.status = "pending_admin"
    # Forward to admin with inline buttons
    caption = (
        "🧾 رسید پرداخت جدید\n"
        f"Order ID: {order.id}\n"
        f"کاربر: @{order.username or '-'} ({order.user_id})\n"
        f"دسته/پلن: {order.plan_title}\n"
        f"مبلغ: {toman(order.price)}"
    )
    msg = await context.bot.send_photo(
        chat_id=ADMIN_CHAT_ID,
        photo=file_id,
        caption=caption,
        reply_markup=admin_decision_kb(order.id),
    )
    order.admin_msg_id = msg.message_id
    await update.effective_message.reply_text("رسید دریافت شد ✅\nسفارش شما در مرحلهٔ بررسی قرار گرفت.")

# --- Admin: orders list ---
async def orders_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_CHAT_ID:
        return
    # show last 10 orders
    last = list(orders.values())[-10:]
    if not last:
        await update.effective_message.reply_text("سفارشی نداریم.")
        return
    lines = []
    for o in last:
        lines.append(f"{o.id} — {o.plan_title} — {toman(o.price)} — {o.status}")
    await update.effective_message.reply_text("آخرین سفارش‌ها:\n" + "\n".join(lines))

# --- Admin: deliver flow ---
async def deliver_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_CHAT_ID:
        return
    args = context.args
    if not args:
        await update.effective_message.reply_text("استفاده: /deliver <order_id>")
        return
    order_id = args[0]
    if order_id not in orders:
        await update.effective_message.reply_text("order_id نامعتبر است.")
        return
    context.bot_data["deliver_target"] = order_id
    await update.effective_message.reply_text(f"حالت ارسال فعال شد. پیام/فایل بعدی شما به مشتری سفارش {order_id} ارسال می‌شود.")

async def admin_any_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # If admin is in deliver mode, forward next message to user
    if update.effective_user.id != ADMIN_CHAT_ID:
        return
    order_id = context.bot_data.get("deliver_target")
    if not order_id:
        return
    order = orders.get(order_id)
    if not order:
        await update.effective_message.reply_text("order_id نامعتبر/منقضی.")
        context.bot_data["deliver_target"] = None
        return

    # Forward content to customer
    if update.message.document:
        await context.bot.send_document(chat_id=order.user_id, document=update.message.document.file_id, caption="📦 کانفیگ شما:")
    elif update.message.photo:
        await context.bot.send_photo(chat_id=order.user_id, photo=update.message.photo[-1].file_id, caption="📦 کانفیگ شما:")
    elif update.message.text:
        await context.bot.send_message(chat_id=order.user_id, text="📦 کانفیگ شما:\n" + update.message.text)
    else:
        await update.effective_message.reply_text("نوع پیام پشتیبانی نمی‌شود. متن/عکس/فایل ارسال کنید.")
        return

    order.status = "delivered"
    context.bot_data["deliver_target"] = None
    await update.effective_message.reply_text("✅ برای مشتری ارسال شد.")

# --- Webhook setup & app ---
async def post_init(app: Application):
    if app.bot_data.get("use_polling"):
        return
    if not WEBHOOK_URL:
        log.warning("WEBHOOK_URL/RENDER_EXTERNAL_URL not set; webhook won't be configured.")
        return
    url = WEBHOOK_URL.rstrip("/") + "/webhook"
    await app.bot.set_webhook(url=url, secret_token=WEBHOOK_SECRET, drop_pending_updates=True)
    log.info("Webhook set to %s", url)

def build_application() -> Application:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN must be set.")

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    # Conversation for order
    conv = ConversationHandler(
        entry_points=[
            CommandHandler("start", start),
        ],
        states={
            CAT: [CallbackQueryHandler(on_button)],
            PLAN_SINGLE: [CallbackQueryHandler(on_button)],
            PLAN_DOUBLE: [CallbackQueryHandler(on_button)],
            PLAN_VOLUME_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_volume_input)],
            WAITING_RECEIPT: [MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_photo_or_doc)],
        },
        fallbacks=[
            CommandHandler("help", help_cmd),
        ],
        allow_reentry=True,
    )
    app.add_handler(conv)

    # Global handlers
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("orders", orders_cmd))
    app.add_handler(CommandHandler("deliver", deliver_cmd))

    # Admin capture for deliver content
    app.add_handler(MessageHandler(filters.ALL, admin_any_message))

    return app

async def run_polling():
    app = build_application()
    app.bot_data["use_polling"] = True
    await app.initialize()
    await app.start()
    log.info("Bot started in polling mode.")
    await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    await app.updater.wait()
    await app.stop()
    await app.shutdown()

async def run_webhook():
    app = build_application()
    await app.initialize()
    await app.start()
    await app.run_webhook(
        listen="0.0.0.0",
        port=PORT,
        secret_token=WEBHOOK_SECRET,
        webhook_url=WEBHOOK_URL.rstrip("/") + "/webhook" if WEBHOOK_URL else None,
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )
    await app.stop()
    await app.shutdown()

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--polling", action="store_true", help="Run in polling mode (local dev)")
    args = parser.parse_args()

    if args.polling:
        asyncio.run(run_polling())
    else:
        asyncio.run(run_webhook())
