import asyncio
import hashlib
import io
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
import aiohttp
import phonenumbers
from PIL import Image, ImageDraw, ImageFilter, ImageFont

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
BRAND_NAME = os.getenv("OTP_BRAND_NAME", "BROTHER'S OTP GROUP").strip()
FONT_PATH = os.getenv("OTP_FONT_PATH", "").strip()

POLL_SECONDS = max(5, int(os.getenv("FORWARDER_POLL_SECONDS", "8")))
MAX_AGE_MIN = int(os.getenv("FORWARDER_MAX_AGE_MIN", "60"))
SEEN_FILE = os.getenv("FORWARDER_SEEN_FILE", "forwarder_seen.json")
RUN_ONCE = os.getenv("RUN_ONCE", "0").strip().lower() in ("1", "true", "yes")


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


def detect_country_info(raw_number: str) -> tuple[str, str]:
    dg = digits_only(raw_number)
    if not dg:
        return "UN", ""
    try:
        parsed = phonenumbers.parse("+" + dg)
        iso = (
            phonenumbers.region_code_for_number(parsed)
            or phonenumbers.region_code_for_country_code(parsed.country_code)
            or "UN"
        )
        cc = str(parsed.country_code or "")
        return iso.upper(), cc
    except Exception:
        return "UN", dg[:3]


