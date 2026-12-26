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
OTP_GROUP_ID = os.getenv("OTP_GROUP_ID", "").strip()
CHANNEL_URL = os.getenv("CHANNEL_URL", "").strip()
NUMBER_BOT_URL = os.getenv("NUMBER_BOT_URL", "").strip()

POLL_SECONDS = max(5, int(os.getenv("FORWARDER_POLL_SECONDS", "8")))
PANEL_TZ_OFFSET_HOURS = float(os.getenv("FORWARDER_PANEL_TZ_OFFSET_HOURS", "6"))
SEEN_FILE = os.getenv("FORWARDER_SEEN_FILE", "forwarder_seen.json").strip() or "forwarder_seen.json"
SEEN_RETENTION_SEC = 86400 * 3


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
            return {
                str(k): int(v)
                for k, v in data.items()
                if isinstance(v, (int, float, str)) and str(v).isdigit()
            } if isinstance(data, dict) else {}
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
        (("whatsapp", "wa business", "wa "), "ws"),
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


def detect_language_name(text: str, iso_hint: str = "") -> str:
    t = text or ""
    if re.search(r"[\u0980-\u09FF]", t):
        return "Bengali"
    if re.search(r"[\u0600-\u06FF]", t):
        return "Arabic"
    if re.search(r"[\u0900-\u097F]", t):
        return "Hindi"
    if re.search(r"[\u0400-\u04FF]", t):
        return "Russian"
    if re.search(r"[\u4E00-\u9FFF]", t):
        return "Chinese"

    low = f" {t.lower()} "
    if any(w in low for w in (" código ", " verificación ", " tu código ")):
        return "Spanish"
    if any(w in low for w in (" code ", " votre code ", " vérification ")):
        return "French"
    if any(w in low for w in (" seu código ", " confirmação ")):
        return "Portuguese"
    if any(w in low for w in (" kod ", " doğrulama ")):
        return "Turkish"
    if any(w in low for w in (" kode ", " verifikasi ")):
        return "Indonesian"
    if re.search(r"[A-Za-z]", t):
        return "English"

    lang_by_iso = {
        "BD": "Bengali", "NP": "Nepali",
        "SA": "Arabic", "AE": "Arabic", "EG": "Arabic", "SD": "Arabic", "IQ": "Arabic", "JO": "Arabic",
        "IN": "Hindi", "RU": "Russian", "UA": "Ukrainian", "CN": "Chinese",
        "ID": "Indonesian", "TR": "Turkish", "BR": "Portuguese", "PT": "Portuguese",
        "FR": "French", "ES": "Spanish",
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
        return f"+{dg[:4]}***{dg[-3:]}"
    if len(dg) >= 4:
        return f"+{dg[:2]}***{dg[-3:]}"
    if dg:
        return f"+{dg}"
    return raw_number or "Unknown"


def extract_prefix_value(digits: str, cc: str) -> str:
    if not digits:
        return "-"
    if cc and digits.startswith(cc) and len(digits) > len(cc) + 2:
        return digits[: len(cc) + 4]
    return digits[:7]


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

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt)
            tz = timezone(timedelta(hours=PANEL_TZ_OFFSET_HOURS))
            return dt.replace(tzinfo=tz).astimezone(timezone.utc)
        except Exception:
            continue
    return None


def is_today_and_after_boot(received_at: str, boot_utc: datetime) -> bool:
    dt = parse_message_datetime(received_at)
    if dt is None:
        return False
    panel_tz = timezone(timedelta(hours=PANEL_TZ_OFFSET_HOURS))
    today_panel = datetime.now(panel_tz).date()
    if dt.astimezone(panel_tz).date() != today_panel:
        return False
    # আপডেট/স্টার্ট হওয়ার আগের কোড বাদ (১ মিনিট clock skew ছাড়)
    return dt >= (boot_utc - timedelta(minutes=1))


