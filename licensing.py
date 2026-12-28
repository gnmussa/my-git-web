"""
licensing.py - trial, licence and usage control for my-git-web (Flask + PostgreSQL)

Environment variables (set them in Render):
    DATABASE_URL        internal URL of the scribe-db database
    ADMIN_KEY           long random secret for the /api/admin/* endpoints
    TRIAL_DAYS          default 7
    GRACE_DAYS          default 3   (days of tolerance after a licence expires)
    DAILY_REPORT_LIMIT  default 60  (reports per device per day)

requirements.txt: add   psycopg2-binary

PRODUCTS: every licence and every trial belongs to one product ("medical" = MEDICAL-AI,
"agrovet" = AGROVET-AI). The app says which one it is with the header  X-Product  (or the
query parameter / JSON field  product ). Old MEDICAL-AI builds send nothing and count as "medical".
"""
import base64
import hashlib
import hmac
import os
import re
import secrets
from contextlib import contextmanager
from functools import wraps

import psycopg2
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool
from flask import Blueprint, g, jsonify, make_response, request

from countries import COUNTRIES

TRIAL_DAYS = int(os.environ.get("TRIAL_DAYS", "7"))
GRACE_DAYS = int(os.environ.get("GRACE_DAYS", "3"))
DAILY_LIMIT = int(os.environ.get("DAILY_REPORT_LIMIT", "60"))
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")

# Products sold from this server. A licence for one product never unlocks another.
PRODUCTS = ("medical", "agrovet")
DEFAULT_PRODUCT = "medical"   # old MEDICAL-AI builds send no product

# "today" in Tanzania time, so the daily counter resets at local midnight
TODAY_SQL = "(now() AT TIME ZONE 'Africa/Dar_es_Salaam')::date"

bp = Blueprint("licensing", __name__)

# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
  device_id_hash     CHAR(64) PRIMARY KEY,
  trial_token_hash   CHAR(64) UNIQUE,
  trial_started_at   TIMESTAMPTZ,
  trial_expires_at   TIMESTAMPTZ,
  daily_report_count INT NOT NULL DEFAULT 0,
  last_report_date   DATE NOT NULL
      DEFAULT (now() AT TIME ZONE 'Africa/Dar_es_Salaam')::date,
  created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_seen_at       TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS licences (
  id              SERIAL PRIMARY KEY,
  key_hash        CHAR(64) UNIQUE NOT NULL,
  owner_name      TEXT,
  phone           TEXT,
  status          TEXT NOT NULL DEFAULT 'active',
  expires_at      TIMESTAMPTZ,
  device_id_hash  CHAR(64) UNIQUE REFERENCES devices(device_id_hash),
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS payments (
  id           SERIAL PRIMARY KEY,
  licence_id   INT NOT NULL REFERENCES licences(id),
  amount       INT NOT NULL DEFAULT 0,
  provider_ref TEXT UNIQUE NOT NULL,
  status       TEXT NOT NULL,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- East Africa: every licence belongs to a country, every payment has a currency.
-- (IF NOT EXISTS: an already-deployed database upgrades itself on the next start)
ALTER TABLE licences ADD COLUMN IF NOT EXISTS country  TEXT NOT NULL DEFAULT 'TZ';
ALTER TABLE payments ADD COLUMN IF NOT EXISTS currency TEXT NOT NULL DEFAULT 'TZS';

-- Products: a licence and a trial belong to one product. Existing rows are 'medical'.
ALTER TABLE licences ADD COLUMN IF NOT EXISTS product TEXT NOT NULL DEFAULT 'medical';
ALTER TABLE devices  ADD COLUMN IF NOT EXISTS product TEXT NOT NULL DEFAULT 'medical';
"""

_pool = None


def _get_pool():
    global _pool
    if _pool is None:
        _pool = ThreadedConnectionPool(1, 5, os.environ["DATABASE_URL"])
    return _pool


@contextmanager
def db():
    """Yield a dict cursor; commit on success, roll back on error."""
    pool = _get_pool()
    conn = pool.getconn()
    if conn.closed:  # connection dropped (database restart / maintenance)
        pool.putconn(conn, close=True)
        conn = pool.getconn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        pool.putconn(conn)


def init_db():
    """Create the tables if they do not exist. Call once at startup."""
    with db() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(727001)")   # two workers starting together
        cur.execute(SCHEMA)


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_key(key: str) -> str:
    """Licence keys are typed by people: ignore case, dashes and spaces."""
    return re.sub(r"[^A-Z0-9]", "", (key or "").upper())


def new_licence_key() -> str:
    """128 bits of randomness, shown as XXXX-XXXX-... (26 characters)."""
    raw = base64.b32encode(secrets.token_bytes(16)).decode().rstrip("=")
    return "-".join(raw[i:i + 4] for i in range(0, len(raw), 4))


def valid_device_id(device_id) -> bool:
    return bool(device_id) and re.fullmatch(r"[0-9a-f]{64}", device_id) is not None


def err(status: int, code: str, message: str):
    return jsonify({"error": code, "message": message}), status


def get_device_id(data=None) -> str:
    value = request.headers.get("X-Device-Id") or (data or {}).get("device_id") or ""
    return value.strip().lower()


def get_product(data=None) -> str:
    """Which app is calling: header X-Product, query ?product= or JSON field 'product'.
    Nothing sent = an old MEDICAL-AI build = 'medical'."""
    if not isinstance(data, dict):
        data = {}
    value = (request.headers.get("X-Product") or request.args.get("product")
             or data.get("product") or DEFAULT_PRODUCT)
    return str(value).strip().lower()


def ip_key() -> str:
    """Flask-Limiter key_func for a broad per-IP cap (the Worker forwards the client IP)."""
    return "ip:" + (request.headers.get("X-Client-IP") or request.remote_addr or "?")


def limiter_key() -> str:
    """Use as Flask-Limiter key_func: count per licence key, not per IP."""
    token = request.headers.get("X-App-Token")
    if token:
        return "t:" + sha256(token)[:16]
    return "ip:" + (request.headers.get("X-Client-IP") or request.remote_addr or "?")


# --------------------------------------------------------------------------
# Access check and daily counter
# --------------------------------------------------------------------------
def check_access(token: str, device_id: str, product: str = DEFAULT_PRODUCT):
    """
    Returns (info, None) when allowed, or (None, (http_status, code, message)).
    The token is either a licence key or the trial token of this device.
    The licence (or trial) must belong to the product the app says it is.
    """
    if not token or not valid_device_id(device_id):
        return None, (401, "bad_credentials", "Missing licence or device ID")

    with db() as cur:
        # 1) licence key
        cur.execute(
            """SELECT id, status, device_id_hash, expires_at, product, now() AS now,
                      expires_at + make_interval(days => %s) AS grace_until
               FROM licences WHERE key_hash = %s""",
            (GRACE_DAYS, sha256(normalize_key(token))),
        )
        lic = cur.fetchone()
        unpaid = False
        if lic:
            if lic["status"] != "active":
                return None, (403, "blocked", "This licence is blocked. Contact support.")
            if lic["product"] != product:
                return None, (403, "wrong_product", "This licence is for a different product")
            if lic["device_id_hash"] is None:
                return None, (403, "not_activated", "Licence not activated on this computer")
            if lic["device_id_hash"] != device_id:
                return None, (403, "wrong_device", "This licence is used on another computer")
            if lic["expires_at"] is not None:
                if lic["grace_until"] < lic["now"]:
                    return None, (402, "expired", "Subscription expired, please renew")
                return {
                    "kind": "licence",
                    "licence_id": lic["id"],
                    "product": lic["product"],
                    "expires_at": lic["expires_at"],
                    "in_grace": lic["expires_at"] < lic["now"],
                }, None
            # Created for a payment that is not confirmed yet (or never paid):
            # a running trial under the same token still counts.
            unpaid = True

        # 2) trial token
        cur.execute(
            """SELECT trial_expires_at, trial_expires_at < now() AS expired, product
               FROM devices WHERE device_id_hash = %s AND trial_token_hash = %s""",
            (device_id, sha256(token)),
        )
        trial = cur.fetchone()
        if trial:
            if trial["product"] != product:
                return None, (403, "wrong_product", "This trial is for a different product")
            if trial["expired"]:
                return None, (402, "trial_expired", "Trial ended, please subscribe")
            return {"kind": "trial", "product": trial["product"],
                    "expires_at": trial["trial_expires_at"],
                    "in_grace": False}, None
        if unpaid:
            return None, (402, "expired", "Subscription expired, please renew")

    return None, (401, "invalid_token", "Unknown licence key")


def consume_report(device_id: str):
    """
    Add one report to today's count in a single atomic statement.
    Returns the new count, or None when the daily limit is already reached.
    """
    with db() as cur:
        cur.execute(
            f"""UPDATE devices d SET
                    daily_report_count = CASE WHEN d.last_report_date = t.today
                                              THEN d.daily_report_count + 1 ELSE 1 END,
                    last_report_date = t.today,
                    last_seen_at = now()
                FROM (SELECT {TODAY_SQL} AS today) t
                WHERE d.device_id_hash = %s
                  AND (d.last_report_date <> t.today OR d.daily_report_count < %s)
                RETURNING d.daily_report_count""",
            (device_id, DAILY_LIMIT),
        )
        row = cur.fetchone()
    return row["daily_report_count"] if row else None


def release_report(device_id: str):
    """Give the report back when the AI call failed on our side."""
    with db() as cur:
        cur.execute(
            f"""UPDATE devices SET daily_report_count = GREATEST(daily_report_count - 1, 0)
                WHERE device_id_hash = %s AND last_report_date = {TODAY_SQL}""",
            (device_id,),
        )


def require_licence(view):
    """Decorator for /api/scribe: valid licence or trial + under the daily limit.
    Sets g.product (the product of the licence) for the view."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        token = request.headers.get("X-App-Token", "").strip()
        device_id = get_device_id()
        product = get_product(request.get_json(silent=True))
        if product not in PRODUCTS:
            return err(400, "bad_product", "Unknown product")
        info, problem = check_access(token, device_id, product)
        if problem:
            return err(*problem)
        g.product = product

        if consume_report(device_id) is None:
            return err(429, "daily_limit",
                       f"Daily limit of {DAILY_LIMIT} reports reached. Try again tomorrow.")

        try:
            resp = make_response(view(*args, **kwargs))
        except Exception:
            release_report(device_id)
            raise
        if resp.status_code >= 400:   # a failed request must not use up a report
            release_report(device_id)
        return resp
    return wrapper


# --------------------------------------------------------------------------
# App endpoints
# --------------------------------------------------------------------------
@bp.post("/api/licence/trial")
def start_trial():
    """First install without a key: one trial per computer, ever."""
    data = request.get_json(silent=True) or {}
    device_id = get_device_id(data)
    if not valid_device_id(device_id):
        return err(400, "bad_device", "Invalid device ID")
    product = get_product(data)
    if product not in PRODUCTS:
        return err(400, "bad_product", "Unknown product")

    token = secrets.token_urlsafe(32)  # shown once; the app stores it encrypted
    with db() as cur:
        cur.execute(
            """INSERT INTO devices (device_id_hash, trial_token_hash,
                                    trial_started_at, trial_expires_at, product)
               VALUES (%s, %s, now(), now() + make_interval(days => %s), %s)
               ON CONFLICT (device_id_hash) DO NOTHING
               RETURNING trial_expires_at""",
            (device_id, sha256(token), TRIAL_DAYS, product),
        )
        row = cur.fetchone()
    if not row:
        return err(409, "trial_unavailable",
                   "A trial is not available on this computer. Please subscribe.")
    return jsonify({"token": token,
                    "trial_expires_at": row["trial_expires_at"].isoformat()}), 201


@bp.post("/api/licence/activate")
def activate():
    """Type the key once: links the licence to this computer."""
    data = request.get_json(silent=True) or {}
    device_id = get_device_id(data)
    key = normalize_key(data.get("key"))
    if not valid_device_id(device_id) or len(key) < 20:
        return err(400, "bad_request", "Invalid key or device ID")
    product = get_product(data)
    if product not in PRODUCTS:
        return err(400, "bad_product", "Unknown product")

    try:
        with db() as cur:
            cur.execute(
                "SELECT id, status, device_id_hash, product FROM licences "
                "WHERE key_hash = %s FOR UPDATE",
                (sha256(key),),
            )
            lic = cur.fetchone()
            if not lic:
                return err(404, "invalid_key", "Licence key not found")
            if lic["status"] != "active":
                return err(403, "blocked", "This licence is blocked. Contact support.")
            if lic["product"] != product:
                return err(403, "wrong_product",
                           "This licence key is for a different product.")
            if lic["device_id_hash"] and lic["device_id_hash"] != device_id:
                return err(403, "wrong_device",
                           "This key is already used on another computer. Contact support to move it.")
            if not lic["device_id_hash"]:
                cur.execute(
                    "INSERT INTO devices (device_id_hash, product) VALUES (%s, %s) "
                    "ON CONFLICT DO NOTHING",
                    (device_id, product),
                )
                cur.execute("UPDATE licences SET device_id_hash = %s WHERE id = %s",
                            (device_id, lic["id"]))
            cur.execute(
                "SELECT expires_at, expires_at > now() AS active FROM licences WHERE id = %s",
                (lic["id"],),
            )
            row = cur.fetchone()
    except psycopg2.errors.UniqueViolation:
        return err(409, "device_has_licence",
                   "This computer already has another licence. Contact support.")

    return jsonify({
        "active": bool(row["active"]),
        "expires_at": row["expires_at"].isoformat() if row["expires_at"] else None,
    })


@bp.get("/api/licence/status")
def status():
    """The app asks 'is my licence active?' (after renewing, at startup)."""
    product = get_product()
    if product not in PRODUCTS:
        return err(400, "bad_product", "Unknown product")
    info, problem = check_access(request.headers.get("X-App-Token", "").strip(),
                                 get_device_id(), product)
    if problem:
        return err(*problem)
    return jsonify({
        "active": True,
        "kind": info["kind"],
        "product": info["product"],
        "expires_at": info["expires_at"].isoformat(),
        "in_grace": info["in_grace"],
    })


# --------------------------------------------------------------------------
# Admin endpoints (header  X-Admin-Key: <ADMIN_KEY>)
# --------------------------------------------------------------------------
def admin_only(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        supplied = request.headers.get("X-Admin-Key", "")
        if not ADMIN_KEY or not hmac.compare_digest(supplied.encode(), ADMIN_KEY.encode()):
            return err(403, "forbidden", "Forbidden")
        return view(*args, **kwargs)
    return wrapper


def apply_payment(cur, licence_id: int, amount: int, provider_ref: str, days: int,
                  currency: str = "TZS"):
    """
    Record a payment once and add days to the licence.
    Returns the new expiry, or None if this provider_ref was already recorded.
    Active licence: days are added after the current expiry. Expired: from now.
    The same function can be used later by the M-Pesa webhook.
    """
    cur.execute(
        """INSERT INTO payments (licence_id, amount, currency, provider_ref, status)
           VALUES (%s, %s, %s, %s, 'confirmed')
           ON CONFLICT (provider_ref) DO NOTHING RETURNING id""",
        (licence_id, amount, currency, provider_ref),
    )
    if not cur.fetchone():
        return None
    cur.execute(
        """UPDATE licences
           SET expires_at = GREATEST(COALESCE(expires_at, now()), now())
                            + make_interval(days => %s)
           WHERE id = %s RETURNING expires_at""",
        (days, licence_id),
    )
    return cur.fetchone()["expires_at"]


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@bp.post("/api/admin/licence")
@admin_only
def admin_create_licence():
    """Create a licence. The key is returned ONCE; only its hash is stored."""
    data = request.get_json(silent=True) or {}
    days = _int(data.get("days"), 30)
    country = str(data.get("country") or "TZ").upper()
    if country not in COUNTRIES:
        return err(400, "bad_country", "Unknown country code (TZ, KE, UG, RW, BI)")
    product = str(data.get("product") or DEFAULT_PRODUCT).strip().lower()
    if product not in PRODUCTS:
        return err(400, "bad_product", "Unknown product (medical, agrovet)")
    key = new_licence_key()
    with db() as cur:
        cur.execute(
            """INSERT INTO licences (key_hash, owner_name, phone, country, product)
               VALUES (%s, %s, %s, %s, %s) RETURNING id""",
            (sha256(normalize_key(key)), data.get("owner_name"), data.get("phone"),
             country, product),
        )
        licence_id = cur.fetchone()["id"]
        expires = None
        if days > 0:
            ref = data.get("provider_ref") or "manual-" + secrets.token_hex(6)
            expires = apply_payment(cur, licence_id, _int(data.get("amount")), ref, days,
                                    COUNTRIES[country]["currency"])
    return jsonify({"licence_id": licence_id, "key": key, "country": country,
                    "product": product,
                    "expires_at": expires.isoformat() if expires else None}), 201


@bp.post("/api/admin/licence/extend")
@admin_only
def admin_extend():
    """Manual payment: pass the M-Pesa transaction ID as provider_ref so that a
    double click or a repeated request cannot add the days twice."""
    data = request.get_json(silent=True) or {}
    licence_id = _int(data.get("licence_id"))
    reference = str(data.get("reference") or "").strip().upper()   # what the clinic quotes: L00012
    if licence_id <= 0 and re.fullmatch(r"L\d{1,9}", reference):
        licence_id = int(reference[1:])
    days = _int(data.get("days"), 30)
    if licence_id <= 0 or days <= 0:
        return err(400, "bad_request", "licence_id (or reference) and days are required")
    ref = data.get("provider_ref") or "manual-" + secrets.token_hex(6)
    with db() as cur:
        cur.execute("SELECT id, country FROM licences WHERE id = %s FOR UPDATE", (licence_id,))
        lic = cur.fetchone()
        if not lic:
            return err(404, "not_found", "Licence not found")
        currency = str(data.get("currency") or COUNTRIES.get(lic["country"], {}).get("currency", "TZS"))
        expires = apply_payment(cur, licence_id, _int(data.get("amount")), ref, days, currency)
    if expires is None:
        return err(409, "duplicate_payment", "This payment reference was already recorded")
    return jsonify({"licence_id": licence_id, "expires_at": expires.isoformat()})


@bp.post("/api/admin/licence/reset-device")
@admin_only
def admin_reset_device():
    """The clinic replaced its PC: unlink the licence so it can be activated again."""
    data = request.get_json(silent=True) or {}
    with db() as cur:
        cur.execute("UPDATE licences SET device_id_hash = NULL WHERE id = %s RETURNING id",
                    (_int(data.get("licence_id")),))
        if not cur.fetchone():
            return err(404, "not_found", "Licence not found")
    return jsonify({"ok": True})


@bp.get("/api/admin/licences")
@admin_only
def admin_list():
    with db() as cur:
        cur.execute(
            """SELECT l.id, l.owner_name, l.phone, l.country, l.product, l.status, l.expires_at,
                      left(l.device_id_hash, 8) AS device, d.last_seen_at,
                      d.daily_report_count, d.last_report_date
               FROM licences l LEFT JOIN devices d USING (device_id_hash)
               ORDER BY l.id"""
        )
        rows = cur.fetchall()
    for r in rows:
        for k in ("expires_at", "last_seen_at", "last_report_date"):
            if r[k] is not None:
                r[k] = r[k].isoformat()
    return jsonify(rows)
