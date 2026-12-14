import io, json, mimetypes, os, re, sqlite3, threading, time, uuid

from dotenv import load_dotenv
import scanner
import segno
from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template,
                   request, send_file, send_from_directory, url_for)

import matter_code as mc

load_dotenv()  # reads .env next to app.py (real environment variables still win)

DATA_DIR = os.environ.get("DATA_DIR", "data")
DB_PATH = os.environ.get("DB_PATH", os.path.join(DATA_DIR, "devices.db"))
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
os.makedirs(DATA_DIR, exist_ok=True)
HA_URL = os.environ.get("HA_URL", "").rstrip("/")      # e.g. http://homeassistant.local:8123
HA_TOKEN = os.environ.get("HA_TOKEN", "")              # long-lived access token
SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")  # present when running as a Home Assistant app
INGRESS = os.environ.get("INGRESS", "").lower() in ("1", "true", "yes")  # served through HA ingress
INGRESS_ALLOWED = {ip.strip() for ip in os.environ.get("INGRESS_ALLOWED", "172.30.32.2").split(",") if ip.strip()}


def ha_ws_url():
    """Inside an HA app: Core through the Supervisor proxy. Otherwise: HA_URL from .env."""
    if SUPERVISOR_TOKEN:
        return "ws://supervisor/core/websocket"
    if HA_URL:
        return HA_URL.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/api/websocket"
    return ""


def ha_token():
    return SUPERVISOR_TOKEN or HA_TOKEN


def ha_configured():
    return bool(ha_ws_url() and ha_token())

app = Flask(__name__)


def _secret_key():
    key = os.environ.get("SECRET_KEY", "")
    if key and key != "change-me":
        return key
    path = os.path.join(DATA_DIR, "secret_key")  # generated once and kept next to the database
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        key = uuid.uuid4().hex + uuid.uuid4().hex
        with open(path, "w") as fh:
            fh.write(key)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return key


app.secret_key = _secret_key()


class _IngressPath:
    """Home Assistant ingress serves the app under a changing prefix and announces it in the
    X-Ingress-Path header. Making it the WSGI SCRIPT_NAME lets url_for() produce correct links."""

    def __init__(self, wsgi):
        self.wsgi = wsgi

    def __call__(self, environ, start_response):
        prefix = environ.get("HTTP_X_INGRESS_PATH", "").rstrip("/")
        if prefix:
            environ["SCRIPT_NAME"] = prefix
        return self.wsgi(environ, start_response)


if INGRESS:
    app.wsgi_app = _IngressPath(app.wsgi_app)

    @app.before_request
    def _only_from_ingress():
        # Home Assistant does the authentication; accept only its ingress gateway.
        if request.remote_addr not in INGRESS_ALLOWED:
            abort(403)

app.config["MAX_CONTENT_LENGTH"] = 15 * 1024 * 1024