def build_fingerprint(panel_name: str, msg: dict) -> str:
    raw = "|".join([
        panel_name,
        str(msg.get("id") or msg.get("_id") or ""),
        str(msg.get("DT") or msg.get("received_at") or msg.get("created_at") or msg.get("date") or ""),
        str(msg.get("num") or msg.get("number") or msg.get("phone") or msg.get("to") or msg.get("did") or ""),
        str(msg.get("message") or msg.get("text") or msg.get("sms") or msg.get("body") or ""),
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def escape_html(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_card_text(flg: str, iso_code: str, svc_logo: str, masked_num: str, lang_name: str, full_message: str, prefix_val: str) -> str:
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
        keyboard.append([{"text": f"{svc_logo} {otp_code}", "copy_text": {"text": otp_code}}])
    link_row = []
    if CHANNEL_URL.startswith(("https://", "http://")):
        link_row.append({"text": "✨ Channel", "url": CHANNEL_URL})
    if NUMBER_BOT_URL.startswith(("https://", "http://")):
        link_row.append({"text": "🚀 Bot Link", "url": NUMBER_BOT_URL})
    if link_row:
        keyboard.append(link_row)
    return {"inline_keyboard": keyboard} if keyboard else None


async def send_telegram_otp(session: aiohttp.ClientSession, chat_id: str, text: str, otp_code: str, svc_logo: str) -> bool:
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
            if "copy_text" in str(data):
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
        for key in ("data", "messages", "cdrs", "records", "items", "results"):
            val = data.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
            if isinstance(val, dict):
                for sub in ("data", "messages", "cdrs", "records", "items"):
                    if isinstance(val.get(sub), list):
                        return [x for x in val[sub] if isinstance(x, dict)]
    return []


async def fetch_panel_messages(session: aiohttp.ClientSession, panel: dict) -> list[dict]:
    base = panel["base_url"].rstrip("/")
    ptype = panel.get("type", "")
    panel_tz = timezone(timedelta(hours=PANEL_TZ_OFFSET_HOURS))
    today_str = datetime.now(panel_tz).strftime("%Y-%m-%d")

    if ptype == "cdr_token" or "primesms.site" in base or base.endswith("/api/messages/cdr"):
        target_url = base if base.endswith("/cdr") else base + "/api/messages/cdr"
        params = {"token": panel["api_key"]}
        headers = {"Accept": "application/json", "X-API-Token": panel["api_key"]}
    elif ptype == "cdrs" or base.endswith("/cdrs") or "sevenonetel.com" in base:
        target_url = base if base.endswith("/cdrs") else base + "/client/cdrs"
        params = {
            "token": panel["api_key"],
            "date_from": today_str,
            "date_to": today_str,
            "records": 50,
            "start": 0,
        }
        headers = {"Accept": "application/json"}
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
    chat_id: str,
    seen: dict[str, int],
    lock: asyncio.Lock,
    bootstrapped: set[str],
    boot_utc: datetime,
):
    name = panel["name"]
    log.info("Polling started for panel: %s (%s)", name, panel["base_url"])

    while True:
        try:
            msgs = await fetch_panel_messages(session, panel)
            now_ts = int(datetime.now(timezone.utc).timestamp())
            forwarded = 0

            # আপডেট/রিস্টার্টের পর প্রথমবার যা যা আছে সব seen-এ মার্ক করে রাখা হবে
            if name not in bootstrapped:
                async with lock:
                    for m in msgs:
                        seen[build_fingerprint(name, m)] = now_ts
                    save_seen(seen)
                    bootstrapped.add(name)
                log.info("[%s] Baseline set (%d existing messages ignored)", name, len(msgs))
                await asyncio.sleep(POLL_SECONDS)
                continue

            for m in reversed(msgs):
                fp = build_fingerprint(name, m)
                async with lock:
                    if fp in seen:
                        continue

                ts_val = str(m.get("DT") or m.get("received_at") or m.get("created_at") or m.get("date") or "")
                if not is_today_and_after_boot(ts_val, boot_utc):
                    async with lock:
                        seen[fp] = now_ts
                    continue

                raw_num = str(m.get("num") or m.get("number") or m.get("phone") or m.get("to") or m.get("did") or "").strip()
                body_text = str(m.get("message") or m.get("text") or m.get("sms") or m.get("body") or "").strip()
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

                card = build_card_text(flg, iso_code, svc_logo, masked_num, lang_name, body_text, prefix_val)
                if await send_telegram_otp(session, chat_id, card, otp_code, svc_logo):
                    forwarded += 1
                    async with lock:
                        seen[fp] = now_ts

            if forwarded:
                async with lock:
                    save_seen(seen)
                log.info("[%s] Sent %d OTP card(s)", name, forwarded)

        except Exception as e:
            log.warning("[%s] Poll error: %s", name, e)

        await asyncio.sleep(POLL_SECONDS)


async def main():
    if not BOT_TOKEN:
        raise SystemExit("Set OTP_FORWARDER_BOT_TOKEN (or USER_BOT_TOKEN)")
    if not OTP_GROUP_ID:
        raise SystemExit("Set OTP_GROUP_ID")

    panels = load_panels()
    if not panels:
        raise SystemExit("Set PANELS_JSON or PANEL_URLS + PANEL_KEYS")

    seen = load_seen()
    lock = asyncio.Lock()
    bootstrapped: set[str] = set()
    boot_utc = datetime.now(timezone.utc)

    async with aiohttp.ClientSession() as session:
        tasks = [
            asyncio.create_task(
                poll_single_panel(session, p, OTP_GROUP_ID, seen, lock, bootstrapped, boot_utc)
            )
            for p in panels
        ]
        await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
