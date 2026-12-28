import asyncio
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
import aiohttp
import phonenumbers

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("otp_forwarder")

BOT_TOKEN = os.getenv("OTP_FORWARDER_BOT_TOKEN", os.getenv("USER_BOT_TOKEN", "")).strip()
OTP_GROUP_RAW = os.getenv("OTP_GROUP_ID", "").strip()
CHANNEL_URL = os.getenv("CHANNEL_URL", "").strip()
NUMBER_BOT_URL = os.getenv("NUMBER_BOT_URL", "").strip()

POLL_SECONDS = max(5, int(os.getenv("FORWARDER_POLL_SECONDS", "8")))
MAX_AGE_MIN = max(1, int(os.getenv("FORWARDER_MAX_AGE_MIN", "1440")))
PANEL_TZ_OFFSET_HOURS = float(os.getenv("FORWARDER_PANEL_TZ_OFFSET_HOURS", "0"))
BOOTSTRAP_SKIP = os.getenv("FORWARDER_BOOTSTRAP_SKIP", "0").strip().lower() in ("1", "true", "yes", "on")
SEEN_FILE = os.getenv("FORWARDER_SEEN_FILE", "forwarder_seen.json").strip() or "forwarder_seen.json"
SEEN_RETENTION_SEC = 86400 * 3
RINZY_RECORDS = max(1, int(os.getenv("RINZY_RECORDS", os.getenv("CRAPI_RECORDS", "50"))))
DEAD_PANEL_BACKOFF_SEC = max(60, int(os.getenv("FORWARDER_DEAD_BACKOFF_SEC", "300")))


def parse_chat_id(raw: str):
    s = (raw or "").strip()
    if not s:
        return None
    if s.lstrip("-").isdigit():
        return int(s)
    return s


def clean_env_json(raw: str) -> str:
    if not raw:
        return ""
    s = raw.strip()
    if (s.startswith("'") and s.endswith("'")) or (s.startswith('"') and s.endswith('"')):
        s = s[1:-1].strip()
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\r\n\t]+", " ", s)
    return s


def load_panels() -> list[dict]:
    panels: list[dict] = []

    named_env_panels = [
        ("PrimeSMS", "PRIME_API_URL", "PRIME_API_TOKEN", "cdr_token"),
        ("SevenOneTel", "SEVEN_API_URL", "SEVEN_API_TOKEN", "cdrs"),
        ("IVASMS-1", "IVASMS1_API_URL", "IVASMS1_API_KEY", "default"),
        ("IVASMS-2", "IVASMS2_API_URL", "IVASMS2_API_KEY", "default"),
        ("Rinzy", "RINZY_API_URL", "RINZY_API_KEY", "rinzy"),
        ("Agent-API", "AGENT_API_URL", "AGENT_API_KEY", "custom"),
        ("Lovable-SMS", "LOVABLE_API_URL", "LOVABLE_API_KEY", "custom"),
    ]
    for name, url_var, key_var, ptype in named_env_panels:
        url = os.getenv(url_var, "").strip().rstrip("/")
        key = os.getenv(key_var, "").strip()
        if name == "Rinzy" and (not url or not key):
            url = url or os.getenv("CRAPI_API_URL", "").strip().rstrip("/")
            key = key or os.getenv("CRAPI_API_KEY", "").strip()
        if url and key:
            panels.append({"name": name, "base_url": url, "api_key": key, "type": ptype})

    if panels:
        return panels

    raw_json = clean_env_json(os.getenv("PANELS_JSON", ""))
    if raw_json:
        try:
            arr = json.loads(raw_json)
            if isinstance(arr, list):
                for idx, item in enumerate(arr, 1):
                    if not isinstance(item, dict):
                        continue
                    url = str(item.get("url") or item.get("base_url") or "").strip().rstrip("/")
                    key = str(item.get("key") or item.get("api_key") or item.get("token") or "").strip()
                    name = str(item.get("name") or f"Panel-{idx}").strip()
                    if name.lower() in ("crapi-stats", "crapi"):
                        name = "Rinzy"
                    ptype = str(item.get("type") or "").strip().lower()
                    if url and key:
                        panels.append({"name": name, "base_url": url, "api_key": key, "type": ptype})
        except Exception as e:
            log.error("PANELS_JSON parse error: %s", e)

    if not panels:
        urls = [u.strip().rstrip("/") for u in os.getenv("PANEL_URLS", "").split(",") if u.strip()]
        keys = [k.strip() for k in os.getenv("PANEL_KEYS", "").split(",") if k.strip()]
        for idx, url in enumerate(urls):
            key = keys[idx] if idx < len(keys) else (keys[0] if len(keys) == 1 else "")
            if url and key:
                panels.append({"name": f"Panel-{idx+1}", "base_url": url, "api_key": key, "type": ""})

    return panels


