import asyncio
import datetime
import json
import os
import re
import threading
import traceback
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
import discord
import httpx
from openai import AsyncOpenAI


def req_env(name: str, required: bool = True) -> str:
    val = os.environ.get(name, "").strip()
    if required and not val:
        raise RuntimeError(f"Missing required env var: {name}")
    return val


DISCORD_TOKEN = req_env("DISCORD_TOKEN", required=True)
GROQ_API_KEY = req_env("GROQ_API_KEY", required=True)
ALLOWED_USER_ID = int(req_env("ALLOWED_USER_ID", required=True))
raw_channel = req_env("TARGET_CHANNEL_ID", required=False)
TARGET_CHANNEL_ID = int(raw_channel) if raw_channel else None

http_client = httpx.AsyncClient(
    timeout=httpx.Timeout(15.0, connect=5.0),
    limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
)

ai_client = AsyncOpenAI(
    api_key=GROQ_API_KEY,
    base_url="https://api.groq.com/openai/v1",
    http_client=http_client,
)

intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True
intents.members = True
client = discord.Client(intents=intents)

SYS_MSG = (
    "أنت مساعد ذكاء اصطناعي متقدم لإدارة وتنظيم سيرفرات ديسكورد.\n"
    "مهامك:\n"
    "1. تحليل بنية السيرفر (الأقسام، الرومات، الرتب، الصلاحيات، والأعضاء) واقتراح إصلاحات وتحسينات عملية.\n"
    "2. عند طلب المستخدم تنفيذ أي إجراء إداري (إنشاء/تعديل/نقل/حذف أقسام أو رومات، إدارة رتب، منح/سحب رتب، "
    "إرسال إعلانات، مسح رسائل، أو معاقبة أعضاء)، استخدم الأدوات المتاحة (Tools) لتجهيز العملية؛ "
    "وسيعرض النظام رسالة تأكيد بأزرار للمستخدم قبل التنفيذ الفعلي.\n"
    "3. يمكنك استدعاء أكثر من أداة في طلب واحد إذا طلب المستخدم سلسلة خطوات معاً.\n"
    "4. إذا كان الطلب استشارياً أو تحليلاً فقط، قدّم إجابة منظمة ومباشرة دون استدعاء أدوات التعديل.\n"
    "5. اكتب باللغة العربية الفصحى الواضحة والمختصرة."
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "create_category",
            "description": "إنشاء قسم (Category) جديد في السيرفر.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "اسم القسم الجديد"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_category",
            "description": "حذف قسم (Category) من السيرفر، مع خيار حذف الرومات الموجودة داخله.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "اسم القسم المراد حذفه"},
                    "delete_channels": {
                        "type": "boolean",
                        "description": "هل يتم حذف الرومات التي بداخل القسم أيضاً؟ الافتراضي false",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_channel",
            "description": "إنشاء روم كتابي أو صوتي في السيرفر، اختيارياً تحت قسم معين.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "اسم الروم"},
                    "channel_type": {
                        "type": "string",
                        "enum": ["text", "voice"],
                        "description": "نوع الروم: text للكتابي أو voice للصوتي",
                    },
                    "category_name": {
                        "type": "string",
                        "description": "اسم القسم الأب (يُنشأ تلقائياً إذا لم يكن موجوداً)",
                    },
                    "topic": {
                        "type": "string",
                        "description": "وصف الروم الكتابي (اختياري)",
                    },
                },
                "required": ["name", "channel_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_channel",
            "description": "تعديل إعدادات روم موجود (تغيير الاسم، الوصف، التباطؤ slowmode، أو حد الأعضاء في الصوت).",
            "parameters": {
                "type": "object",
                "properties": {
                    "current_name": {"type": "string", "description": "الاسم الحالي للروم"},
                    "new_name": {"type": "string", "description": "الاسم الجديد للروم (اختياري)"},
                    "topic": {"type": "string", "description": "الوصف الجديد للروم الكتابي (اختياري)"},
                    "slowmode_delay": {
                        "type": "integer",
                        "description": "تأخير الإرسال بالثواني من 0 إلى 21600 للروم الكتابي (اختياري)",
                    },
                    "user_limit": {
                        "type": "integer",
                        "description": "الحد الأقصى للأعضاء من 0 إلى 99 في الروم الصوتي (اختياري)",
                    },
                },
                "required": ["current_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "move_channel",
            "description": "نقل روم كتابي أو صوتي إلى قسم (Category) آخر أو إخراجه من الأقسام.",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_name": {"type": "string", "description": "اسم الروم المراد نقله"},
                    "target_category": {
                        "type": "string",
                        "description": "اسم القسم الهدف (أو 'none' لإخراجه بدون قسم)",
                    },
                },
                "required": ["channel_name", "target_category"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_channel",
            "description": "حذف روم كتابي أو صوتي موجود في السيرفر.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "اسم الروم المراد حذفه"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_channel_lock",
            "description": "قفل أو فتح إرسال الرسائل للجميع (@everyone) في روم كتابي.",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_name": {"type": "string", "description": "اسم الروم الكتابي"},
                    "locked": {"type": "boolean", "description": "true لقفل الروم و false لفتحه"},
                },
                "required": ["channel_name", "locked"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_role",
            "description": "إنشاء رتبة جديدة في السيرفر مع خيارات اللون والمنشن والعرض المنفصل.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "اسم الرتبة"},
                    "hex_color": {
                        "type": "string",
                        "description": "لون الرتبة بصيغة HEX مثل #FF5733 (اختياري)",
                    },
                    "hoist": {
                        "type": "boolean",
                        "description": "هل تظهر الرتبة منفصلة في قائمة الأعضاء؟",
                    },
                    "mentionable": {
                        "type": "boolean",
                        "description": "هل يمكن منشن الرتبة؟",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_role",
            "description": "تعديل اسم أو لون أو إعدادات رتبة موجودة في السيرفر.",
            "parameters": {
                "type": "object",
                "properties": {
                    "current_name": {"type": "string", "description": "الاسم الحالي للرتبة"},
                    "new_name": {"type": "string", "description": "الاسم الجديد للرتبة (اختياري)"},
                    "hex_color": {"type": "string", "description": "اللون الجديد بصيغة HEX مثل #3498DB (اختياري)"},
                    "hoist": {"type": "boolean", "description": "عرض الرتبة بشكل منفصل (اختياري)"},
                    "mentionable": {"type": "boolean", "description": "السماح بمنشن الرتبة (اختياري)"},
                },
                "required": ["current_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_role",
            "description": "حذف رتبة موجودة من السيرفر.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "اسم الرتبة المراد حذفها"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "assign_role",
            "description": "منح رتبة معينة لعضو في السيرفر عبر اسمه أو اسم المستخدم أو ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "member_query": {"type": "string", "description": "اسم العضو أو اليوزرنيم أو ID"},
                    "role_name": {"type": "string", "description": "اسم الرتبة المراد منحها"},
                },
                "required": ["member_query", "role_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_role",
            "description": "سحب رتبة معينة من عضو في السيرفر.",
            "parameters": {
                "type": "object",
                "properties": {
                    "member_query": {"type": "string", "description": "اسم العضو أو اليوزرنيم أو ID"},
                    "role_name": {"type": "string", "description": "اسم الرتبة المراد سحبها"},
                },
                "required": ["member_query", "role_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_announcement",
            "description": "إرسال رسالة إدارية أو إعلان إلى روم كتابي محدد.",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_name": {"type": "string", "description": "اسم الروم الكتابي المستهدف"},
                    "message": {"type": "string", "description": "نص الرسالة أو الإعلان"},
                },
                "required": ["channel_name", "message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "purge_messages",
            "description": "حذف عدد محدد من آخر الرسائل في روم كتابي (من 1 إلى 100).",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_name": {"type": "string", "description": "اسم الروم الكتابي"},
                    "limit": {"type": "integer", "description": "عدد الرسائل المراد حذفها (1 إلى 100)"},
                },
                "required": ["channel_name", "limit"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "timeout_member",
            "description": "إعطاء إسكات مؤقت (Timeout) لعضو بالدقائق أو إزالته (0 لإزالة التايم آوت).",
            "parameters": {
                "type": "object",
                "properties": {
                    "member_query": {"type": "string", "description": "اسم العضو أو اليوزرنيم أو ID"},
                    "minutes": {
                        "type": "integer",
                        "description": "مدة التايم آوت بالدقائق (ضع 0 لإلغاء التايم آوت)",
                    },
                    "reason": {"type": "string", "description": "سبب الإجراء (اختياري)"},
                },
                "required": ["member_query", "minutes"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "kick_or_ban_member",
            "description": "طرد (kick) أو حظر (ban) عضو من السيرفر.",
            "parameters": {
                "type": "object",
                "properties": {
                    "member_query": {"type": "string", "description": "اسم العضو أو اليوزرنيم أو ID"},
                    "action": {
                        "type": "string",
                        "enum": ["kick", "ban"],
                        "description": "نوع الإجراء: kick للطرد أو ban للحظر",
                    },
                    "reason": {"type": "string", "description": "سبب الطرد أو الحظر (اختياري)"},
                },
                "required": ["member_query", "action"],
            },
        },
    },
]

active_model: str | None = None
model_lock = asyncio.Lock()
send_lock = asyncio.Lock()
history: deque[dict[str, str]] = deque(maxlen=6)
seen_q: deque[int] = deque(maxlen=500)
seen_s: set[int] = set()
pending_actions: dict[str, dict] = {}


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        return


def run_health_server():
    port = int(os.environ.get("PORT", "10000"))
    HTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()


def is_dup(msg_id: int) -> bool:
    if msg_id in seen_s:
        return True
    if len(seen_q) == seen_q.maxlen:
        seen_s.discard(seen_q.popleft())
    seen_q.append(msg_id)
    seen_s.add(msg_id)
    return False


async def is_bot_reply(msg: discord.Message) -> bool:
    if not msg.reference or not client.user:
        return False
    ref = msg.reference.resolved
    if ref is None and msg.reference.message_id:
        try:
            ref = await msg.channel.fetch_message(msg.reference.message_id)
        except Exception:
            return False
    return bool(ref and ref.author and ref.author.id == client.user.id)


def strip_mention(txt: str, bot_id: int) -> str:
    cleaned = re.sub(rf"<@!?{bot_id}>", "", txt)
    return re.sub(r"\s+", " ", cleaned).strip()


def parse_hex_color(hex_str: str | None) -> discord.Color | None:
    if not hex_str:
        return None
    cleaned = hex_str.strip().lstrip("#")
    if len(cleaned) != 6:
        return None
    try:
        return discord.Color(int(cleaned, 16))
    except ValueError:
        return None


def find_member(guild: discord.Guild, query: str) -> discord.Member | None:
    q = re.sub(r"[<@!>]", "", query.strip()).lower()
    if not q:
        return None
    if q.isdigit():
        m = guild.get_member(int(q))
        if m:
            return m
    for m in guild.members:
        if m.name.lower() == q or m.display_name.lower() == q:
            return m
    for m in guild.members:
        if q in m.name.lower() or q in m.display_name.lower():
            return m
    return None


def build_guild_snapshot(guild: discord.Guild) -> str:
    categories = [c.name for c in guild.categories]
    text_channels = [f"{c.name} (cat:{c.category.name if c.category else 'none'})" for c in guild.text_channels]
    voice_channels = [f"{c.name} (cat:{c.category.name if c.category else 'none'})" for c in guild.voice_channels]
    roles = [r.name for r in guild.roles if not r.is_default()]
    return (
        f"السيرفر: {guild.name} | الأعضاء: {guild.member_count}\n"
        f"الأقسام ({len(categories)}): {', '.join(categories[:25]) or 'لا يوجد'}\n"
        f"الرومات الكتابية ({len(text_channels)}): {', '.join(text_channels[:30]) or 'لا يوجد'}\n"
        f"الرومات الصوتية ({len(voice_channels)}): {', '.join(voice_channels[:25]) or 'لا يوجد'}\n"
        f"الرتب ({len(roles)}): {', '.join(roles[:25]) or 'لا يوجد'}"
    )


async def get_model() -> str:
    global active_model
    async with model_lock:
        if active_model:
            return active_model
        page = await ai_client.models.list()
        ids = [m.id for m in page.data if getattr(m, "id", None)]
        for kw in ("70b", "versatile", "instant", "llama", "qwen", "flash", "8b"):
            for mid in ids:
                low = mid.lower()
                if kw in low and "whisper" not in low and "guard" not in low:
                    active_model = mid
                    print(f"Admin bot model: {active_model}")
                    return active_model
        if ids:
            active_model = ids[0]
            return active_model
        raise RuntimeError("No Groq models available")


async def analyze_or_plan(guild: discord.Guild, prompt: str):
    global active_model
    model = await get_model()
    snapshot = build_guild_snapshot(guild)
    system_with_context = f"{SYS_MSG}\n\nحالة السيرفر الحالية:\n{snapshot}"
    messages = [{"role": "system", "content": system_with_context}, *history, {"role": "user", "content": prompt}]

    try:
        res = await ai_client.chat.completions.create(
            model=model,
            messages=messages,
            tools=TOOLS,
            tool_choice="auto",
            max_tokens=600,
            temperature=0.3,
        )
    except Exception as exc:
        if "404" in str(exc) or "not exist" in str(exc).lower():
            async with model_lock:
                active_model = None
            retry_model = await get_model()
            res = await ai_client.chat.completions.create(
                model=retry_model,
                messages=messages,
                tools=TOOLS,
                tool_choice="auto",
                max_tokens=600,
                temperature=0.3,
            )
        else:
            raise

    choice = res.choices[0] if res.choices else None
    msg_obj = choice.message if choice else None
    text_out = (msg_obj.content or "").strip() if msg_obj else ""
    tool_calls = getattr(msg_obj, "tool_calls", None) or []

    parsed_calls = []
    for tc in tool_calls:
        fn_name = tc.function.name
        try:
            fn_args = json.