HA_FIELDS = ("name", "manufacturer", "model", "serial", "mac_address", "ip_addresses",
             "network_name", "node_type", "network_type")  # values that can come from Home Assistant

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
  id INTEGER PRIMARY KEY AUTOINCREMENT,   -- internal row id (photos point to it); identity = MAC / serial
  ha_device_id TEXT UNIQUE,
  name TEXT, manufacturer TEXT, model TEXT, model_id TEXT,
  serial TEXT, mac_address TEXT, ip_addresses TEXT,
  network_name TEXT, node_type TEXT, network_type TEXT,
  ha_fields TEXT,                         -- JSON list of fields that were imported from HA (read-only)
  in_ha INTEGER DEFAULT 1,                -- 0 = no longer in Home Assistant ("removed")
  removed_at REAL, last_seen REAL,
  qr_payload TEXT, manual_code TEXT,
  vendor_id INTEGER, product_id INTEGER, discriminator INTEGER,
  verified_at REAL, typed_code TEXT,
  description TEXT, created REAL
);
CREATE TABLE IF NOT EXISTS photos (
  id INTEGER PRIMARY KEY AUTOINCREMENT, device_id INTEGER NOT NULL,
  filename TEXT NOT NULL, original_name TEXT, created REAL,
  scan_json TEXT, scanned_at REAL,
  data BLOB                               -- the original image bytes (so the database file is the whole backup)
);
"""


def norm_mac(v):
    v = (v or "").strip().lower().replace("-", ":")
    return v or None


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.executescript(SCHEMA)
        have = {r[1] for r in g.db.execute("PRAGMA table_info(devices)")}
        for col, typ in (("model_id", "TEXT"), ("node_type", "TEXT"), ("network_type", "TEXT"),
                         ("network_name", "TEXT"), ("mac_address", "TEXT"), ("ip_addresses", "TEXT"),
                         ("verified_at", "REAL"), ("typed_code", "TEXT"), ("ha_fields", "TEXT")):
            if col not in have:  # upgrade an existing database in place
                g.db.execute(f"ALTER TABLE devices ADD COLUMN {col} {typ}")
        have_p = {r[1] for r in g.db.execute("PRAGMA table_info(photos)")}
        for col, typ in (("scan_json", "TEXT"), ("scanned_at", "REAL"), ("data", "BLOB")):
            if col not in have_p:
                g.db.execute(f"ALTER TABLE photos ADD COLUMN {col} {typ}")
        if "photo" in have:  # oldest versions kept one photo per device -> move into the photo archive
            g.db.execute("""INSERT INTO photos (device_id, filename, created)
                            SELECT id, photo, COALESCE(created, 0) FROM devices
                            WHERE COALESCE(photo, '') <> ''
                              AND NOT EXISTS (SELECT 1 FROM photos p WHERE p.filename = devices.photo)""")
        # photos from older versions lived as files in uploads/ -> copy them into the database (files are left untouched)
        for r in g.db.execute("SELECT id, filename FROM photos WHERE data IS NULL").fetchall():
            try:
                with open(os.path.join(UPLOAD_DIR, r["filename"]), "rb") as f:
                    g.db.execute("UPDATE photos SET data=? WHERE id=?", (f.read(), r["id"]))
            except OSError:
                pass
        # IP addresses used to be stored as a JSON list; now plain text
        for r in g.db.execute("SELECT id, ip_addresses FROM devices WHERE ip_addresses LIKE '[%'").fetchall():
            try:
                g.db.execute("UPDATE devices SET ip_addresses=? WHERE id=?",
                             (", ".join(json.loads(r["ip_addresses"])) or None, r["id"]))
            except ValueError:
                pass
        # devices imported by older versions: treat their current values as imported (read-only)
        for r in g.db.execute("SELECT * FROM devices WHERE ha_device_id IS NOT NULL AND ha_fields IS NULL").fetchall():
            g.db.execute("UPDATE devices SET ha_fields=? WHERE id=?",
                         (json.dumps([f for f in HA_FIELDS if r[f]]), r["id"]))
        # MAC and serial are the identity of a device: enforce uniqueness
        for sql in ("CREATE UNIQUE INDEX IF NOT EXISTS uq_mac ON devices(mac_address) "
                    "WHERE mac_address IS NOT NULL AND mac_address <> ''",
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_serial ON devices(manufacturer, serial) "
                    "WHERE serial IS NOT NULL AND serial <> ''"):
            try:
                g.db.execute(sql)
            except sqlite3.IntegrityError:
                pass  # pre-existing duplicates: the sync still never creates new ones
        g.db.commit()
    return g.db


@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d:
        d.close()


# ---------- Home Assistant sync (reads HA's own device/entity/area registries via WebSocket) ----------
class HASession:
    """Minimal Home Assistant WebSocket client (auth + request/response)."""

    def __init__(self):
        import websocket  # pip: websocket-client
        self._websocket = websocket
        self.ws, self._id = websocket.create_connection(ha_ws_url(), timeout=20), 0
        self.ws.recv()  # auth_required
        self.ws.send(json.dumps({"type": "auth", "access_token": ha_token()}))
        if json.loads(self.ws.recv()).get("type") != "auth_ok":
            self.close()
            raise RuntimeError("Home Assistant rejected the access token")

    def call(self, typ, tolerant=False, **params):
        """Returns the result. With tolerant=True a failing call returns None instead of raising."""
        self._id += 1
        try:
            self.ws.send(json.dumps({"id": self._id, "type": typ, **params}))
            while True:
                msg = json.loads(self.ws.recv())
                if msg.get("id") == self._id:
                    break
        except self._websocket.WebSocketTimeoutException:
            if tolerant:
                return None
            raise
        if not msg.get("success"):
            if tolerant:
                return None
            raise RuntimeError(f"{typ} failed: {msg.get('error')}")
        return msg["result"]

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def _pretty(v):
    if not v:
        return None
    v = str(v)
    return "Wi-Fi" if v.lower() == "wifi" else v.replace("_", " ").capitalize()


def _net(diag):
    """Normalize HA's matter/node_diagnostics result (note: HA spells the key 'ip_adresses')."""
    if not isinstance(diag, dict):
        return None
    ips = diag.get("ip_adresses") or diag.get("ip_addresses") or []
    return {"node_type": _pretty(diag.get("node_type")), "network_type": _pretty(diag.get("network_type")),
            "network_name": diag.get("network_name") or None, "mac": diag.get("mac_address") or None,
            "ips": [str(i) for i in ips]}