def load_seen() -> dict[str, int]:
    if not os.path.exists(SEEN_FILE):
        return {}
    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if not isinstance(data, dict):
                return {}
            out: dict[str, int] = {}
            for k, v in data.items():
                try:
                    out[str(k)] = int(v)
                except Exception:
                    continue
            return out
    except Exception:
        return {}


def save_seen(seen: dict[str, int]):
    try:
        parent = os.path.dirname(SEEN_FILE)
        if parent:
            os.makedirs(parent, exist_ok=True)
        now_ts = int(datetime.now(timezone.utc).timestamp())
        trimmed = {k: v for k, v in seen.items() if now_ts - int(v) < SEEN_RETENTION_SEC}
        tmp_path = SEEN_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(trimmed, f)
        os.replace(tmp_path, SEEN_FILE)
    except Exception as e:
        log.warning("Could not save seen cache: %s", e)


def digits_only(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def iso_to_flag(iso: str) -> str:
    if iso and len(iso) == 2 and iso.isalpha():
        return "".join(chr(0x1F1E6 + ord(c) - 65) for c in iso.upper())
    return "🌍"


def detect_country_info(raw_number: str) -> tuple[str, str, str]:
    dg = digits_only(raw_number)
    if not dg:
        return "🌍", "UN", ""
    try:
        parsed = phonenumbers.parse("+" + dg)
        iso = (
            phonenumbers.region_code_for_number(parsed)
            or phonenumbers.region_code_for_country_code(parsed.country_code)
            or "UN"
        )
        flg = iso_to_flag(iso)
        cc = str(parsed.country_code or "")
        return flg, iso.upper(), cc
    except Exception:
        return "🌍", "UN", dg[:3]


def detect_service_logo(text: str, msg: dict | None = None) -> str:
    extra_parts = [text or ""]
    if isinstance(msg, dict):
        for k in ("cli", "service", "app", "sender", "from", "source"):
            v = msg.get(k)
            if v:
                extra_parts.append(str(v))
    low = " ".join(extra_parts).lower()

    service_rules: list[tuple[tuple[str, ...], str]] = [
        (("whatsapp", "wa business", "wa ", "واتساب"), "ws"),
        (("telegram", "tg "), "TG"),
        (("google", "gmail", "youtube"), "🔵"),
        (("facebook", "fb ", "meta"), "📘"),
        (("instagram", "insta", "ig "), "📸"),
        (("tiktok",), "🎵"),
        (("twitter", "x.com"), "🐦"),
        (("amazon",), "📦"),
        (("netflix",), "🎬"),
        (("uber",), "🚗"),
        (("paypal",), "💳"),
        (("microsoft", "outlook", "hotmail"), "🪟"),
        (("apple", "icloud"), "🍎"),
        (("steam",), "🎮"),
        (("discord",), "👾"),
        (("imo",), "📞"),
        (("viber",), "💜"),
        (("snapchat",), "👻"),
        (("linkedin",), "💼"),
    ]
    for keywords, logo in service_rules:
        if any(kw in low for kw in keywords):
            return logo
    return "📩"


LANGUAGE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "English": (
        "your", "code", "verification", "verify", "otp", "login", "sign in",
        "account", "whatsapp", "telegram", "do not share", "don't share", "others",
        "expires", "security", "passcode",
    ),
    "French": (
        "votre", "code de vérification", "vérification", "partagez", "partager",
        "confidentiel", "connexion", "compte", "valable",
    ),
    "Spanish": (
        "código", "verificación", "verificar", "tu código", "no compartas",
        "compartir", "cuenta", "seguridad", "acceso",
    ),
    "Portuguese": (
        "código", "seu código", "confirmação", "verificação", "não compartilhe",
        "compartilhar", "conta", "segurança",
    ),
    "Arabic": (
        "رمز", "كود", "التحقق", "تفعيل", "واتساب", "تليجرام", "تشارك", "مشاركة",
    ),
    "Bengali": (
        "কোড", "যাচাই", "ওটিপি", "শেয়ার", "অ্যাকাউন্ট", "নিরাপত্তা",
    ),
    "Hindi": (
        "कोड", "सत्यापन", "ओटीपी", "साझा", "खाता",
    ),
    "Turkish": (
        "kod", "doğrulama", "hesap", "paylaşmayın", "güvenlik",
    ),
    "Indonesian": (
        "kode", "verifikasi", "akun", "jangan bagikan", "keamanan",
    ),
    "Russian": (
        "код", "подтверждения", "аккаунт", "никому", "безопасность",
    ),
    "German": (
        "code", "bestätigungscode", "verifizierung", "teilen", "konto", "sicherheit",
    ),
    "Italian": (
        "codice", "verifica", "account", "condividere", "sicurezza",
    ),
}


