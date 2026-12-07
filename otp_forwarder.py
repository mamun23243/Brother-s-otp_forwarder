import asyncio
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
import aiohttp
import phonenumbers
from phonenumbers import geocoder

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
MAX_AGE_MIN = int(os.getenv("FORWARDER_MAX_AGE_MIN", "30"))
SEEN_FILE = os.getenv("FORWARDER_SEEN_FILE", "forwarder_seen.json")


def load_panels() -> list[dict]:
    panels: list[dict] = []

    raw_json = os.getenv("PANELS_JSON", "").strip()
    if raw_json:
        try:
            arr = json.loads(raw_json)
            if isinstance(arr, list):
                for idx, item in enumerate(arr, 1):
                    url = str(item.get("url") or item.get("base_url") or "").strip().rstrip("/")
                    key = str(item.get("key") or item.get("api_key") or "").strip()
                    name = str(item.get("name") or f"Panel-{idx}").strip()
                    if url and key:
                        panels.append({"name": name, "base_url": url, "api_key": key})
        except Exception as e:
            log.error("PANELS_JSON parse error: %s", e)

    if not panels:
        urls = [u.strip().rstrip("/") for u in os.getenv("PANEL_URLS", "").split(",") if u.strip()]
        keys = [k.strip() for k in os.getenv("PANEL_KEYS", "").split(",") if k.strip()]
        for idx, url in enumerate(urls):
            key = keys[idx] if idx < len(keys) else (keys[0] if len(keys) == 1 else "")
            if url and key:
                panels.append({"name": f"Panel-{idx+1}", "base_url": url, "api_key": key})

    return panels


def load_seen() -> dict[str, int]:
    if not os.path.exists(SEEN_FILE):
        return {}
    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_seen(seen: dict[str, int]):
    try:
        now_ts = int(datetime.now(timezone.utc).timestamp())
        trimmed = {k: v for k, v in seen.items() if now_ts - int(v) < 86400 * 2}
        with open(SEEN_FILE, "w", encoding="utf-8") as f:
            json.dump(trimmed, f)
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
        return "🌍", "", ""
    try:
        parsed = phonenumbers.parse("+" + dg)
        iso = (
            phonenumbers.region_code_for_number(parsed)
            or phonenumbers.region_code_for_country_code(parsed.country_code)
            or ""
        )
        flg = iso_to_flag(iso)
        cc = str(parsed.country_code or "")
        return flg, iso.upper(), cc
    except Exception:
        return "🌍", "", dg[:3]


def detect_lang_short(text: str, iso_hint: str = "") -> str:
    t = text or ""
    if re.search(r"[\u0980-\u09FF]", t):
        return "BN"
    if re.search(r"[\u0600-\u06FF]", t):
        return "AR"
    if re.search(r"[\u0900-\u097F]", t):
        return "HI"
    if re.search(r"[\u0400-\u04FF]", t):
        return "RU"
    if re.search(r"[\u4E00-\u9FFF]", t):
        return "ZH"

    low = f" {t.lower()} "
    if any(w in low for w in (" código ", " verificación ", " tu código ")):
        return "ES"
    if any(w in low for w in (" code ", " votre code ", " vérification ")):
        return "FR"
    if any(w in low for w in (" seu código ", " confirmação ")):
        return "PT"
    if any(w in low for w in (" kod ", " doğrulama ")):
        return "TR"
    if any(w in low for w in (" kode ", " verifikasi ")):
        return "ID"
    if re.search(r"[A-Za-z]", t):
        return "EN"

    lang_map = {
        "BD": "BN",
        "SA": "AR", "AE": "AR", "EG": "AR", "SD": "AR", "IQ": "AR", "JO": "AR", "KW": "AR", "QA": "AR",
        "IN": "HI",
        "RU": "RU",
        "UA": "UK",
        "CN": "ZH", "TW": "ZH",
        "ID": "ID",
        "TR": "TR",
        "BR": "PT", "PT": "PT",
        "FR": "FR",
        "ES": "ES", "MX": "ES",
    }
    return lang_map.get((iso_hint or "").upper(), "EN")


def extract_otp_only(text: str, phone_digits: str = "") -> str:
    for m in re.finditer(r"(?<!\d)(\d{3}[- ]\d{3}|\d{4,8})(?!\d)", text or ""):
        clean_code = digits_only(m.group(1))
        if not clean_code:
            continue
        if phone_digits and (clean_code == phone_digits or clean_code in phone_digits):
            continue
        return clean_code
    return ""


def extract_prefix_box_value(digits: str, cc: str) -> str:
    if not digits:
        return "-"
    if cc and digits.startswith(cc) and len(digits) > len(cc) + 2:
        return digits[: len(cc) + 3]
    return digits[:5]