def fetch_ha_devices(progress=None):
    progress = progress or (lambda *a: None)
    progress(3, "Connecting to Home Assistant")
    sess = HASession()
    try:
        progress(10, "Reading the device registry")
        mdevs = []
        for d in sess.call("config/device_registry/list"):
            ids = [i[1] for i in d.get("identifiers", []) if len(i) > 1 and i[0] == "matter"]
            if ids:
                mdevs.append((d, ids))
        out = []
        for idx, (d, ids) in enumerate(mdevs):
            name = d.get("name_by_user") or d.get("name") or "device"
            progress(15 + 70 * idx / max(len(mdevs), 1), "Reading network info",
                     f"{idx + 1} of {len(mdevs)}: {name}")
            serial = d.get("serial_number")
            for ident in ids:  # fallback: HA also stores the serial as an identifier
                if not serial and ident.startswith("serial_"):
                    serial = ident[len("serial_"):]
            net = _net(sess.call("matter/node_diagnostics", tolerant=True, device_id=d["id"])) or {}
            mac = net.get("mac")
            for conn in d.get("connections", []):  # fallback: MAC in the registry connections
                if not mac and len(conn) > 1 and conn[0] == "mac":
                    mac = conn[1]
            out.append({"id": d["id"], "model_id": d.get("model_id"), "name": d.get("name_by_user") or d.get("name"),
                        "manufacturer": d.get("manufacturer"), "model": d.get("model"), "serial": serial,
                        "mac_address": norm_mac(mac),
                        "ip_addresses": ", ".join(net.get("ips") or []) or None,
                        "network_name": net.get("network_name"), "node_type": net.get("node_type"),
                        "network_type": net.get("network_type")})
        return out
    finally:
        sess.close()


def _taken(col, val, my_id, manufacturer=None):
    """Is this MAC / serial already used by a different record?"""
    if col == "serial":
        return db().execute("SELECT 1 FROM devices WHERE serial=? AND manufacturer IS ? AND id<>?",
                            (val, manufacturer, my_id)).fetchone() is not None
    return db().execute(f"SELECT 1 FROM devices WHERE {col}=? AND id<>?", (val, my_id)).fetchone() is not None


def sync_from_ha(progress=None):
    """Import/update Matter devices. A device is recognised by its HA id, else by MAC, else by
    serial number. Devices that vanished are kept and flagged, never deleted."""
    progress = progress or (lambda *a: None)
    ha = fetch_ha_devices(progress)  # raises on failure -> nothing gets flagged removed
    d, now = db(), time.time()
    ha_ids = {x["id"] for x in ha}
    new = relinked = conflicts = 0
    for i, dev in enumerate(ha):
        progress(85 + 14 * i / max(len(ha), 1), "Saving devices", f"{i + 1} of {len(ha)}: {dev['name'] or 'device'}")
        row = d.execute("SELECT * FROM devices WHERE ha_device_id=?", (dev["id"],)).fetchone()
        if not row:
            cands = []
            if dev["mac_address"]:
                cands += d.execute("SELECT * FROM devices WHERE mac_address=?", (dev["mac_address"],)).fetchall()
            if dev["serial"]:
                cands += d.execute("SELECT * FROM devices WHERE serial=? AND manufacturer IS ?",
                                   (dev["serial"], dev["manufacturer"])).fetchall()
            for c in cands:
                if c["ha_device_id"] and c["ha_device_id"] in ha_ids:
                    continue  # that record belongs to another live HA device
                row = c
                relinked += 1
                break
        my_id = row["id"] if row else -1
        supplied = {k: dev[k] for k in HA_FIELDS if dev[k]}
        for k in ("mac_address", "serial"):
            if k in supplied and _taken(k, supplied[k], my_id, supplied.get("manufacturer") or (row["manufacturer"] if row else None)):
                del supplied[k]  # identifier already used by another record: skip instead of crashing
                conflicts += 1
        old = set(json.loads(row["ha_fields"] or "[]")) if row else set()
        sets = {**supplied, "ha_device_id": dev["id"], "in_ha": 1, "removed_at": None, "last_seen": now,
                "ha_fields": json.dumps(sorted(old | set(supplied)))}
        if dev["model_id"]:
            sets["model_id"] = dev["model_id"]
        if row:
            d.execute("UPDATE devices SET " + ", ".join(f"{k}=?" for k in sets) + " WHERE id=?",
                      (*sets.values(), row["id"]))
        else:
            sets["created"] = now
            d.execute("INSERT INTO devices (" + ", ".join(sets) + ") VALUES (" + ", ".join("?" * len(sets)) + ")",
                      tuple(sets.values()))
            new += 1
    gone = [r for r in d.execute("SELECT id, ha_device_id FROM devices WHERE in_ha=1 AND ha_device_id IS NOT NULL")
            if r["ha_device_id"] not in ha_ids]
    for r in gone:
        d.execute("UPDATE devices SET in_ha=0, removed_at=? WHERE id=?", (now, r["id"]))
    d.commit()
    return new, relinked, len(gone), conflicts