def detect_language_name(text: str, iso_hint: str = "") -> str:
    t = (text or "").strip()
    if not t:
        return "English"

    script_rules: list[tuple[str, str]] = [
        (r"[\u0980-\u09FF]", "Bengali"),
        (r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]", "Arabic"),
        (r"[\u0900-\u097F]", "Hindi"),
        (r"[\u0400-\u04FF]", "Russian"),
        (r"[\u4E00-\u9FFF]", "Chinese"),
        (r"[\u3040-\u30FF]", "Japanese"),
        (r"[\uAC00-\uD7AF]", "Korean"),
        (r"[\u0E00-\u0E7F]", "Thai"),
        (r"[\u0370-\u03FF]", "Greek"),
    ]
    for pattern, lang in script_rules:
        if re.search(pattern, t):
            return lang

    low = re.sub(r"[^a-zà-öø-ÿ0-9\s']", " ", t.lower())
    tokens = set(low.split())
    scores: dict[str, int] = {}

    for lang, keywords in LANGUAGE_KEYWORDS.items():
        score = 0
        for kw in keywords:
            if " " in kw:
                if kw in low:
                    score += 2
            elif kw in tokens:
                score += 1
        if score > 0:
            scores[lang] = score

    if scores:
        best_score = max(scores.values())
        top_langs = [k for k, v in scores.items() if v == best_score]
        if "English" in top_langs:
            return "English"
        return top_langs[0]

    if re.search(r"[A-Za-z]", t):
        return "English"

    lang_by_iso = {
        "BD": "Bengali", "NP": "Nepali",
        "SA": "Arabic", "AE": "Arabic", "EG": "Arabic", "SD": "Arabic", "IQ": "Arabic", "JO": "Arabic",
        "IN": "Hindi", "RU": "Russian", "UA": "Ukrainian", "CN": "Chinese",
        "JP": "Japanese", "KR": "Korean", "TH": "Thai", "GR": "Greek",
        "ID": "Indonesian", "TR": "Turkish", "BR": "Portuguese", "PT": "Portuguese",
        "FR": "French", "ES": "Spanish", "DE": "German", "IT": "Italian",
    }
    return lang_by_iso.get((iso_hint or "").upper(), "English")


def extract_otp_only(text: str, phone_digits: str = "") -> str:
    for m in re.finditer(r"(?<!\d)(\d{3}[- ]\d{3}|\d{4,8})(?!\d)", text or ""):
        raw_code = m.group(1)
        clean_code = digits_only(raw_code)
        if not clean_code:
            continue
        if phone_digits and (clean_code == phone_digits or clean_code in phone_digits):
            continue
        return raw_code.strip()
    return ""