def age_in_minutes(received_at: str) -> float:
    if not received_at:
        return 0.0
    try:
        dt = datetime.fromisoformat(received_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 60.0
    except Exception:
        return 0.0


def build_fingerprint(panel_name: str, msg: dict) -> str:
    raw = "|".join([
        panel_name,
        str(msg.get("id") or ""),
        str(msg.get("received_at") or ""),
        str(msg.get("number") or ""),
        str(msg.get("message") or msg.get("text") or ""),
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def build_card_text(flg: str, lang_short: str, display_num: str, otp_code: str, prefix_val: str) -> str:
    return (
        f"{flg} <b>{lang_short}</b>  |  <code>{display_num}</code>\n"
        f"🔑 <code>{otp_code}</code>\n\n"
        f"<code>┌────────────────────┐</code>\n"
        f"<code>│ Prefix: {prefix_val:<10} │</code>\n"
        f"<code>└────────────────────┘</code>\n"
        f"<code>┌─────────┐ ┌────────┐</code>\n"
        f"<code>│ Channel │ │ NumBot │</code>\n"
        f"<code>└─────────┘ └────────┘</code>"
    )


def build_reply_markup() -> dict | None:
    buttons = []
    if CHANNEL_URL.startswith(("https://", "http://")):
        buttons.append({"text": "📢 Channel", "url": CHANNEL_URL})
    if NUMBER_BOT_URL.startswith(("https://", "http://")):
        buttons.append({"text": "🤖 Number Bot", "url": NUMBER_BOT_URL})
    if not buttons:
        return None
    return {"inline_keyboard": [buttons]}


async def send_telegram_otp(session: aiohttp.ClientSession, chat_id: str, text: str) -> bool:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    markup = build_reply_markup()
    if markup:
        payload["reply_markup"] = markup

    try:
        async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            data = await resp.json(content_type=None)
            if resp.status == 200 and data.get("ok"):
                return True
            log.warning("Telegram sendMessage error (%s): %s", resp.status, data)
            return False
    except Exception as e:
        log.warning("Telegram send error: %s", e)
        return False


async def fetch_panel_messages(session: aiohttp.ClientSession, panel: dict) -> list[dict]:
    base = panel["base_url"].rstrip("/")
    headers = {
        "Authorization": f"Bearer {panel['api_key']}",
        "Accept": "application/json",
    }
    start_date = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")

    for _ in range(3):
        async with session.get(
            base + "/messages",
            params={"per_page": 200, "start_date": start_date},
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
            if isinstance(data, list):
                return data
            items = data.get("data") or data.get("messages") or []
            return items if isinstance(items, list) else []
    return []


async def poll_single_panel(
    session: aiohttp.ClientSession,
    panel: dict,
    chat_id: str,
    seen: dict[str, int],
    lock: asyncio.Lock,
):
    name = panel["name"]
    log.info("Polling started for panel: %s (%s)", name, panel["base_url"])

    while True:
        try:
            msgs = await fetch_panel_messages(session, panel)
            forwarded = 0

            for m in reversed(msgs):
                if not isinstance(m, dict):
                    continue
                fp = build_fingerprint(name, m)
                async with lock:
                    if fp in seen:
                        continue

                if age_in_minutes(str(m.get("received_at") or "")) > MAX_AGE_MIN:
                    async with lock:
                        seen[fp] = int(datetime.now(timezone.utc).timestamp())
                    continue

                raw_num = str(m.get("number") or m.get("phone") or m.get("to") or "").strip()
                body_text = str(m.get("message") or m.get("text") or m.get("sms") or "").strip()
                dg = digits_only(raw_num)
                otp_code = extract_otp_only(body_text, dg)

                if not otp_code:
                    async with lock:
                        seen[fp] = int(datetime.now(timezone.utc).timestamp())
                    continue

                flg, iso_code, cc = detect_country_info(dg)
                lang_short = detect_lang_short(body_text, iso_code)
                prefix_val = extract_prefix_box_value(dg, cc)
                display_num = f"+{dg}" if dg else (raw_num or "Unknown")

                card = build_card_text(flg, lang_short, display_num, otp_code, prefix_val)
                ok = await send_telegram_otp(session, chat_id, card)
                if ok:
                    forwarded += 1
                    async with lock:
                        seen[fp] = int(datetime.now(timezone.utc).timestamp())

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

    async with aiohttp.ClientSession() as session:
        tasks = [
            asyncio.create_task(poll_single_panel(session, p, OTP_GROUP_ID, seen, lock))
            for p in panels
        ]
        await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())