class CodeBlocked(Exception):
    """Code looks wrong; refuse unless the user ticks 'assign anyway'."""


# ---------- routes ----------
SOURCES = {"synced": "Synced from HA", "gone": "No longer in HA", "manual": "Added manually"}
LIST_FACETS = (("vendor", "manufacturer", "Vendor"), ("model", "model", "Model"),
               ("type", "node_type", "Device type"))
TEXT_FILTERS = (("name", "name", "Device"), ("mac", "mac_address", "MAC"),
                ("serial", "serial", "S/N"), ("network", "network_name", "Network name"))
RADIO_SQL = {
    "verified": {"yes": "verified_at IS NOT NULL", "no": "verified_at IS NULL"},
    "qr": {"yes": "COALESCE(qr_payload, '') <> ''", "no": "COALESCE(qr_payload, '') = ''"},
    "source": {"synced": "ha_device_id IS NOT NULL AND in_ha=1",
               "gone": "ha_device_id IS NOT NULL AND in_ha=0", "manual": "ha_device_id IS NULL"},
}


def parse_filters(a):
    f = {k: a.get(k, "").strip() for k, _, _ in TEXT_FILTERS}
    f.update({k: [v for v in a.getlist(k) if v] for k, _, _ in LIST_FACETS})
    f.update({k: (a.get(k, "") if a.get(k, "") in RADIO_SQL[k] else "") for k in RADIO_SQL})
    return f


def where_for(f, skip=None):
    """WHERE clauses for the active filters; `skip` leaves one facet out (see facet_counts)."""
    where, args = [], []
    for key, col, _ in LIST_FACETS:
        if key != skip and f[key]:
            where.append(f"{col} IN ({','.join('?' * len(f[key]))})")
            args += f[key]
    for key, col, _ in TEXT_FILTERS:
        if f[key]:
            where.append(f"{col} LIKE ?")
            args.append(f"%{f[key]}%")
    for key, choices in RADIO_SQL.items():
        if key != skip and f[key]:
            where.append(choices[f[key]])
    return where, args


def facet_counts(f):
    """For every option of every facet: how many devices would match if that option were chosen,
    given all the OTHER filters. This is what keeps the filter overlay free of impossible combinations."""
    d = db()

    def count(where, args):
        return d.execute("SELECT COUNT(*) FROM devices" + (" WHERE " + " AND ".join(where) if where else ""),
                         args).fetchone()[0]
    w, a = where_for(f)
    out = {"total": count(w, a)}
    for key, col, _ in LIST_FACETS:
        w, a = where_for(f, skip=key)
        w = w + [f"COALESCE({col}, '') <> ''"]
        out[key] = {r["v"]: r["n"] for r in d.execute(
            f"SELECT {col} AS v, COUNT(*) AS n FROM devices WHERE {' AND '.join(w)} GROUP BY {col}", a)}
    for key, choices in RADIO_SQL.items():
        w, a = where_for(f, skip=key)
        out[key] = {"": count(w, a), **{val: count(w + [sql], a) for val, sql in choices.items()}}
    return out


@app.get("/filters/options")
def filter_options():
    return jsonify(facet_counts(parse_filters(request.args)))


@app.route("/")
def index():
    f = parse_filters(request.args)
    base = request.args.to_dict(flat=False)
    chips = []

    def chip(label, text, key):
        chips.append({"label": label, "text": text,
                      "url": url_for("index", **{k: v for k, v in base.items() if k != key})})

    for key, _, label in LIST_FACETS:
        if f[key]:
            chip(label, ", ".join(f[key]), key)
    for key, _, label in TEXT_FILTERS:
        if f[key]:
            chip(label, f[key], key)
    if f["verified"]:
        chip("Verified", f["verified"], "verified")
    if f["qr"]:
        chip("QR code", "present" if f["qr"] == "yes" else "missing", "qr")
    if f["source"]:
        chip("Source", SOURCES[f["source"]], "source")

    d = db()
    where, args = where_for(f)
    rows = d.execute("SELECT * FROM devices" + (" WHERE " + " AND ".join(where) if where else "") +
                     " ORDER BY in_ha DESC, name COLLATE NOCASE", args).fetchall()
    values = {k: [r["v"] for r in d.execute(f"SELECT {col} AS v FROM devices WHERE COALESCE({col}, '') <> '' "
                                            f"GROUP BY {col} ORDER BY {col} COLLATE NOCASE")]
              for k, col, _ in LIST_FACETS}
    groups = [
        ("In Home Assistant", [r for r in rows if r["in_ha"]]),
        ("No longer in Home Assistant", [r for r in rows if not r["in_ha"] and r["ha_device_id"]]),
        ("Added manually", [r for r in rows if not r["in_ha"] and not r["ha_device_id"]]),
    ]
    return render_template(
        "index.html", groups=groups, total=len(rows), f=f, values=values, fc=facet_counts(f), chips=chips,
        unscanned=d.execute("SELECT COUNT(*) FROM photos WHERE scanned_at IS NULL").fetchone()[0],
        ha_ok=ha_configured())