def mask_number_last3(dg: str, raw_number: str) -> str:
    if len(dg) >= 7:
        return f"+{dg[:3]}***{dg[-3:]}"
    if len(dg) >= 4:
        return f"+{dg[:2]}***{dg[-3:]}"
    if dg:
        return f"+{dg}"
    return raw_number or "Unknown"


def extract_prefix_value(digits: str, cc: str) -> str:
    if not digits:
        return "-"
    if cc and digits.startswith(cc) and len(digits) > len(cc) + 2:
        return digits[: len(cc) + 5]
    return digits[:8]


def pick_number_and_body(msg: dict) -> tuple[str, str, str]:
    raw_num = ""
    for k in ("num", "number", "phone", "to", "did", "dst", "destination", "msisdn", "recipient", "cli"):
        v = msg.get(k)
        if v is not None and str(v).strip():
            raw_num = str(v).strip()
            break

    body_text = ""
    for k in ("message", "text", "sms", "body", "content", "otp_text", "msg"):
        v = msg.get(k)
        if v is not None and str(v).strip():
            body_text = str(v).strip()
            break

    ts_val = ""
    for k in ("DT", "dt", "received_at", "created_at", "date", "time", "timestamp", "datetime"):
        v = msg.get(k)
        if v is not None and str(v).strip():
            ts_val = str(v).strip()
            break

    return raw_num, body_text, ts_val


def parse_message_datetime(received_at: str) -> datetime | None:
    s = (received_at or "").strip()
    if not s:
        return None
    if s.isdigit():
        try:
            ts = float(s)
            if ts > 1e12:
                ts /= 1000.0
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception:
            return None

    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            tz = timezone(timedelta(hours=PANEL_TZ_OFFSET_HOURS))
            dt = dt.replace(tzinfo=tz)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass

    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%d-%m-%Y %H:%M:%S",
        "%d/%m/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M:%S",
    ):
        try:
            dt = datetime.strptime(s, fmt)
            tz = timezone(timedelta(hours=PANEL_TZ_OFFSET_HOURS))
            return dt.replace(tzinfo=tz).astimezone(timezone.utc)
        except Exception:
            continue
    return None


def is_fresh_today(received_at: str) -> bool:
    dt = parse_message_datetime(received_at)
    if dt is None:
        return True
    panel_tz = timezone(timedelta(hours=PANEL_TZ_OFFSET_HOURS))
    now_panel = datetime.now(panel_tz)
    dt_panel = dt.astimezone(panel_tz)
    if dt_panel.date() != now_panel.date():
        return False
    age_min = (datetime.now(timezone.utc) - dt).total_seconds() / 60.0
    return age_min >= -15.0 and age_min <= MAX_AGE_MIN