def detect_service_logo(text: str, msg: dict | None = None) -> str:
    extra_parts = [text or ""]
    if isinstance(msg, dict):
        for k in ("cli", "service", "app", "sender", "from", "source"):
            v = msg.get(k)
            if v:
                extra_parts.append(str(v))
    low = " ".join(extra_parts).lower()

    service_rules: list[tuple[tuple[str, ...], str]] = [
        (("whatsapp", "wa business", "wa "), "💬"),
        (("telegram", "tg "), "✈️"),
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


def age_in_minutes(received_at: str) -> float:
    if not received_at:
        return 0.0
    s = received_at.strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 60.0 - 5.0
    except Exception:
        return 0.0


def build_fingerprint(panel_name: str, msg: dict) -> str:
    raw = "|".join([
        panel_name,
        str(msg.get("id") or ""),
        str(msg.get("DT") or msg.get("received_at") or ""),
        str(msg.get("num") or msg.get("number") or ""),
        str(msg.get("message") or msg.get("text") or ""),
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def load_font(size: int):
    candidates = [
        FONT_PATH,
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "arialbd.ttf",
    ]
    for p in candidates:
        if p and os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


def draw_country_badge(draw: ImageDraw.ImageDraw, iso_code: str, x: int, y: int, w: int = 122, h: int = 66, font=None):
    iso = (iso_code or "UN").upper()
    draw.rounded_rectangle([x, y, x + w, y + h], radius=10, fill=(18, 44, 66, 255), outline=(65, 195, 235, 255), width=2)
    if iso == "IQ":
        sh = h // 3
        draw.rectangle([x + 6, y + 6, x + w - 6, y + 6 + sh], fill=(206, 17, 38, 255))
        draw.rectangle([x + 6, y + 6 + sh, x + w - 6, y + 6 + sh * 2], fill=(245, 248, 250, 255))
        draw.rectangle([x + 6, y + 6 + sh * 2, x + w - 6, y + h - 6], fill=(20, 24, 28, 255))
        if font:
            draw.text((x + 40, y + 19), "IQ", fill=(0, 122, 61, 255), font=font)
    elif font:
        draw.text((x + 36, y + 19), iso[:2], fill=(120, 238, 255, 255), font=font)


def render_cyber_card(masked_num: str, prefix_val: str, iso_code: str, otp_code: str) -> bytes:
    w, h = 920, 560
    img = Image.new("RGBA", (w, h), (8, 20, 32, 255))
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle([24, 24, w - 24, h - 24], radius=36, fill=(14, 30, 46, 255), outline=(42, 148, 188, 255), width=3)

    f_title = load_font(34)
    f_sub = load_font(25)
    f_badge = load_font(24)
    f_code = load_font(96)

    draw.ellipse([60, 58, 126, 124], fill=(28, 56, 78, 255), outline=(245, 196, 65, 255), width=3)
    draw.text((146, 56), BRAND_NAME, fill=(238, 250, 255, 255), font=f_title)
    draw.text((146, 102), f"{masked_num}  |  Prefix: {prefix_val}", fill=(145, 184, 205, 255), font=f_sub)
    draw_country_badge(draw, iso_code, w - 186, 58, font=f_badge)

    box = [64, 168, w - 64, 488]
    glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.rounded_rectangle(box, radius=30, outline=(0, 229, 255, 230), width=10)
    glow = glow.filter(ImageFilter.GaussianBlur(14))
    img = Image.alpha_composite(img, glow)
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle(box, radius=30, fill=(10, 26, 42, 245), outline=(45, 225, 255, 255), width=4)
    draw.rectangle([58, 255, 76, 395], fill=(245, 178, 45, 255))
    draw.rectangle([w - 76, 255, w - 58, 395], fill=(245, 178, 45, 255))

    draw.text((312, 202), "VERIFICATION CODE", fill=(115, 225, 255, 255), font=f_sub)

    bbox = draw.textbbox((0, 0), otp_code, font=f_code)
    tw = bbox[2] - bbox[0]
    draw.text(((w - tw) // 2, 272), otp_code, fill=(140, 246, 255, 255), font=f_code)

    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue()


def build_reply_markup(otp_code: str, svc_logo: str) -> dict | None:
    keyboard = []
    if otp_code:
        keyboard.append([{
            "text": f"Click to Copy: {otp_code}",
            "copy_text": {"text": otp_code},
        }])

    link_row = []
    if CHANNEL_URL.startswith(("https://", "http://")):
        link_row.append({"text": "✨ Channel", "url": CHANNEL_URL})
    if NUMBER_BOT_URL.startswith(("https://", "http://")):
        link_row.append({"text": "🚀 Bot Link", "url": NUMBER_BOT_URL})
    if link_row:
        keyboard.append(link_row)

    return {"inline_keyboard": keyboard} if keyboard else None


async def send_telegram_otp_card(
    session: aiohttp.ClientSession,
    chat_id: str,
    png_bytes: bytes,
    otp_code: str,
    svc_logo: str,
) -> bool:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    form = aiohttp.FormData()
    form.add_field("chat_id", chat_id)
    form.add_field("photo", png_bytes, filename="otp_card.png", content_type="image/png")

    markup = build_reply_markup(otp_code, svc_logo)
    if markup:
        form.add_field("reply_markup", json.dumps(markup))

    try:
        async with session.post(url, data=form, timeout=aiohttp.ClientTimeout(total=25)) as resp:
            data = await resp.json(content_type=None)
            if resp.status == 200 and data.get("ok"):
                return True
            if "copy_text" in str(data):
                link_row = []
                if CHANNEL_URL.startswith(("https://", "http://")):
                    link_row.append({"text": "✨ Channel", "url": CHANNEL_URL})
                if NUMBER_BOT_URL.startswith(("https://", "http://")):
                    link_row.append({"text": "🚀 Bot Link", "url": NUMBER_BOT_URL})
                form2 = aiohttp.FormData()
                form2.add_field("chat_id", chat_id)
                form2.add_field("photo", png_bytes, filename="otp_card.png", content_type="image/png")
                if link_row:
                    form2.add_field("reply_markup", json.dumps({"inline_keyboard": [link_row]}))
                async with session.post(url, data=form2, timeout=aiohttp.ClientTimeout(total=25)) as resp2:
                    data2 = await resp2.json(content_type=None)
                    if resp2.status == 200 and data2.get("ok"):
                        return True
            log.warning("Telegram sendPhoto error (%s): %s", resp.status, data)
            return False
    except Exception as e:
        log.warning("Telegram send error: %s", e)
        return False


async def fetch_panel_messages(session: aiohttp.ClientSession, panel: dict) -> list[dict]:
    base = panel["base_url"].rstrip("/")
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    yesterday_str = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")

    if base.endswith("/cdrs") or "sevenonetel.com" in base:
        target_url = base if base.endswith("/cdrs") else base + "/client/cdrs"
        params = {
            "token": panel["api_key"],
            "date_from": yesterday_str,
            "date_to": today_str,
            "records": 50,
            "start": 0,
        }
        headers = {"Accept": "application/json"}
    else:
        target_url = base + "/messages"
        params = {"per_page": 200, "start_date": yesterday_str}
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

                ts_val = str(m.get("DT") or m.get("received_at") or m.get("date") or "")
                if age_in_minutes(ts_val) > MAX_AGE_MIN:
                    async with lock:
                        seen[fp] = int(datetime.now(timezone.utc).timestamp())
                    continue

                raw_num = str(
                    m.get("num") or m.get("number") or m.get("phone") or m.get("to") or ""
                ).strip()
                body_text = str(
                    m.get("message") or m.get("text") or m.get("sms") or ""
                ).strip()
                dg = digits_only(raw_num)
                otp_code = extract_otp_only(body_text, dg)

                if not otp_code:
                    async with lock:
                        seen[fp] = int(datetime.now(timezone.utc).timestamp())
                    continue

                iso_code, cc = detect_country_info(dg)
                svc_logo = detect_service_logo(body_text, m)
                masked_num = mask_number_last3(dg, raw_num)
                prefix_val = extract_prefix_value(dg, cc)

                png_card = render_cyber_card(masked_num, prefix_val, iso_code, otp_code)
                ok = await send_telegram_otp_card(session, chat_id, png_card, otp_code, svc_logo)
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

        if RUN_ONCE:
            break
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
