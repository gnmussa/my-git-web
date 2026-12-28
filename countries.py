"""
countries.py - the East African countries we sell in: currency, price, phone rules, how they pay.

Environment variables (Render):
    PRICE_TZ, PRICE_KE, PRICE_UG, PRICE_RW, PRICE_BI
        Price of one period in LOCAL currency (whole number). A country is OPEN for
        payments only when its price is set. PRICE_TZ falls back to LICENCE_PRICE_TZS.
    PROVIDER_TZ, PROVIDER_KE, ...
        "clickpesa" (default for TZ) or "manual" (default for every other country).
        New providers are registered in providers.py.
    MANUAL_INFO_TZ, MANUAL_INFO_KE, ...
        Text shown to the clinic when it must pay by hand, for example:
        "Send 20000 BIF by Lumicash to 79 000 000, then press 'Check again' once we confirm."
    LICENCE_PERIOD_DAYS
        Days added per payment (default 30).
    OPEN_COUNTRIES
        Set by app_tanzania.py ("TZ") and app_east_africa.py ("TZ,KE,UG,RW,BI").
"""
import os
import re

COUNTRIES = {
    # code: name, dial code, currency, rule for the digits that follow the dial code
    "TZ": {"name": "Tanzania", "dial": "255", "currency": "TZS", "number": r"[67]\d{8}"},
    "KE": {"name": "Kenya",    "dial": "254", "currency": "KES", "number": r"[17]\d{8}"},
    "UG": {"name": "Uganda",   "dial": "256", "currency": "UGX", "number": r"7\d{8}"},
    "RW": {"name": "Rwanda",   "dial": "250", "currency": "RWF", "number": r"7\d{8}"},
    "BI": {"name": "Burundi",  "dial": "257", "currency": "BIF", "number": r"[67]\d{7}"},
}


def period_days() -> int:
    try:
        return int(os.environ.get("LICENCE_PERIOD_DAYS", "30"))
    except ValueError:
        return 30


def price_for(cc: str) -> int:
    raw = os.environ.get("PRICE_" + cc, "")
    if not raw and cc == "TZ":
        raw = os.environ.get("LICENCE_PRICE_TZS", "")
    try:
        return max(int(raw), 0)
    except ValueError:
        return 0


def provider_name_for(cc: str) -> str:
    default = "clickpesa" if cc == "TZ" else "manual"
    return (os.environ.get("PROVIDER_" + cc, default) or default).strip().lower()


def manual_info_for(cc: str) -> str:
    return os.environ.get("MANUAL_INFO_" + cc, "").strip()


def open_countries() -> list:
    """Countries whose price is set (and that this edition allows), in a stable order.
    OPEN_COUNTRIES, e.g. "TZ" or "TZ,KE,UG,RW,BI", is set by the app_*.py edition files."""
    allowed = [c.strip().upper() for c in os.environ.get("OPEN_COUNTRIES", "").split(",") if c.strip()]
    if not allowed:
        allowed = list(COUNTRIES)
    return [cc for cc in COUNTRIES if cc in allowed and price_for(cc) > 0]


def normalize_phone(cc: str, raw):
    """
    0712345678 / +255 712 345 678 / 255712345678 / 712345678  ->  255712345678
    Returns None when the number does not look like a mobile number of that country.
    """
    country = COUNTRIES.get(cc)
    if not country:
        return None
    digits = re.sub(r"\D", "", raw or "")
    dial = country["dial"]
    rest = digits[len(dial):] if digits.startswith(dial) else digits
    if rest.startswith("0"):
        rest = rest[1:]
    if re.fullmatch(country["number"], rest):
        return dial + rest
    return None