def build_fingerprint(panel_name: str, msg: dict) -> str:
    raw_num, body_text, ts_val = pick_number_and_body(msg)
    raw = "|".join([
        panel_name,
        str(msg.get("id") or msg.get("_id") or msg.get("uuid") or ""),
        ts_val,
        digits_only(raw_num),
        body_text,
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def escape_html(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_card_text(
    flg: str,
    iso_code: str,
    svc_logo: str,
    masked_num: str,
    lang_name: str,
    full_message: str,
    prefix_val: str,
) -> str:
    safe_msg = escape_html(full_message)
    return (
        f"{flg} <b>#{iso_code}</b> {svc_logo} <code>{masked_num}</code>  |\n"
        f"🔊 <b>{lang_name}</b>\n"
        f"<blockquote>{safe_msg}</blockquote>\n"
        f"<blockquote>#️⃣ <b>Prefix:</b> <code>{prefix_val}</code></blockquote>"
    )


def build_reply_markup(otp_code: str, svc_logo: str) -> dict | None:
    keyboard = []
    if otp_code:
        clean_otp = digits_only(otp_code) or otp_code
        keyboard.append([{
            "text": f"{svc_logo} {otp_code}",
            "copy_text": {"text": clean_otp},
        }])
    link_row = []
    if CHANNEL_URL.startswith(("https://", "http://")):
        link_row.append({"text": "✨ Channel", "url": CHANNEL_URL})
    if NUMBER_BOT_URL.startswith(("https://", "http://")):
        link_row.append({"text": "🚀 Bot Link", "url": NUMBER_BOT_URL})
    if link_row:
        keyboard.append(link_row)
    return {"inline_keyboard": keyboard} if keyboard else None


async def send_telegram_otp(session: aiohttp.ClientSession, chat_id, text: str, otp_code: str, svc_logo: str) -> bool:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    markup = build_reply_markup(otp_code, svc_logo)
    if markup:
        payload["reply_markup"] = markup

    try:
        async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            data = await resp.json(content_type=None)
            if resp.status == 200 and data.get("ok"):
                return True
            if "copy_text" in str(data) or "BUTTON_TYPE_INVALID" in str(data):
                fallback_rows = []
                if CHANNEL_URL.startswith(("https://", "http://")):
                    fallback_rows.append({"text": "✨ Channel", "url": CHANNEL_URL})
                if NUMBER_BOT_URL.startswith(("https://", "http://")):
                    fallback_rows.append({"text": "🚀 Bot Link", "url": NUMBER_BOT_URL})
                payload["reply_markup"] = {"inline_keyboard": [fallback_rows]} if fallback_rows else None
                async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=20)) as resp2:
                    data2 = await resp2.json(content_type=None)
                    if resp2.status == 200 and data2.get("ok"):
                        return True
            log.warning("Telegram sendMessage error (%s): %s", resp.status, data)
            return False
    except Exception as e:
        log.warning("Telegram send error: %s", e)
        return False


def extract_list_from_payload(data) -> list[dict]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("data", "messages", "cdrs", "records", "items", "results", "rows", "sms"):
            val = data.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
            if isinstance(val, dict):
                for sub in ("data", "messages", "cdrs", "records", "items", "rows"):
                    if isinstance(val.get(sub), list):
                        return [x for x in val[sub] if isinstance(x, dict)]
    return []


async def fetch_panel_messages(session: aiohttp.ClientSession, panel: dict) -> list[dict]:
    base = panel["base_url"].rstrip("/")
    ptype = panel.get("type", "")
    panel_tz = timezone(timedelta(hours=PANEL_TZ_OFFSET_HOURS))
    now_panel = datetime.now(panel_tz)
    today_str = now_panel.strftime("%Y-%m-%d")
    yesterday_str = (now_panel - timedelta(days=1)).strftime("%Y-%m-%d")

    if ptype == "cdr_token" or "primesms.site" in base or base.endswith("/api/messages/cdr"):
        target_url = base if base.endswith("/cdr") else base + "/api/messages/cdr"
        params = {"token": panel["api_key"]}
        headers = {
            "Accept": "application/json",
            "X-API-Token": panel["api_key"],
            "Authorization": f"Bearer {panel['api_key']}",
        }
    elif ptype == "cdrs" or base.endswith("/cdrs") or base.endswith("/client/cdrs") or "sevenonetel.com" in base:
        target_url = base if (base.endswith("/cdrs") or base.endswith("/client/cdrs")) else base + "/client/cdrs"
        params = {
            "token": panel["api_key"],
            "date_from": yesterday_str,
            "date_to": today_str,
            "records": 200,
            "start": 0,
        }
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {panel['api_key']}",
            "token": panel["api_key"],
        }
    elif ptype in ("rinzy", "crapi") or "/crapi/" in base:
        target_url = base
        params = {"token": panel["api_key"], "records": RINZY_RECORDS}
        headers = {"Accept": "application/json"}
    elif ptype == "custom" or "/functions/" in base:
        target_url = base
        params = {"token": panel["api_key"], "api_key": panel["api_key"]}
        headers = {
            "Accept": "application/json",
            "x-api-key": panel["api_key"],
            "Authorization": f"Bearer {panel['api_key']}",
        }
    else:
        target_url = base + "/messages"
        params = {"per_page": 200, "start_date": today_str}
        headers = {
            "Authorization": f"Bearer {panel['api_key']}",
            "Accept": "application/json",
        }

    for _ in range(3):
        async with session.get(
            target_url,
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=25),
        ) as resp:
            if resp.status == 429:
                wait = int(resp.headers.get("Retry-After") or 20)
                await asyncio.sleep(wait + 1)
                continue
            data = await resp.json(content_type=None)
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}: {data}")
            return extract_list_from_payload(data)
    return []


