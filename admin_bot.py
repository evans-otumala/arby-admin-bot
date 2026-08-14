import os
import logging
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from supabase import create_client
from telegram import Bot, Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder, CommandHandler, CallbackQueryHandler, ContextTypes
)

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ── Environment variables ─────────────────────────────────────────────────────
ADMIN_BOT_TOKEN  = os.environ["ADMIN_BOT_TOKEN"]
USER_BOT_TOKEN   = os.environ["USER_BOT_TOKEN"]
ADMIN_GROUP_ID   = int(os.environ["ADMIN_GROUP_ID"])
SUPABASE_URL     = os.environ["SUPABASE_URL"]
SUPABASE_SERVICE_KEY = os.environ["SUPABASE_SERVICE_KEY"]
WEB_APP_URL      = os.environ["WEB_APP_URL"]

# ── Clients ───────────────────────────────────────────────────────────────────
supabase = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)

# ── Health server ─────────────────────────────────────────────────────────────
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")
    def log_message(self, *args):
        pass

def run_health_server():
    HTTPServer(("0.0.0.0", 8080), HealthHandler).serve_forever()

# ── Helpers ───────────────────────────────────────────────────────────────────
def get_counts():
    pending   = supabase.table("receipts").select("id", count="exact").eq("status", "pending").execute().count
    confirmed = supabase.table("receipts").select("id", count="exact").eq("status", "confirmed").execute().count
    rejected  = supabase.table("receipts").select("id", count="exact").eq("status", "rejected").execute().count
    return pending or 0, confirmed or 0, rejected or 0

def pick_password():
    """Grab one unused password from the pool and mark it used."""
    row = supabase.table("password_pool") \
        .select("id, password") \
        .eq("is_used", False) \
        .limit(1) \
        .execute()
    if not row.data:
        return None
    pw_id = row.data[0]["id"]
    pw    = row.data[0]["password"]
    supabase.table("password_pool").update({"is_used": True}).eq("id", pw_id).execute()
    return pw

def build_caption(email, status, pending, confirmed, rejected):
    icon = {"pending": "🟡", "confirmed": "✅", "rejected": "❌"}.get(status, "❓")
    return (
        f"{icon} *{status.upper()}*\n"
        f"📧 {email}\n\n"
        f"📊 Queue — Pending: {pending} | Confirmed: {confirmed} | Rejected: {rejected}"
    )

# ── Called by user bot webhook / Supabase trigger alternative:
#    We poll for new pending receipts that have no admin_message_id yet.
# ── Post new receipt to admin group ──────────────────────────────────────────
async def post_pending_receipts(context: ContextTypes.DEFAULT_TYPE):
    """Runs on a schedule — picks up any new receipts and posts them."""
    rows = supabase.table("receipts") \
        .select("*") \
        .eq("status", "pending") \
        .is_("admin_message_id", "null") \
        .execute()

    for receipt in (rows.data or []):
        pending, confirmed, rejected = get_counts()
        caption = build_caption(receipt["email"], "pending", pending, confirmed, rejected)

        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Confirm", callback_data=f"confirm:{receipt['id']}"),
            InlineKeyboardButton("❌ Reject",  callback_data=f"reject:{receipt['id']}"),
        ]])

        try:
            msg = await context.bot.send_photo(
                chat_id=ADMIN_GROUP_ID,
                photo=receipt["telegram_file_id"],
                caption=caption,
                parse_mode="Markdown",
                reply_markup=keyboard,
            )
            # Save the admin message ID so we can edit it later
            supabase.table("receipts") \
                .update({"admin_message_id": msg.message_id}) \
                .eq("id", receipt["id"]) \
                .execute()

            logger.info(f"Posted receipt #{receipt['id']} to admin group")

        except Exception as e:
            logger.error(f"Failed to post receipt #{receipt['id']}: {e}")

