"""Daktari local MVP server. Uses only Python's standard library and SQLite."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import smtplib
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from email.message import EmailMessage
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
LOCAL_DATA = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share")) / "Daktari"
DB_PATH = Path(os.environ.get("DAKTARI_DB", LOCAL_DATA / "daktari.sqlite3"))
HOST = os.environ.get("DAKTARI_HOST", "127.0.0.1")
PORT = int(os.environ.get("DAKTARI_PORT", "8000"))
SESSION_SECONDS = 12 * 60 * 60
SESSIONS: dict[str, tuple[int, float]] = {}
LOGIN_FAILURES: dict[str, list[float]] = {}
SESSION_LOCK = threading.Lock()


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA busy_timeout = 10000")
    return db


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 240_000)
    return f"{salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 240_000)
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def now_local() -> datetime:
    # Appointment timestamps are clinic-local wall time (Africa/Nairobi in the demo).
    return datetime.now().replace(second=0, microsecond=0)


def stamp(value: datetime | None = None) -> str:
    return (value or now_local()).strftime("%Y-%m-%dT%H:%M")


def initialize() -> None:
    with connect() as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript("""
        CREATE TABLE IF NOT EXISTS clinics (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, timezone TEXT NOT NULL DEFAULT 'Africa/Nairobi'
        );
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY, clinic_id INTEGER NOT NULL REFERENCES clinics(id),
            role TEXT NOT NULL CHECK(role IN ('admin','doctor','patient')), name TEXT NOT NULL,
            email TEXT NOT NULL COLLATE NOCASE UNIQUE, phone TEXT NOT NULL DEFAULT '',
            password_hash TEXT NOT NULL, doctor_id INTEGER, patient_id INTEGER,
            sms_enabled INTEGER NOT NULL DEFAULT 1, email_enabled INTEGER NOT NULL DEFAULT 1,
            active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS doctors (
            id INTEGER PRIMARY KEY, clinic_id INTEGER NOT NULL REFERENCES clinics(id), user_id INTEGER UNIQUE REFERENCES users(id),
            name TEXT NOT NULL, email TEXT NOT NULL COLLATE NOCASE UNIQUE, phone TEXT NOT NULL DEFAULT '',
            specialty TEXT NOT NULL, weekdays TEXT NOT NULL DEFAULT '[0,1,2,3,4,5]',
            opens_at TEXT NOT NULL DEFAULT '08:30', closes_at TEXT NOT NULL DEFAULT '17:00',
            slot_minutes INTEGER NOT NULL DEFAULT 30, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS patients (
            id INTEGER PRIMARY KEY, clinic_id INTEGER NOT NULL REFERENCES clinics(id), user_id INTEGER UNIQUE REFERENCES users(id),
            name TEXT NOT NULL, email TEXT NOT NULL COLLATE NOCASE UNIQUE, phone TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS appointments (
            id INTEGER PRIMARY KEY, clinic_id INTEGER NOT NULL REFERENCES clinics(id),
            patient_id INTEGER NOT NULL REFERENCES patients(id), doctor_id INTEGER NOT NULL REFERENCES doctors(id),
            booked_by INTEGER NOT NULL REFERENCES users(id), start_at TEXT NOT NULL, duration_minutes INTEGER NOT NULL DEFAULT 30,
            visit_type TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('Pending','Confirmed','Completed','Cancelled')),
            notes TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS appointments_clinic_start ON appointments(clinic_id,start_at);
        CREATE INDEX IF NOT EXISTS appointments_doctor_start ON appointments(doctor_id,start_at,status);
        CREATE INDEX IF NOT EXISTS appointments_patient_start ON appointments(patient_id,start_at);
        CREATE TABLE IF NOT EXISTS reminders (
            id INTEGER PRIMARY KEY, appointment_id INTEGER NOT NULL REFERENCES appointments(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id), channel TEXT NOT NULL CHECK(channel IN ('email','sms')),
            scheduled_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','sent','failed','cancelled')),
            attempts INTEGER NOT NULL DEFAULT 0, sent_at TEXT, last_error TEXT, created_at TEXT NOT NULL,
            UNIQUE(appointment_id,channel,scheduled_at)
        );
        CREATE INDEX IF NOT EXISTS reminders_due ON reminders(status,scheduled_at);
        """)
        if db.execute("SELECT COUNT(*) FROM clinics").fetchone()[0]:
            return
        db.execute("INSERT INTO clinics(id,name,timezone) VALUES(1,?,?)", ("Lakeview Medical Centre", "Africa/Nairobi"))
        clinic_id = 1
        admin_id = db.execute("INSERT INTO users(clinic_id,role,name,email,phone,password_hash,created_at) VALUES(?,?,?,?,?,?,?)",
                              (clinic_id, "admin", "James Mwangi", "admin@lakeview.test", "+254700000001", hash_password("Clinic123!"), stamp())).lastrowid
        doctor_specs = [
            ("Dr. Aisha Kamau", "aisha@lakeview.test", "+254712345678", "Family medicine"),
            ("Dr. Samuel Njoroge", "samuel@lakeview.test", "+254722481390", "Cardiology"),
            ("Dr. James Otieno", "james.otieno@lakeview.test", "+254701993214", "Paediatrics"),
            ("Dr. Wanjiku Muriithi", "wanjiku@lakeview.test", "+254711256991", "Dermatology"),
            ("Dr. Peter Mwangi", "peter@lakeview.test", "+254728443602", "Orthopaedics"),
            ("Dr. Grace Achieng", "grace@lakeview.test", "+254740520163", "General practice"),
        ]
        doctor_ids: list[int] = []
        for name, email, phone, specialty in doctor_specs:
            user_id = db.execute("INSERT INTO users(clinic_id,role,name,email,phone,password_hash,created_at) VALUES(?,?,?,?,?,?,?)",
                                 (clinic_id, "doctor", name, email, phone, hash_password("Doctor123!"), stamp())).lastrowid
            doctor_id = db.execute("INSERT INTO doctors(clinic_id,user_id,name,email,phone,specialty,created_at) VALUES(?,?,?,?,?,?,?)",
                                   (clinic_id, user_id, name, email, phone, specialty, stamp())).lastrowid
            db.execute("UPDATE users SET doctor_id=? WHERE id=?", (doctor_id, user_id))
            doctor_ids.append(doctor_id)
        patient_specs = [
            ("Amina Wanjiku", "amina@lakeview.test", "+254712345678"), ("Brian Kipchoge", "brian@lakeview.test", "+254722481390"),
            ("Faith Njeri", "faith@lakeview.test", "+254701993214"), ("David Ochieng", "david@lakeview.test", "+254733680012"),
            ("Mercy Atieno", "mercy@lakeview.test", "+254711256991"), ("Kamau Njenga", "kamau@lakeview.test", "+254728443602"),
            ("Zawadi Hassan", "zawadi@lakeview.test", "+254740520163"), ("John Mwende", "john@lakeview.test", "+254715984702"),
            ("Naliaka Wekesa", "naliaka@lakeview.test", "+254702819445"), ("Peter Kilonzo", "kilonzo@lakeview.test", "+254725664281"),
        ]
        patient_ids: list[int] = []
        for name, email, phone in patient_specs:
            user_id = db.execute("INSERT INTO users(clinic_id,role,name,email,phone,password_hash,created_at) VALUES(?,?,?,?,?,?,?)",
                                 (clinic_id, "patient", name, email, phone, hash_password("Patient123!"), stamp())).lastrowid
            patient_id = db.execute("INSERT INTO patients(clinic_id,user_id,name,email,phone,created_at) VALUES(?,?,?,?,?,?)",
                                    (clinic_id, user_id, name, email, phone, stamp())).lastrowid
            db.execute("UPDATE users SET patient_id=? WHERE id=?", (patient_id, user_id))
            patient_ids.append(patient_id)
        today = now_local().date()
        demo = [
            (0, 0, 0, "08:30", "General consultation", "Confirmed"), (1, 1, 0, "09:00", "Cardiology follow-up", "Pending"),
            (2, 2, 0, "09:30", "Paediatric check-up", "Confirmed"), (3, 0, 0, "10:00", "General consultation", "Confirmed"),
            (4, 3, 0, "10:30", "Skin consultation", "Pending"), (5, 4, 0, "11:00", "Orthopaedic review", "Confirmed"),
            (6, 5, 0, "11:30", "Follow-up", "Completed"), (7, 1, 0, "12:00", "Cardiology review", "Confirmed"),
            (8, 2, 1, "14:00", "Paediatric check-up", "Pending"), (9, 0, 1, "14:30", "Follow-up", "Confirmed"),
            (0, 0, -7, "10:00", "Annual wellness check", "Completed"), (0, 0, -31, "09:30", "Blood pressure review", "Completed"),
        ]
        for patient_index, doctor_index, day_offset, hm, visit, status in demo:
            date_text = (today + timedelta(days=day_offset)).isoformat()
            db.execute("INSERT INTO appointments(clinic_id,patient_id,doctor_id,booked_by,start_at,visit_type,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                       (clinic_id, patient_ids[patient_index], doctor_ids[doctor_index], admin_id, f"{date_text}T{hm}", visit, status, stamp(), stamp()))


def user_json(row: sqlite3.Row) -> dict[str, Any]:
    return {"id": row["id"], "role": row["role"], "name": row["name"], "email": row["email"],
            "phone": row["phone"], "doctorId": row["doctor_id"], "patientId": row["patient_id"],
            "smsEnabled": bool(row["sms_enabled"]), "emailEnabled": bool(row["email_enabled"])}


def doctor_json(row: sqlite3.Row) -> dict[str, Any]:
    return {"id": row["id"], "userId": row["user_id"], "name": row["name"], "email": row["email"],
            "phone": row["phone"], "specialty": row["specialty"], "weekdays": json.loads(row["weekdays"]),
            "opensAt": row["opens_at"], "closesAt": row["closes_at"], "slotMinutes": row["slot_minutes"], "active": bool(row["active"])}


def patient_json(row: sqlite3.Row) -> dict[str, Any]:
    return {"id": row["id"], "userId": row["user_id"], "name": row["name"], "email": row["email"],
            "phone": row["phone"], "createdAt": row["created_at"]}


def appointment_json(row: sqlite3.Row) -> dict[str, Any]:
    return {"id": row["id"], "patientId": row["patient_id"], "patient": row["patient_name"],
            "patientEmail": row["patient_email"], "patientPhone": row["patient_phone"], "doctorId": row["doctor_id"],
            "doctor": row["doctor_name"], "specialty": row["specialty"], "startAt": row["start_at"],
            "durationMinutes": row["duration_minutes"], "type": row["visit_type"], "status": row["status"],
            "notes": row["notes"], "createdAt": row["created_at"]}


def appointment_query(db: sqlite3.Connection, clinic_id: int, where: str = "", args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    sql = """SELECT a.*,p.name patient_name,p.email patient_email,p.phone patient_phone,
             d.name doctor_name,d.specialty FROM appointments a
             JOIN patients p ON p.id=a.patient_id JOIN doctors d ON d.id=a.doctor_id
             WHERE a.clinic_id=? """ + where + " ORDER BY a.start_at DESC"
    return [appointment_json(row) for row in db.execute(sql, (clinic_id, *args)).fetchall()]


def available_slots(db: sqlite3.Connection, doctor: sqlite3.Row, date_text: str, ignore_id: int | None = None) -> list[dict[str, str]]:
    try:
        day = datetime.strptime(date_text, "%Y-%m-%d").date()
        opens = datetime.strptime(doctor["opens_at"], "%H:%M")
        closes = datetime.strptime(doctor["closes_at"], "%H:%M")
    except (ValueError, TypeError):
        return []
    if day < now_local().date() or day.weekday() not in json.loads(doctor["weekdays"]):
        return []
    slots: list[dict[str, str]] = []
    current = opens
    while current + timedelta(minutes=doctor["slot_minutes"]) <= closes:
        start_at = f"{day.isoformat()}T{current.strftime('%H:%M')}"
        if not doctor_availability(db, doctor, start_at, ignore_id):
            slots.append({"startAt": start_at, "label": current.strftime("%I:%M %p").lstrip("0")})
        current += timedelta(minutes=doctor["slot_minutes"])
    return slots


def doctor_availability(db: sqlite3.Connection, doctor: sqlite3.Row, start_at: str, ignore_id: int | None = None) -> str | None:
    try:
        start = datetime.strptime(start_at, "%Y-%m-%dT%H:%M")
        opens = datetime.strptime(doctor["opens_at"], "%H:%M").time()
        closes = datetime.strptime(doctor["closes_at"], "%H:%M").time()
        weekdays = json.loads(doctor["weekdays"])
    except (ValueError, TypeError):
        return "Choose a valid appointment date and time."
    if start < now_local():
        return "Appointments must be booked in the future."
    if start.weekday() not in weekdays or start.time() < opens or (start + timedelta(minutes=doctor["slot_minutes"])).time() > closes:
        return "That time is outside this doctor’s clinic hours."
    if start.minute % doctor["slot_minutes"] != 0:
        return f"Appointments must start on a {doctor['slot_minutes']}-minute boundary."
    end = start + timedelta(minutes=doctor["slot_minutes"])
    params: tuple[Any, ...] = (doctor["id"], stamp(end), stamp(start))
    sql = "SELECT id FROM appointments WHERE doctor_id=? AND status NOT IN ('Cancelled','Completed') AND start_at < ? AND julianday(start_at, '+' || duration_minutes || ' minutes') > julianday(?)"
    if ignore_id:
        sql += " AND id!=?"
        params += (ignore_id,)
    if db.execute(sql + " LIMIT 1", params).fetchone():
        return "That doctor already has an appointment at this time. Choose another slot."
    return None


def enqueue_reminders(db: sqlite3.Connection, appointment_id: int, patient: sqlite3.Row, start_at: str) -> None:
    user_id = patient["user_id"] if "user_id" in patient.keys() else patient["id"]
    if not user_id:
        return
    recipient = db.execute("SELECT id,email_enabled,sms_enabled FROM users WHERE id=? AND active=1", (user_id,)).fetchone()
    if not recipient:
        return
    try:
        start = datetime.strptime(start_at, "%Y-%m-%dT%H:%M")
    except ValueError:
        return
    for lead in (timedelta(hours=24), timedelta(hours=2)):
        scheduled = start - lead
        if scheduled <= now_local():
            continue
        for channel, enabled in (("email", recipient["email_enabled"]), ("sms", recipient["sms_enabled"])):
            if enabled:
                db.execute("""INSERT INTO reminders(appointment_id,user_id,channel,scheduled_at,created_at) VALUES(?,?,?,?,?)
                           ON CONFLICT(appointment_id,channel,scheduled_at) DO UPDATE SET status='queued',attempts=0,
                           sent_at=NULL,last_error=NULL,created_at=excluded.created_at WHERE reminders.status!='sent'""",
                           (appointment_id, recipient["id"], channel, stamp(scheduled), stamp()))


def deliver_email(to: str, subject: str, body: str) -> None:
    host = os.environ.get("DAKTARI_SMTP_HOST")
    if not host:
        raise RuntimeError("SMTP is not configured")
    message = EmailMessage()
    message["From"] = os.environ.get("DAKTARI_SMTP_FROM", os.environ.get("DAKTARI_SMTP_USER", ""))
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    port = int(os.environ.get("DAKTARI_SMTP_PORT", "587"))
    with smtplib.SMTP(host, port, timeout=15) as smtp:
        smtp.starttls()
        if os.environ.get("DAKTARI_SMTP_USER"):
            smtp.login(os.environ["DAKTARI_SMTP_USER"], os.environ.get("DAKTARI_SMTP_PASSWORD", ""))
        smtp.send_message(message)


def deliver_sms(to: str, body: str) -> None:
    sid, token, sender = (os.environ.get(key, "") for key in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER"))
    if not (sid and token and sender):
        raise RuntimeError("Twilio SMS is not configured")
    url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
    data = urllib.parse.urlencode({"From": sender, "To": to, "Body": body}).encode()
    auth = base64.b64encode(f"{sid}:{token}".encode()).decode()
    request = urllib.request.Request(url, data=data, headers={"Authorization": f"Basic {auth}"})
    with urllib.request.urlopen(request, timeout=15) as response:
        if response.status >= 300:
            raise RuntimeError(f"SMS provider returned HTTP {response.status}")


def reminder_worker() -> None:
    while True:
        time.sleep(20)
        try:
            with connect() as db:
                due = db.execute("""SELECT r.id,r.channel,p.email,p.phone,p.name,a.start_at,a.visit_type,d.name doctor_name
                                  FROM reminders r JOIN users p ON p.id=r.user_id
                                  JOIN appointments a ON a.id=r.appointment_id JOIN doctors d ON d.id=a.doctor_id
                                  WHERE r.status='queued' AND r.scheduled_at<=? AND a.status='Confirmed'
                                  AND a.start_at>? LIMIT 25""", (stamp(), stamp())).fetchall()
                for row in due:
                    if row["channel"] == "email" and not os.environ.get("DAKTARI_SMTP_HOST"):
                        continue
                    if row["channel"] == "sms" and not all(os.environ.get(key) for key in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER")):
                        continue
                    starts = datetime.strptime(row["start_at"], "%Y-%m-%dT%H:%M").strftime("%A, %d %B at %H:%M")
                    body = f"Reminder from Lakeview Medical Centre: you have an appointment scheduled for {starts}. Sign in to Daktari for details."
                    try:
                        if row["channel"] == "email":
                            deliver_email(row["email"], "Appointment reminder — Lakeview Medical Centre", body)
                        else:
                            deliver_sms(row["phone"], body)
                        db.execute("UPDATE reminders SET status='sent',sent_at=?,attempts=attempts+1,last_error=NULL WHERE id=?", (stamp(), row["id"]))
                    except Exception as exc:
                        attempts = db.execute("SELECT attempts FROM reminders WHERE id=?", (row["id"],)).fetchone()[0] + 1
                        state = "failed" if attempts >= 5 else "queued"
                        retry_at = stamp(now_local() + timedelta(minutes=5))
                        db.execute("UPDATE reminders SET status=?,scheduled_at=?,attempts=?,last_error=? WHERE id=?",
                                   (state, retry_at, attempts, str(exc)[:240], row["id"]))
        except Exception as exc:
            print(f"Reminder worker: {exc}", flush=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "DaktariMVP/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", flush=True)

    def send_json(self, status: int, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.security_headers()
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 65536:
            raise ValueError("Request is too large.")
        if not length:
            return {}
        data = json.loads(self.rfile.read(length))
        if not isinstance(data, dict):
            raise ValueError("A JSON object is required.")
        return data

    def fail(self, status: int, message: str) -> None:
        self.send_json(status, {"error": message})

    def current_user(self) -> sqlite3.Row | None:
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            token = cookie.get("daktari_session").value if cookie.get("daktari_session") else ""
        except Exception:
            token = ""
        if not token:
            return None
        with SESSION_LOCK:
            session = SESSIONS.get(token)
            if not session or session[1] < time.time():
                SESSIONS.pop(token, None)
                return None
            SESSIONS[token] = (session[0], time.time() + SESSION_SECONDS)
            user_id = session[0]
        with connect() as db:
            return db.execute("SELECT * FROM users WHERE id=? AND active=1", (user_id,)).fetchone()

    def require_user(self) -> sqlite3.Row | None:
        user = self.current_user()
        if not user:
            self.fail(HTTPStatus.UNAUTHORIZED, "Sign in to continue.")
        return user

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/session":
            user = self.current_user()
            self.send_json(200, {"user": user_json(user) if user else None})
            return
        if path.startswith("/api/"):
            user = self.require_user()
            if not user:
                return
            with connect() as db:
                if path == "/api/bootstrap":
                    self.bootstrap(db, user)
                    return
                if path == "/api/availability":
                    self.availability(db, user, parse_qs(parsed.query))
                    return
                if path == "/api/reminders":
                    if user["role"] != "admin":
                        return self.fail(403, "Clinic administrators only.")
                    rows = db.execute("""SELECT r.*,p.name patient,d.name doctor,a.start_at FROM reminders r
                                      JOIN users p ON p.id=r.user_id JOIN appointments a ON a.id=r.appointment_id
                                      JOIN doctors d ON d.id=a.doctor_id WHERE a.clinic_id=?
                                      ORDER BY r.scheduled_at DESC LIMIT 200""", (user["clinic_id"],)).fetchall()
                    self.send_json(200, {"reminders": [dict(row) for row in rows]})
                    return
            self.fail(404, "Not found.")
            return
        self.serve_static(path)

    def bootstrap(self, db: sqlite3.Connection, user: sqlite3.Row) -> None:
        base = {"user": user_json(user), "clinic": dict(db.execute("SELECT * FROM clinics WHERE id=?", (user["clinic_id"],)).fetchone())}
        role = user["role"]
        if role == "admin":
            doctors = db.execute("SELECT * FROM doctors WHERE clinic_id=? ORDER BY name", (user["clinic_id"],)).fetchall()
            patients = db.execute("SELECT * FROM patients WHERE clinic_id=? ORDER BY name", (user["clinic_id"],)).fetchall()
            appointments = appointment_query(db, user["clinic_id"])
            today = now_local().date().isoformat()
            month = today[:7]
            base["dashboard"] = {
                "appointmentsToday": db.execute("SELECT COUNT(*) FROM appointments WHERE clinic_id=? AND substr(start_at,1,10)=? AND status!='Cancelled'", (user["clinic_id"], today)).fetchone()[0],
                "pending": db.execute("SELECT COUNT(*) FROM appointments WHERE clinic_id=? AND status='Pending'", (user["clinic_id"],)).fetchone()[0],
                "patientsMonth": db.execute("SELECT COUNT(*) FROM patients WHERE clinic_id=? AND substr(created_at,1,7)=?", (user["clinic_id"], month)).fetchone()[0],
                "newPatients": db.execute("SELECT COUNT(*) FROM patients WHERE clinic_id=? AND substr(created_at,1,7)=?", (user["clinic_id"], month)).fetchone()[0],
                "followupsDue": db.execute("SELECT COUNT(*) FROM appointments WHERE clinic_id=? AND start_at>=? AND start_at<=? AND lower(visit_type) LIKE '%follow%' AND status NOT IN ('Cancelled','Completed')",
                                           (user["clinic_id"], stamp(), stamp(now_local() + timedelta(days=7)))).fetchone()[0],
                "queuedReminders": db.execute("SELECT COUNT(*) FROM reminders r JOIN appointments a ON a.id=r.appointment_id WHERE a.clinic_id=? AND r.status='queued'", (user["clinic_id"],)).fetchone()[0],
            }
            base["doctors"] = [doctor_json(row) for row in doctors]
            base["patients"] = [patient_json(row) for row in patients]
            base["appointments"] = appointments
        elif role == "doctor":
            doctors = db.execute("SELECT * FROM doctors WHERE clinic_id=? ORDER BY name", (user["clinic_id"],)).fetchall()
            appointments = appointment_query(db, user["clinic_id"], "AND a.doctor_id=?", (user["doctor_id"],))
            base["doctors"] = [doctor_json(row) for row in doctors]
            base["patients"] = [patient_json(row) for row in db.execute("""SELECT DISTINCT p.* FROM patients p
                                      JOIN appointments a ON a.patient_id=p.id WHERE a.doctor_id=? ORDER BY p.name""", (user["doctor_id"],)).fetchall()]
            base["appointments"] = appointments
            today = now_local().date().isoformat()
            month = today[:7]
            patients_this_month = len({a["patientId"] for a in appointments if a["startAt"].startswith(month)})
            base["dashboard"] = {"appointmentsToday": sum(1 for a in appointments if a["startAt"].startswith(today) and a["status"] != "Cancelled"),
                                  "pending": sum(1 for a in appointments if a["status"] == "Pending"), "patientsMonth": patients_this_month,
                                  "newPatients": 0, "followupsDue": sum(1 for a in appointments if a["startAt"] >= stamp() and "follow" in a["type"].lower() and a["status"] not in ("Cancelled", "Completed")), "queuedReminders": 0}
        else:
            patients = db.execute("SELECT * FROM patients WHERE user_id=?", (user["id"],)).fetchall()
            base["patients"] = [patient_json(row) for row in patients]
            base["doctors"] = [{key: value for key, value in doctor_json(row).items() if key not in ("userId", "email", "phone")}
                               for row in db.execute("SELECT * FROM doctors WHERE clinic_id=? AND active=1 ORDER BY name", (user["clinic_id"],)).fetchall()]
            base["appointments"] = appointment_query(db, user["clinic_id"], "AND a.patient_id=?", (user["patient_id"],)) if user["patient_id"] else []
            base["dashboard"] = {"appointmentsToday": 0, "pending": 0, "patientsMonth": 0, "newPatients": 0, "followupsDue": 0, "queuedReminders": 0}
        self.send_json(200, base)

    def availability(self, db: sqlite3.Connection, user: sqlite3.Row, query: dict[str, list[str]]) -> None:
        try:
            doctor_id = int(query.get("doctorId", [""])[0])
            date_text = query.get("date", [""])[0]
            ignore_text = query.get("appointmentId", [""])[0]
            ignore_id = int(ignore_text) if ignore_text else None
        except ValueError:
            return self.fail(400, "Choose a doctor and date.")
        if user["role"] == "doctor" and doctor_id != user["doctor_id"]:
            return self.fail(403, "You can only view your own available slots.")
        doctor = db.execute("SELECT * FROM doctors WHERE id=? AND clinic_id=? AND active=1", (doctor_id, user["clinic_id"])).fetchone()
        if not doctor:
            return self.fail(404, "Doctor not found.")
        if ignore_id:
            appointment = db.execute("SELECT * FROM appointments WHERE id=? AND clinic_id=?", (ignore_id, user["clinic_id"])).fetchone()
            if not appointment or (user["role"] == "patient" and appointment["patient_id"] != user["patient_id"]) or (user["role"] == "doctor" and appointment["doctor_id"] != user["doctor_id"]):
                return self.fail(404, "Appointment not found.")
            if appointment["doctor_id"] != doctor_id:
                return self.fail(400, "The selected doctor does not match this appointment.")
        self.send_json(200, {"doctorId": doctor_id, "date": date_text, "slots": available_slots(db, doctor, date_text, ignore_id)})

    def serve_static(self, path: str) -> None:
        relative = "index.html" if path in ("/", "") else path.lstrip("/")
        if relative not in {"index.html", "app.js", "styles.css"}:
            return self.fail(404, "Not found.")
        target = (ROOT / relative).resolve()
        if ROOT not in target.parents and target != ROOT:
            return self.fail(404, "Not found.")
        if not target.is_file():
            return self.fail(404, "Not found.")
        content_type = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml"}.get(target.suffix, "application/octet-stream")
        raw = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-cache")
        self.security_headers()
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; img-src 'self' data:; object-src 'none'; base-uri 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self.read_json()
        except (ValueError, json.JSONDecodeError) as exc:
            return self.fail(400, str(exc) or "Invalid JSON.")
        if path == "/api/login":
            self.login(body)
            return
        if path == "/api/register":
            self.register(body)
            return
        if path == "/api/logout":
            self.logout()
            return
        user = self.require_user()
        if not user:
            return
        with connect() as db:
            if path == "/api/appointments":
                self.create_appointment(db, user, body)
                return
            if path == "/api/patients":
                self.create_patient(db, user, body)
                return
            if path == "/api/doctors":
                self.create_doctor(db, user, body)
                return
        self.fail(404, "Not found.")

    def login(self, body: dict[str, Any]) -> None:
        email = str(body.get("email", "")).strip().lower()
        password = str(body.get("password", ""))
        ip = self.client_address[0]
        recent = [when for when in LOGIN_FAILURES.get(ip, []) if time.time() - when < 900]
        if len(recent) >= 10:
            return self.fail(429, "Too many sign-in attempts. Try again in 15 minutes.")
        with connect() as db:
            row = db.execute("SELECT * FROM users WHERE email=? AND active=1", (email,)).fetchone()
        if not row or not verify_password(password, row["password_hash"]):
            LOGIN_FAILURES[ip] = recent + [time.time()]
            return self.fail(401, "Email or password is incorrect.")
        LOGIN_FAILURES.pop(ip, None)
        token = secrets.token_urlsafe(32)
        with SESSION_LOCK:
            SESSIONS[token] = (row["id"], time.time() + SESSION_SECONDS)
        secure = "; Secure" if os.environ.get("DAKTARI_COOKIE_SECURE") == "1" else ""
        cookie = f"daktari_session={token}; Path=/; Max-Age={SESSION_SECONDS}; HttpOnly; SameSite=Strict{secure}"
        self.send_json(200, {"user": user_json(row)}, {"Set-Cookie": cookie})

    def logout(self) -> None:
        cookie = SimpleCookie()
        cookie.load(self.headers.get("Cookie", ""))
        token = cookie.get("daktari_session").value if cookie.get("daktari_session") else ""
        with SESSION_LOCK:
            SESSIONS.pop(token, None)
        self.send_json(200, {"ok": True}, {"Set-Cookie": "daktari_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"})

    def register(self, body: dict[str, Any]) -> None:
        name = str(body.get("name", "")).strip()
        email = str(body.get("email", "")).strip().lower()
        phone = str(body.get("phone", "")).strip()
        password = str(body.get("password", ""))
        if len(name) < 2 or "@" not in email or len(phone) < 7 or len(password) < 10:
            return self.fail(400, "Enter your name, a valid email and phone number, and a password of at least 10 characters.")
        token = secrets.token_urlsafe(32)
        try:
            with connect() as db:
                clinic_id = db.execute("SELECT id FROM clinics ORDER BY id LIMIT 1").fetchone()[0]
                patient = db.execute("SELECT * FROM patients WHERE email=?", (email,)).fetchone()
                if patient and patient["user_id"]:
                    return self.fail(409, "An account already exists for this email.")
                user_id = db.execute("INSERT INTO users(clinic_id,role,name,email,phone,password_hash,patient_id,created_at) VALUES(?,?,?,?,?,?,?,?)",
                                     (clinic_id, "patient", name, email, phone, hash_password(password), patient["id"] if patient else None, stamp())).lastrowid
                if patient:
                    db.execute("UPDATE patients SET user_id=?,name=?,phone=? WHERE id=?", (user_id, name, phone, patient["id"]))
                else:
                    patient_id = db.execute("INSERT INTO patients(clinic_id,user_id,name,email,phone,created_at) VALUES(?,?,?,?,?,?)",
                                            (clinic_id, user_id, name, email, phone, stamp())).lastrowid
                    db.execute("UPDATE users SET patient_id=? WHERE id=?", (patient_id, user_id))
                row = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        except sqlite3.IntegrityError:
            return self.fail(409, "An account already exists for this email.")
        with SESSION_LOCK:
            SESSIONS[token] = (row["id"], time.time() + SESSION_SECONDS)
        secure = "; Secure" if os.environ.get("DAKTARI_COOKIE_SECURE") == "1" else ""
        cookie = f"daktari_session={token}; Path=/; Max-Age={SESSION_SECONDS}; HttpOnly; SameSite=Strict{secure}"
        self.send_json(201, {"user": user_json(row)}, {"Set-Cookie": cookie})

    def create_appointment(self, db: sqlite3.Connection, user: sqlite3.Row, body: dict[str, Any]) -> None:
        patient_id = user["patient_id"] if user["role"] == "patient" else body.get("patientId")
        doctor_id = user["doctor_id"] if user["role"] == "doctor" else body.get("doctorId")
        start_at = str(body.get("startAt", ""))
        visit_type = str(body.get("type", "General consultation")).strip()[:100]
        notes = str(body.get("notes", "")).strip()[:2000]
        if not patient_id or not doctor_id or not visit_type:
            return self.fail(400, "Choose a patient, doctor, visit type, and time.")
        patient = db.execute("SELECT * FROM patients WHERE id=? AND clinic_id=?", (patient_id, user["clinic_id"])).fetchone()
        doctor = db.execute("SELECT * FROM doctors WHERE id=? AND clinic_id=? AND active=1", (doctor_id, user["clinic_id"])).fetchone()
        if not patient or not doctor:
            return self.fail(404, "Patient or doctor was not found.")
        if user["role"] == "doctor" and not db.execute("SELECT 1 FROM appointments WHERE patient_id=? AND doctor_id=? LIMIT 1", (patient_id, doctor_id)).fetchone():
            return self.fail(403, "Ask the clinic administrator to register and assign this patient first.")
        error = doctor_availability(db, doctor, start_at)
        if error:
            return self.fail(409, error)
        status = "Pending" if user["role"] == "patient" else "Confirmed"
        appointment_id = db.execute("INSERT INTO appointments(clinic_id,patient_id,doctor_id,booked_by,start_at,visit_type,status,notes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                    (user["clinic_id"], patient_id, doctor_id, user["id"], start_at, visit_type, status, notes, stamp(), stamp())).lastrowid
        enqueue_reminders(db, appointment_id, patient, start_at)
        row = appointment_query(db, user["clinic_id"], "AND a.id=?", (appointment_id,))[0]
        self.send_json(201, {"appointment": row})

    def create_patient(self, db: sqlite3.Connection, user: sqlite3.Row, body: dict[str, Any]) -> None:
        if user["role"] != "admin":
            return self.fail(403, "Clinic administrators only.")
        name = str(body.get("name", "")).strip()
        email = str(body.get("email", "")).strip().lower()
        phone = str(body.get("phone", "")).strip()
        if len(name) < 2 or "@" not in email or len(phone) < 7:
            return self.fail(400, "Enter a name, valid email, and phone number.")
        try:
            patient_id = db.execute("INSERT INTO patients(clinic_id,name,email,phone,created_at) VALUES(?,?,?,?,?)",
                                    (user["clinic_id"], name, email, phone, stamp())).lastrowid
        except sqlite3.IntegrityError:
            return self.fail(409, "A patient record already uses that email.")
        row = db.execute("SELECT * FROM patients WHERE id=?", (patient_id,)).fetchone()
        self.send_json(201, {"patient": patient_json(row)})

    def create_doctor(self, db: sqlite3.Connection, user: sqlite3.Row, body: dict[str, Any]) -> None:
        if user["role"] != "admin":
            return self.fail(403, "Clinic administrators only.")
        name, email = str(body.get("name", "")).strip(), str(body.get("email", "")).strip().lower()
        phone, specialty, password = str(body.get("phone", "")).strip(), str(body.get("specialty", "")).strip(), str(body.get("password", ""))
        if len(name) < 2 or "@" not in email or not specialty or len(password) < 10:
            return self.fail(400, "Enter the doctor’s name, email, specialty, and a password of at least 10 characters.")
        weekdays = body.get("weekdays", [0, 1, 2, 3, 4, 5])
        if not isinstance(weekdays, list) or any(day not in range(7) for day in weekdays):
            return self.fail(400, "Choose valid clinic days.")
        opens, closes = str(body.get("opensAt", "08:30")), str(body.get("closesAt", "17:00"))
        try:
            if datetime.strptime(opens, "%H:%M") >= datetime.strptime(closes, "%H:%M"):
                raise ValueError
        except ValueError:
            return self.fail(400, "Clinic closing time must be after opening time.")
        try:
            doctor_id = self.save_doctor(db, user, None, {"name": name, "email": email, "phone": phone, "specialty": specialty,
                                                          "password": password, "weekdays": weekdays, "opensAt": opens, "closesAt": closes})
        except sqlite3.IntegrityError:
            return self.fail(409, "A doctor account already uses that email.")
        self.send_json(201, {"doctor": doctor_json(db.execute("SELECT * FROM doctors WHERE id=?", (doctor_id,)).fetchone())})

    def save_doctor(self, db: sqlite3.Connection, user: sqlite3.Row, doctor_id: int | None, body: dict[str, Any]) -> int:
        weekdays = body.get("weekdays", [0, 1, 2, 3, 4, 5])
        opens_at, closes_at = str(body.get("opensAt", "08:30")), str(body.get("closesAt", "17:00"))
        if not isinstance(weekdays, list) or any(not isinstance(day, int) or day not in range(7) for day in weekdays):
            raise ValueError("Choose valid clinic days.")
        try:
            if datetime.strptime(opens_at, "%H:%M") >= datetime.strptime(closes_at, "%H:%M"):
                raise ValueError("Clinic closing time must be after opening time.")
        except ValueError as exc:
            if str(exc):
                raise
            raise ValueError("Enter valid clinic opening and closing times.") from exc
        fields = {"name": str(body.get("name", "")).strip(), "email": str(body.get("email", "")).strip().lower(),
                  "phone": str(body.get("phone", "")).strip(), "specialty": str(body.get("specialty", "")).strip(),
                  "weekdays": json.dumps(weekdays), "opens_at": opens_at, "closes_at": closes_at}
        if len(fields["name"]) < 2 or "@" not in fields["email"] or not fields["specialty"]:
            raise ValueError("Enter a doctor name, valid email, and specialty.")
        if doctor_id is None:
            user_id = db.execute("INSERT INTO users(clinic_id,role,name,email,phone,password_hash,created_at) VALUES(?,?,?,?,?,?,?)",
                                 (user["clinic_id"], "doctor", fields["name"], fields["email"], fields["phone"], hash_password(str(body["password"])), stamp())).lastrowid
            doctor_id = db.execute("INSERT INTO doctors(clinic_id,user_id,name,email,phone,specialty,weekdays,opens_at,closes_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                   (user["clinic_id"], user_id, fields["name"], fields["email"], fields["phone"], fields["specialty"], fields["weekdays"], fields["opens_at"], fields["closes_at"], stamp())).lastrowid
            db.execute("UPDATE users SET doctor_id=? WHERE id=?", (doctor_id, user_id))
        else:
            doctor = db.execute("SELECT * FROM doctors WHERE id=? AND clinic_id=?", (doctor_id, user["clinic_id"])).fetchone()
            if not doctor:
                raise LookupError("Doctor not found.")
            db.execute("UPDATE doctors SET name=?,email=?,phone=?,specialty=?,weekdays=?,opens_at=?,closes_at=? WHERE id=?",
                       (fields["name"], fields["email"], fields["phone"], fields["specialty"], fields["weekdays"], fields["opens_at"], fields["closes_at"], doctor_id))
            if doctor["user_id"]:
                db.execute("UPDATE users SET name=?,email=?,phone=? WHERE id=?", (fields["name"], fields["email"], fields["phone"], doctor["user_id"]))
        return doctor_id

    def do_PUT(self) -> None:
        self.update_route()

    def do_PATCH(self) -> None:
        self.update_route()

    def update_route(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self.read_json()
        except (ValueError, json.JSONDecodeError) as exc:
            return self.fail(400, str(exc) or "Invalid JSON.")
        user = self.require_user()
        if not user:
            return
        with connect() as db:
            if path.startswith("/api/patients/"):
                if user["role"] != "admin":
                    return self.fail(403, "Clinic administrators only.")
                try:
                    patient_id = int(path.rsplit("/", 1)[-1])
                except ValueError:
                    return self.fail(404, "Patient not found.")
                patient = db.execute("SELECT * FROM patients WHERE id=? AND clinic_id=?", (patient_id, user["clinic_id"])).fetchone()
                if not patient:
                    return self.fail(404, "Patient not found.")
                name = str(body.get("name", patient["name"])).strip()
                email = str(body.get("email", patient["email"])).strip().lower()
                phone = str(body.get("phone", patient["phone"])).strip()
                if len(name) < 2 or "@" not in email or len(phone) < 7:
                    return self.fail(400, "Enter a name, valid email, and phone number.")
                try:
                    db.execute("UPDATE patients SET name=?,email=?,phone=? WHERE id=?", (name, email, phone, patient_id))
                    if patient["user_id"]:
                        db.execute("UPDATE users SET name=?,email=?,phone=? WHERE id=?", (name, email, phone, patient["user_id"]))
                except sqlite3.IntegrityError:
                    return self.fail(409, "Another patient account already uses that email.")
                updated = db.execute("SELECT * FROM patients WHERE id=?", (patient_id,)).fetchone()
                return self.send_json(200, {"patient": patient_json(updated)})
            if path.startswith("/api/appointments/"):
                self.update_appointment(db, user, path.rsplit("/", 1)[-1], body)
                return
            if path.startswith("/api/doctors/"):
                if user["role"] not in ("admin", "doctor"):
                    return self.fail(403, "You do not have permission to edit doctor details.")
                try:
                    doctor_id = int(path.rsplit("/", 1)[-1])
                    if user["role"] == "doctor" and doctor_id != user["doctor_id"]:
                        return self.fail(403, "You can only edit your own profile.")
                    doctor = db.execute("SELECT * FROM doctors WHERE id=? AND clinic_id=?", (doctor_id, user["clinic_id"])).fetchone()
                    if not doctor:
                        return self.fail(404, "Doctor not found.")
                    merged = {"name": body.get("name", doctor["name"]), "email": body.get("email", doctor["email"]),
                              "phone": body.get("phone", doctor["phone"]), "specialty": body.get("specialty", doctor["specialty"]),
                              "weekdays": body.get("weekdays", json.loads(doctor["weekdays"])),
                              "opensAt": body.get("opensAt", doctor["opens_at"]), "closesAt": body.get("closesAt", doctor["closes_at"])}
                    self.save_doctor(db, user, doctor_id, merged)
                    return self.send_json(200, {"doctor": doctor_json(db.execute("SELECT * FROM doctors WHERE id=?", (doctor_id,)).fetchone())})
                except (ValueError, sqlite3.IntegrityError) as exc:
                    return self.fail(400, str(exc) or "Invalid doctor details.")
            if path == "/api/preferences":
                if user["role"] != "patient":
                    return self.fail(403, "Patient reminder preferences only.")
                sms = int(bool(body.get("smsEnabled", False)))
                email = int(bool(body.get("emailEnabled", False)))
                db.execute("UPDATE users SET sms_enabled=?,email_enabled=? WHERE id=?", (sms, email, user["id"]))
                updated = db.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
                if not sms:
                    db.execute("UPDATE reminders SET status='cancelled' WHERE user_id=? AND channel='sms' AND status='queued'", (user["id"],))
                if not email:
                    db.execute("UPDATE reminders SET status='cancelled' WHERE user_id=? AND channel='email' AND status='queued'", (user["id"],))
                upcoming = db.execute("SELECT id,start_at FROM appointments WHERE patient_id=? AND status='Confirmed' AND start_at>?", (user["patient_id"], stamp())).fetchall()
                for appointment in upcoming:
                    enqueue_reminders(db, appointment["id"], updated, appointment["start_at"])
                return self.send_json(200, {"user": user_json(updated)})
            if path == "/api/password":
                current = str(body.get("currentPassword", ""))
                new_password = str(body.get("newPassword", ""))
                row = db.execute("SELECT password_hash FROM users WHERE id=?", (user["id"],)).fetchone()
                if not row or not verify_password(current, row["password_hash"]):
                    return self.fail(401, "Current password is incorrect.")
                if len(new_password) < 10:
                    return self.fail(400, "New password must have at least 10 characters.")
                if current == new_password:
                    return self.fail(400, "Choose a password you have not used for this account.")
                db.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new_password), user["id"]))
                return self.send_json(200, {"ok": True})
        self.fail(404, "Not found.")

    def update_appointment(self, db: sqlite3.Connection, user: sqlite3.Row, id_text: str, body: dict[str, Any]) -> None:
        try:
            appointment_id = int(id_text)
        except ValueError:
            return self.fail(404, "Appointment not found.")
        appointment = db.execute("SELECT * FROM appointments WHERE id=? AND clinic_id=?", (appointment_id, user["clinic_id"])).fetchone()
        if not appointment:
            return self.fail(404, "Appointment not found.")
        if user["role"] == "patient" and appointment["patient_id"] != user["patient_id"]:
            return self.fail(403, "You can only manage your own appointments.")
        if user["role"] == "doctor" and appointment["doctor_id"] != user["doctor_id"]:
            return self.fail(403, "You can only manage your own schedule.")
        status = body.get("status")
        start_at = body.get("startAt")
        if user["role"] == "patient":
            if status and status != "Cancelled":
                return self.fail(403, "Patients can cancel or reschedule their appointments.")
            if appointment["start_at"] < stamp(now_local() + timedelta(hours=2)):
                return self.fail(409, "Appointments can be changed up to two hours before the visit.")
        elif status not in (None, "Pending", "Confirmed", "Completed", "Cancelled"):
            return self.fail(400, "Choose a valid appointment status.")
        if user["role"] != "patient" and status:
            transitions = {"Pending": {"Confirmed", "Cancelled"}, "Confirmed": {"Completed", "Cancelled"},
                           "Completed": set(), "Cancelled": set()}
            if status not in transitions.get(appointment["status"], set()):
                return self.fail(409, f"A {appointment['status'].lower()} appointment cannot be changed to {status.lower()}.")
            if status == "Completed" and appointment["start_at"] > stamp():
                return self.fail(409, "A future appointment cannot be marked completed.")
        if start_at and appointment["status"] in ("Completed", "Cancelled"):
            return self.fail(409, "Completed or cancelled visits cannot be rescheduled.")
        if status == "Cancelled":
            db.execute("UPDATE appointments SET status='Cancelled',updated_at=? WHERE id=?", (stamp(), appointment_id))
            db.execute("UPDATE reminders SET status='cancelled' WHERE appointment_id=? AND status='queued'", (appointment_id,))
        elif start_at:
            doctor = db.execute("SELECT * FROM doctors WHERE id=?", (appointment["doctor_id"],)).fetchone()
            error = doctor_availability(db, doctor, str(start_at), appointment_id)
            if error:
                return self.fail(409, error)
            db.execute("UPDATE appointments SET start_at=?,status='Pending',updated_at=? WHERE id=?", (start_at, stamp(), appointment_id))
            db.execute("UPDATE reminders SET status='cancelled' WHERE appointment_id=? AND status='queued'", (appointment_id,))
            patient = db.execute("SELECT u.* FROM patients p JOIN users u ON u.id=p.user_id WHERE p.id=?", (appointment["patient_id"],)).fetchone()
            if patient:
                enqueue_reminders(db, appointment_id, patient, str(start_at))
        elif status:
            db.execute("UPDATE appointments SET status=?,updated_at=? WHERE id=?", (status, stamp(), appointment_id))
            if status in ("Completed", "Cancelled"):
                db.execute("UPDATE reminders SET status='cancelled' WHERE appointment_id=? AND status='queued'", (appointment_id,))
            elif status == "Confirmed":
                recipient = db.execute("SELECT u.* FROM patients p JOIN users u ON u.id=p.user_id WHERE p.id=?", (appointment["patient_id"],)).fetchone()
                if recipient:
                    enqueue_reminders(db, appointment_id, recipient, appointment["start_at"])
        elif "notes" in body and user["role"] in ("admin", "doctor"):
            db.execute("UPDATE appointments SET notes=?,updated_at=? WHERE id=?", (str(body["notes"])[:2000], stamp(), appointment_id))
        else:
            return self.fail(400, "No supported appointment changes were provided.")
        row = appointment_query(db, user["clinic_id"], "AND a.id=?", (appointment_id,))[0]
        self.send_json(200, {"appointment": row})

    def do_DELETE(self) -> None:
        return self.fail(405, "Use appointment cancellation to update a booking.")


def main() -> None:
    initialize()
    threading.Thread(target=reminder_worker, daemon=True, name="daktari-reminders").start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Daktari is running at http://{HOST}:{PORT}", flush=True)
    print("Demo admin: admin@lakeview.test / Clinic123!", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