async def poll_single_panel(
    session: aiohttp.ClientSession,
    panel: dict,
    chat_id,
    seen: dict[str, int],
    lock: asyncio.Lock,
    bootstrapped: set[str],
):
    name = panel["name"]
    log.info("Polling started for panel: %s (%s)", name, panel["base_url"])
    consecutive_errors = 0

    while True:
        try:
            msgs = await fetch_panel_messages(session, panel)
            consecutive_errors = 0
            now_ts = int(datetime.now(timezone.utc).timestamp())
            forwarded = 0

            if BOOTSTRAP_SKIP and name not in bootstrapped:
                async with lock:
                    for m in msgs:
                        seen[build_fingerprint(name, m)] = now_ts
                    save_seen(seen)
                    bootstrapped.add(name)
                log.info("[%s] Bootstrapped %d existing message(s)", name, len(msgs))
                await asyncio.sleep(POLL_SECONDS)
                continue

            for m in reversed(msgs):
                fp = build_fingerprint(name, m)
                async with lock:
                    if fp in seen:
                        continue

                raw_num, body_text, ts_val = pick_number_and_body(m)
                if not is_fresh_today(ts_val):
                    async with lock:
                        seen[fp] = now_ts
                    continue

                dg = digits_only(raw_num)
                otp_code = extract_otp_only(body_text, dg)
                if not otp_code:
                    async with lock:
                        seen[fp] = now_ts
                    continue

                flg, iso_code, cc = detect_country_info(dg)
                svc_logo = detect_service_logo(body_text, m)
                masked_num = mask_number_last3(dg, raw_num)
                lang_name = detect_language_name(body_text, iso_code)
                prefix_val = extract_prefix_value(dg, cc)

                card = build_card_text(
                    flg, iso_code, svc_logo, masked_num, lang_name, body_text, prefix_val
                )
                if await send_telegram_otp(session, chat_id, card, otp_code, svc_logo):
                    forwarded += 1
                    async with lock:
                        seen[fp] = now_ts

            if forwarded:
                async with lock:
                    save_seen(seen)
                log.info("[%s] Sent %d OTP card(s)", name, forwarded)

        except Exception as e:
            consecutive_errors += 1
            if consecutive_errors >= 5:
                log.warning("[%s] Unreachable (%s), backing off %ds", name, e, DEAD_PANEL_BACKOFF_SEC)
                await asyncio.sleep(DEAD_PANEL_BACKOFF_SEC)
                continue
            log.warning("[%s] Poll error: %s", name, e)

        await asyncio.sleep(POLL_SECONDS)


async def main():
    if not BOT_TOKEN:
        raise SystemExit("Set OTP_FORWARDER_BOT_TOKEN (or USER_BOT_TOKEN)")
    chat_id = parse_chat_id(OTP_GROUP_RAW)
    if not chat_id:
        raise SystemExit("Set OTP_GROUP_ID")

    panels = load_panels()
    if not panels:
        raise SystemExit("Set panel URL/KEY env vars or PANELS_JSON")

    seen = load_seen()
    lock = asyncio.Lock()
    bootstrapped: set[str] = set()

    async with aiohttp.ClientSession() as session:
        tasks = [
            asyncio.create_task(poll_single_panel(session, p, chat_id, seen, lock, bootstrapped))
            for p in panels
        ]
        await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