# ---------- favicon: FAVICON in .env, or a file data/favicon.svg|png|ico, else the built-in icon ----------
@app.route("/favicon.ico")
def favicon():
    paths = [os.environ.get("FAVICON", "")] + [os.path.join(DATA_DIR, f"favicon.{e}") for e in ("svg", "png", "ico")]
    paths.append(os.path.join(app.root_path, "static", "favicon.svg"))
    for p in paths:
        if p and os.path.isfile(p):
            resp = send_file(os.path.abspath(p))  # mimetype follows the file extension
            resp.headers["Cache-Control"] = "max-age=300"
            return resp
    abort(404)


@app.template_filter("dt")
def fmt_dt(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else "unknown"


SYNC = {"state": "idle", "pct": 0, "stage": "", "detail": "", "message": ""}
_sync_lock = threading.Lock()  # single-process app: progress is kept in memory


def _sync_message(new, relinked, gone, conflicts):
    return (f"Sync finished: {new} new, {relinked} matched by MAC/serial to an existing record, "
            f"{gone} newly marked as no longer in HA."
            + (f" {conflicts} MAC/serial value(s) skipped because another record already uses them." if conflicts else ""))


def _run_sync():
    def progress(pct, stage, detail=""):
        SYNC.update(pct=round(pct, 1), stage=stage, detail=detail)
    with app.app_context():
        try:
            res = sync_from_ha(progress)
            SYNC.update(state="done", pct=100, stage="Finished", detail="", message=_sync_message(*res))
        except Exception as e:  # nothing is written unless the whole sync succeeds
            SYNC.update(state="error", stage="Failed", detail="", message=f"Sync failed, nothing was changed: {e}")


@app.post("/sync")
def sync():
    if not ha_configured():
        return jsonify(error="Set HA_URL and HA_TOKEN in .env first."), 400
    with _sync_lock:
        if SYNC["state"] != "running":
            SYNC.update(state="running", pct=0, stage="Starting", detail="", message="")
            threading.Thread(target=_run_sync, daemon=True).start()
    if request.headers.get("X-Requested-With"):
        return jsonify(started=True)
    return redirect(url_for("index"))


@app.get("/sync/status")
def sync_status():
    return jsonify(SYNC)


@app.route("/device/new", methods=["POST"])
def new_device():
    cur = db().execute("INSERT INTO devices (name, in_ha, created) VALUES ('New device', 0, ?)",
                       (time.time(),))
    db().commit()
    return redirect(url_for("device", did=cur.lastrowid))


def to_short(digits):
    """11-digit equivalent of a (validated) 11- or 21-digit manual pairing code."""
    if len(digits) == 11:
        return digits
    c1, c2, c3 = int(digits[0]), int(digits[1:6]), int(digits[6:10])
    return mc.encode_manual_pairing_code((((c1 & 3) << 2) | (c2 >> 14)) << 8,
                                         mc._passcode_from_chunks(c1, c2, c3))


def set_manual_only(did, raw, typed=False, force=False):
    """Keep a pairing code (typed by a person, or read from a photo) while no QR code exists.
    It always stays unverified until a matching QR code is uploaded."""
    digits = mc.validate_matter_manual_code(raw)  # raises SetupCodeError
    short, d = to_short(digits), db()
    if d.execute("SELECT qr_payload FROM devices WHERE id=?", (did,)).fetchone()["qr_payload"]:
        raise CodeBlocked("This device already has a QR code.")
    if not force:
        dup = d.execute("SELECT name FROM devices WHERE manual_code=? AND id<>?", (short, did)).fetchone()
        if dup:
            raise CodeBlocked(f'This pairing code is already stored on "{dup["name"]}".')
    d.execute("UPDATE devices SET manual_code=?, verified_at=NULL WHERE id=?", (short, did))
    if typed:
        d.execute("UPDATE devices SET typed_code=? WHERE id=?", (digits, did))


def scan_device(did, only_new=True):
    """Read QR codes / printed pairing codes from the device's photos and, when it is
    unambiguous and safe, store the code. Returns [(message, category)]. Never overwrites
    an existing QR code, and goes through the same duplicate/product-ID checks."""
    d = db()
    photos = d.execute("SELECT id, data FROM photos WHERE data IS NOT NULL AND device_id=?" + (" AND scanned_at IS NULL" if only_new else ""),
                       (did,)).fetchall()
    if not photos:
        return []
    for p in photos:
        res = scanner.scan_image(p["data"])
        d.execute("UPDATE photos SET scan_json=?, scanned_at=? WHERE id=?", (json.dumps(res), time.time(), p["id"]))
    d.commit()
    results = [json.loads(r[0]) for r in d.execute(
        "SELECT scan_json FROM photos WHERE device_id=? AND scan_json IS NOT NULL", (did,))]
    mts = list(dict.fromkeys(m for r in results for m in r["mt"]))
    manuals = list(dict.fromkeys(m for r in results for m in r["manual"]))
    dev = d.execute("SELECT qr_payload, manual_code FROM devices WHERE id=?", (did,)).fetchone()
    msgs = []

    def store(code):
        try:
            if code.startswith("MT:"):
                verified = set_code(did, code)
                msg = "A Matter QR code was found in a photo and saved."
                if verified:
                    msg += " It matches the pairing code you entered earlier, so it is verified."
            else:
                set_manual_only(did, code)
                msg = ("A pairing code was read from a photo and kept as unverified. "
                       "The QR code has not been uploaded yet.")
            d.commit()
            msgs.append((msg, "ok"))
        except CodeBlocked as e:
            msgs.append((f"A code was found in a photo but not saved: {e}", "err"))
        except mc.SetupCodeError as e:
            msgs.append((f"A code was found in a photo but is invalid: {e}", "err"))

    if dev["qr_payload"]:
        if any(m != dev["qr_payload"] for m in mts):
            msgs.append(("A photo shows a different Matter QR code than the stored one. Nothing was changed.", "err"))
    elif len(mts) == 1:
        store(mts[0])
    elif len(mts) > 1:
        msgs.append(("Several different Matter QR codes were found in the photos. Choose one in the archive.", "err"))
    elif not dev["manual_code"] and len(manuals) == 1:
        store(manuals[0])
    elif not dev["manual_code"] and len(manuals) > 1:
        msgs.append(("Several different pairing codes were read from the photos. Choose one in the archive.", "err"))
    return msgs


def derived_codes(qr_payload):
    """Pairing codes computed from the stored MT: payload: {'short': 11 digits, 'long': 21 digits}."""
    try:
        p = mc.parse_mt_payload(qr_payload)
    except Exception:
        p = None
    if not p:
        return None
    return {"short": mc.encode_manual_pairing_code(p["discriminator"], p["passcode"]),
            "long": mc.encode_manual_pairing_code(p["discriminator"], p["passcode"],
                                                  vendor_id=p["vendor_id"], product_id=p["product_id"]),
            "p": p}


def check_typed_code(qr_payload, typed):
    """Compare a pairing code typed from the sticker with the one derived from the QR."""
    dc = derived_codes(qr_payload)
    if not dc:
        return False, "The stored QR code can't be decoded."
    digits = re.sub(r"\D", "", typed or "")
    if len(digits) not in (11, 21):
        return False, f"Expected 11 digits (or 21 for the long code), but got {len(digits)}."
    expected = dc["short"] if len(digits) == 11 else dc["long"]
    if digits == expected:
        return True, "Verified: the pairing code you typed matches the code derived from the QR."
    try:
        mc.validate_matter_manual_code(digits)
    except mc.SetupCodeError as e:
        diffs = [str(i + 1) for i, (a, b) in enumerate(zip(digits, expected)) if a != b]
        where = f" It differs from the QR's code at digit(s) {', '.join(diffs)}." if len(diffs) <= 4 else ""
        return False, f"Not verified: {e}{where} Check what you typed against the sticker."
    c1, c2, c3 = int(digits[0]), int(digits[1:6]), int(digits[6:10])
    passcode, short_disc = mc._passcode_from_chunks(c1, c2, c3), ((c1 & 3) << 2) | (c2 >> 14)
    diff = []
    if passcode != dc["p"]["passcode"]:
        diff.append("passcode")
    if short_disc != dc["p"]["discriminator"] >> 8:
        diff.append("discriminator")
    if len(digits) == 21 and (int(digits[10:15]), int(digits[15:20])) != (dc["p"]["vendor_id"], dc["p"]["product_id"]):
        diff.append("vendor/product ID")
    return False, ("Not verified: the typed code is valid but differs from the QR's in its "
                   + " and ".join(diff or ["content"]) + ". They probably come from different stickers or devices.")


def device_view(did):
    row = dict(db().execute("SELECT * FROM devices WHERE id=?", (did,)).fetchone())
    row["locked"] = set(json.loads(row["ha_fields"] or "[]")) if row["ha_device_id"] else set()
    row["derived"] = derived_codes(row["qr_payload"]) if row["qr_payload"] else None
    photos = [dict(p, scan=json.loads(p["scan_json"]) if p["scan_json"] else None)
              for p in db().execute("SELECT id, device_id, filename, original_name, created, scan_json, scanned_at "
                                    "FROM photos WHERE device_id=? ORDER BY created, id", (did,))]
    row["photos"] = photos
    row["photos_matter"] = [p for p in photos if p["scan"] and (p["scan"]["mt"] or p["scan"]["manual"])]
    row["photos_other"] = [p for p in photos if p not in row["photos_matter"]]
    return row


@app.route("/device/<int:did>", methods=["GET", "POST"])
def device(did):
    d = db()
    if not d.execute("SELECT 1 FROM devices WHERE id=?", (did,)).fetchone():
        return redirect(url_for("index"))
    if request.method == "POST":
        f, row = request.form, d.execute("SELECT * FROM devices WHERE id=?", (did,)).fetchone()
        locked = set(json.loads(row["ha_fields"] or "[]")) if row["ha_device_id"] else set()
        vals = {k: f[k].strip() for k in HA_FIELDS + ("description",) if k in f and k not in locked}
        if "mac_address" in vals:
            vals["mac_address"] = norm_mac(vals["mac_address"])
        if "serial" in vals:
            vals["serial"] = vals["serial"] or None
        try:
            if vals:
                d.execute("UPDATE devices SET " + ", ".join(f"{k}=?" for k in vals) + " WHERE id=?",
                          (*vals.values(), did))
            d.commit()
            flash("Saved.")
        except sqlite3.IntegrityError:
            d.rollback()
            flash("Not saved: another device already has this MAC address or serial number.", "err")
        return redirect(url_for("device", did=did))
    return render_template("device.html", d=device_view(did))


@app.post("/device/<int:did>/photos")
def upload_photos(did):
    d = db()
    if not d.execute("SELECT 1 FROM devices WHERE id=?", (did,)).fetchone():
        return redirect(url_for("index"))
    # originals are stored byte-for-byte and never modified
    for photo in request.files.getlist("photos"):
        if photo and photo.filename:
            ext = os.path.splitext(photo.filename)[1].lower()[:6]
            if ext in (".jpg", ".jpeg", ".png", ".webp", ".heic", ".gif"):
                name = f"{uuid.uuid4().hex}{ext}"
                d.execute("INSERT INTO photos (device_id, filename, original_name, created, data) VALUES (?,?,?,?,?)",
                          (did, name, photo.filename, time.time(), photo.read()))
    d.commit()
    for m, cat in scan_device(did):
        flash(m, cat)
    return redirect(url_for("device", did=did) + "#photos")


@app.post("/device/<int:did>/use-code")
def use_code(did):
    """Take a code detected in a photo (button in the archive)."""
    code, force = request.form.get("code", "").strip(), bool(request.form.get("force"))
    try:
        if code.upper().startswith("MT:"):
            verified = set_code(did, code, force=force)
            msg = "QR code saved." + (" It matches the pairing code you entered earlier, so it is verified." if verified else "")
        else:
            set_manual_only(did, code, force=force)
            msg = "Pairing code kept as unverified. The QR code has not been uploaded yet."
        db().commit()
        flash(msg, "ok")
    except CodeBlocked as e:
        return render_template("device.html", d=device_view(did), blocked=str(e), blocked_code=code)
    except mc.SetupCodeError as e:
        flash(str(e), "err")
    return redirect(url_for("device", did=did))


@app.post("/device/<int:did>/verify")
def verify(did):
    typed = request.form.get("typed", "")
    row = db().execute("SELECT qr_payload FROM devices WHERE id=?", (did,)).fetchone()
    if not row:
        return redirect(url_for("index"))
    if row["qr_payload"]:
        ok, msg = check_typed_code(row["qr_payload"], typed)
        if ok:
            db().execute("UPDATE devices SET verified_at=? WHERE id=?", (time.time(), did))
            db().commit()
        flash(msg, "ok" if ok else "err")
    else:
        try:
            set_manual_only(did, typed, typed=True)
            db().commit()
            flash("Looks like the QR code has not been uploaded yet. The pairing code was kept, "
                  "but it stays unverified until the QR code is uploaded.", "ok")
        except (CodeBlocked, mc.SetupCodeError) as e:
            flash(str(e), "err")
    return redirect(url_for("device", did=did))


@app.post("/device/<int:did>/scan")
def rescan(did):
    msgs = scan_device(did, only_new=False)
    for m, cat in msgs:
        flash(m, cat)
    if not msgs:
        flash("Photos scanned. No new code to save.")
    return redirect(url_for("device", did=did) + "#photos")


@app.post("/scan-all")
def scan_all():
    ids = [r[0] for r in db().execute("SELECT DISTINCT device_id FROM photos WHERE scanned_at IS NULL")]
    for did in ids:
        for m, cat in scan_device(did):
            name = db().execute("SELECT name FROM devices WHERE id=?", (did,)).fetchone()
            flash(f"{name['name'] if name else did}: {m}", cat)
    flash(f"Scanned the photos of {len(ids)} device(s).")
    return redirect(url_for("index"))


@app.post("/photo/<int:pid>/delete")
def photo_delete(pid):
    row = db().execute("SELECT id, device_id FROM photos WHERE id=?", (pid,)).fetchone()
    if not row:
        return redirect(url_for("index"))
    db().execute("DELETE FROM photos WHERE id=?", (pid,))
    db().commit()
    flash("Photo deleted.")
    return redirect(url_for("device", did=row["device_id"]))


def _qr_bytes(payload, kind):
    buf = io.BytesIO()
    segno.make(payload, error="q", micro=False).save(
        buf, kind=kind, scale=10 if kind == "png" else 6, border=4, dark="black", light="white")
    return buf.getvalue()


@app.route("/device/<int:did>/qr.<fmt>")
def qr(did, fmt):
    """Freshly generated, clean pairing QR from the stored MT: payload."""
    row = db().execute("SELECT name, qr_payload FROM devices WHERE id=?", (did,)).fetchone()
    if fmt not in ("svg", "png") or not row or not row["qr_payload"]:
        abort(404)
    resp = Response(_qr_bytes(row["qr_payload"], fmt),
                    mimetype="image/svg+xml" if fmt == "svg" else "image/png")
    if request.args.get("dl"):
        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", row["name"] or "device").strip("_") or "device"
        resp.headers["Content-Disposition"] = f'attachment; filename="matter-{slug}.{fmt}"'
    return resp


@app.route("/device/<int:did>/label")
def label(did):
    row = db().execute("SELECT * FROM devices WHERE id=?", (did,)).fetchone()
    if not row or not row["qr_payload"]:
        abort(404)
    return render_template("label.html", d=row)


def set_code(did, raw, force=False):
    """Store a Matter QR payload. Returns True if it was verified automatically by a pairing
    code a person typed earlier. Caller commits."""
    d = db()
    qr = raw.strip().upper()
    p = mc.parse_mt_payload(qr) if qr.startswith("MT:") else None
    if not p:
        raise mc.SetupCodeError("That is not a valid Matter QR code.")
    manual = mc.encode_manual_pairing_code(p["discriminator"], p["passcode"])
    cur = d.execute("SELECT qr_payload, manual_code, typed_code, model_id, model FROM devices WHERE id=?",
                    (did,)).fetchone()
    if not force:
        dup = d.execute("SELECT name FROM devices WHERE manual_code=? AND id<>?", (manual, did)).fetchone()
        if dup:
            raise CodeBlocked(f'This code is already stored on "{dup["name"]}".')
        if not cur["qr_payload"] and cur["manual_code"] and cur["manual_code"] != manual:
            raise CodeBlocked("This QR code does not match the pairing code already entered for this device.")
        # HA stores the Matter product ID of each device (model_id) -> exact cross-check
        if cur["model_id"] and str(p["product_id"]) != str(cur["model_id"]):
            raise CodeBlocked(f"The QR code is for product ID {p['product_id']}, but Home Assistant reports "
                              f'product ID {cur["model_id"]} for this device ({cur["model"] or "?"}).')
    d.execute("""UPDATE devices SET qr_payload=?, manual_code=?, vendor_id=?, product_id=?,
                 discriminator=? WHERE id=?""", (qr, manual, p["vendor_id"], p["product_id"], p["discriminator"], did))
    verified = False
    if cur["qr_payload"] != qr:  # new/changed QR -> verification starts over
        d.execute("UPDATE devices SET verified_at=NULL WHERE id=?", (did,))
        if cur["typed_code"] and check_typed_code(qr, cur["typed_code"])[0]:
            d.execute("UPDATE devices SET verified_at=? WHERE id=?", (time.time(), did))
            verified = True
        d.execute("UPDATE devices SET typed_code=NULL WHERE id=?", (did,))
    return verified


@app.post("/device/<int:did>/delete")
def delete(did):
    d = db()
    d.execute("DELETE FROM photos WHERE device_id=?", (did,))
    d.execute("DELETE FROM devices WHERE id=?", (did,))
    d.commit()
    flash("Deleted.")
    return redirect(url_for("index"))


@app.route("/photo/<int:pid>/file")
def photo_file(pid):
    row = db().execute("SELECT filename, data FROM photos WHERE id=?", (pid,)).fetchone()
    if not row or row["data"] is None:
        abort(404)
    mime = mimetypes.guess_type(row["filename"])[0] or "application/octet-stream"
    resp = Response(row["data"], mimetype=mime)
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


if __name__ == "__main__":
    # Development server. In the Home Assistant app, gunicorn runs this instead (see start.py).
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)),
            ssl_context="adhoc" if os.environ.get("ADHOC_TLS", "").lower() in ("1", "true", "yes") else None)