# ── Confirm / Reject button handler ──────────────────────────────────────────
async def handle_decision(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    action, receipt_id = query.data.split(":", 1)
    receipt_id = int(receipt_id)

    # Fetch receipt
    receipt_resp = supabase.table("receipts").select("*").eq("id", receipt_id).execute()
    if not receipt_resp.data:
        await query.answer("Receipt not found.", show_alert=True)
        return

    receipt = receipt_resp.data[0]

    # Guard: already decided
    if receipt["status"] != "pending":
        await query.answer(f"Already {receipt['status']}.", show_alert=True)
        return

    email   = receipt["email"]
    chat_id = receipt["telegram_chat_id"]
    user_bot = Bot(token=USER_BOT_TOKEN)

    if action == "confirm":
        password = pick_password()
        if not password:
            await query.answer("❌ Password pool is empty! Add more passwords.", show_alert=True)
            return

        # Update receipts table
        supabase.table("receipts").update({
            "status": "confirmed",
            "reviewed_at": "now()",
        }).eq("id", receipt_id).execute()

        # Update users table
        supabase.table("users").update({
            "assigned_password": password,
            "is_confirmed": True,
            "confirmed_at": "now()",
        }).eq("email", email).execute()

        # Log to used_passwords
        supabase.table("used_passwords").insert({
            "password": password,
            "assigned_to_email": email,
        }).execute()

        # Notify buyer via user bot
        try:
            await user_bot.send_message(
                chat_id=chat_id,
                text=(
                    "🎉 *Your payment has been confirmed!*\n\n"
                    "Here are your download details:\n\n"
                    f"🌐 *Download page:* {WEB_APP_URL}\n"
                    f"📧 *Email:* `{email}`\n"
                    f"🔑 *Password:* `{password}`\n\n"
                    "➡️ Visit the link, enter your email and password to download your product.\n\n"
                    "📦 *Can't open the file?* Download *RAR* from the Play Store to open it.\n\n"
                    "Thank you for your purchase! 🙏"
                ),
                parse_mode="Markdown"
            )
        except Exception as e:
            logger.error(f"Failed to notify buyer {chat_id}: {e}")

        # Update admin message caption
        pending, confirmed, rejected = get_counts()
        new_caption = build_caption(email, "confirmed", pending, confirmed, rejected)

    else:  # reject
        supabase.table("receipts").update({
            "status": "rejected",
            "reviewed_at": "now()",
        }).eq("id", receipt_id).execute()

        # Notify buyer
        try:
            await user_bot.send_message(
                chat_id=chat_id,
                text=(
                    "❌ *Your payment could not be confirmed.*\n\n"
                    "Your receipt was reviewed but we were unable to verify the payment.\n\n"
                    "If you believe this is a mistake, please contact us directly or "
                    "send /start to submit a new receipt."
                ),
                parse_mode="Markdown"
            )
        except Exception as e:
            logger.error(f"Failed to notify buyer {chat_id}: {e}")

        pending, confirmed, rejected = get_counts()
        new_caption = build_caption(email, "rejected", pending, confirmed, rejected)

    # Edit the admin group message caption (photo stays)
    try:
        await query.edit_message_caption(
            caption=new_caption,
            parse_mode="Markdown"
        )
    except Exception as e:
        logger.error(f"Failed to edit caption: {e}")

# ── /status command ───────────────────────────────────────────────────────────
async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_GROUP_ID:
        return
    pending, confirmed, rejected = get_counts()
    total = pending + confirmed + rejected
    await update.message.reply_text(
        f"📊 *Receipt Queue Status*\n\n"
        f"🟡 Pending:   {pending}\n"
        f"✅ Confirmed: {confirmed}\n"
        f"❌ Rejected:  {rejected}\n"
        f"─────────────\n"
        f"📦 Total:     {total}",
        parse_mode="Markdown"
    )

# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    threading.Thread(target=run_health_server, daemon=True).start()
    logger.info("Health server running on port 8080")

    app = ApplicationBuilder().token(ADMIN_BOT_TOKEN).build()

    # Poll for new receipts every 10 seconds
    app.job_queue.run_repeating(post_pending_receipts, interval=10, first=5)

    app.add_handler(CallbackQueryHandler(handle_decision, pattern="^(confirm|reject):"))
    app.add_handler(CommandHandler("status", status_command))

    logger.info("Admin bot starting...")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
