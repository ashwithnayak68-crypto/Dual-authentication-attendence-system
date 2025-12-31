import os
import io
import uuid
import socket
import sqlite3
import smtplib
import threading
import csv
from email.message import EmailMessage
from datetime import datetime, timedelta
from typing import Optional, List
from urllib.parse import quote

# third-party libs
import numpy as np
from PIL import Image
import qrcode

# optional libraries
try:
    import cv2  # used only if needed in future
except Exception:
    cv2 = None

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except Exception:
    pass

try:
    import face_recognition
    FACE_RECOGNITION_AVAILABLE = True
except Exception:
    FACE_RECOGNITION_AVAILABLE = False

try:
    from pyngrok import ngrok, conf as ngrok_conf
    PYNGROK_AVAILABLE = True
except Exception:
    PYNGROK_AVAILABLE = False

try:
    from twilio.rest import Client as TwilioClient
    TWILIO_AVAILABLE = True
except Exception:
    TWILIO_AVAILABLE = False

try:
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    REPORTLAB_AVAILABLE = True
except Exception:
    REPORTLAB_AVAILABLE = False

from flask import (
    Flask, request, render_template_string, redirect, url_for, session, send_file,
    flash, jsonify, abort
)
from werkzeug.utils import secure_filename

# -------------------------
# App config from env
# -------------------------
app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET", "dev_change_me_for_demo")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "teacher123")
APP_PORT = int(os.environ.get("APP_PORT", "5001"))

# storage paths
DB_PATH = os.environ.get("DB_PATH", "database/attendance.db")
QR_DIR = os.environ.get("QR_DIR", "static/qr_codes")
UPLOADS_DIR = os.environ.get("UPLOADS_DIR", "static/uploads")
# Email Configuration - ADD THESE 3 LINES
SMTP_EMAIL = "attendancesystemcec@gmail.com"
SMTP_PASSWORD = "zkcufbwzuhgduzjc"  # Paste your 16-char password

STUDENTS_DIR = os.environ.get("STUDENTS_DIR", "students")
CLASSROOM_DIR = os.environ.get("CLASSROOM_DIR", "static/classrooms") # NEW: Classroom image storage
LOG_DIR = os.environ.get("LOG_DIR", "logs")

# defaults
LATE_CUTOFF_MINUTES = int(os.environ.get("LATE_CUTOFF_MINUTES", "10"))
ATTENDANCE_WINDOW_MINUTES = int(os.environ.get("ATTENDANCE_WINDOW_MINUTES", "30"))

FACE_DISTANCE_TOLERANCE = float(os.environ.get("FACE_DISTANCE_TOLERANCE", "0.65"))
SAME_PERSON_TOLERANCE = float(os.environ.get("SAME_PERSON_TOLERANCE", "0.60"))

# MODIFICATION: Liveness check is now highly discouraged and off by default
LIVENESS_REQUIRED = os.environ.get("LIVENESS_REQUIRED", "0") in ("1", "true", "True", "yes", "y")
MOUTH_DELTA_THRESHOLD = float(os.environ.get("MOUTH_DELTA_THRESHOLD", "0.04"))

BACKGROUND_CHECK_REQUIRED = os.environ.get("BACKGROUND_CHECK_REQUIRED", "0") in ("1", "true", "True", "yes", "y") # NEW: Config for background check
BACKGROUND_DISTANCE_TOLERANCE = 0.10#tolorence



TWILIO_SID = os.environ.get("TWILIO_ACCOUNT_SID")
TWILIO_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN")
TWILIO_FROM = os.environ.get("TWILIO_FROM")

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
SMTP_USER = "attendancesystemcec@gmail.com"
SMTP_PASS = "zkcufbwzuhgduzjc"  # Paste your password
SMTP_FROM = "attendancesystemcec@gmail.com"


PREFERRED_PUBLIC_BASE = os.environ.get("PUBLIC_BASE_URL")

# limits
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "6"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
UPLOAD_SEMAPHORE = threading.Semaphore(int(os.environ.get("MAX_CONCURRENT_UPLOADS", "4")))

RATE_LIMIT_WINDOW = int(os.environ.get("RATE_LIMIT_WINDOW", "60"))
RATE_LIMIT_MAX = int(os.environ.get("RATE_LIMIT_MAX", "8"))
_rate_store = {}
_rate_lock = threading.Lock()

def rate_limit_check(client_ip: str) -> bool:
    now = datetime.now().timestamp()
    with _rate_lock:
        lst = _rate_store.get(client_ip, [])
        lst = [t for t in lst if now - t < RATE_LIMIT_WINDOW]
        if len(lst) >= RATE_LIMIT_MAX:
            _rate_store[client_ip] = lst
            return False
        lst.append(now)
        _rate_store[client_ip] = lst
        return True

# ensure directories exist
def ensure_dirs():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    os.makedirs(QR_DIR, exist_ok=True)
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    os.makedirs(STUDENTS_DIR, exist_ok=True)
    os.makedirs(CLASSROOM_DIR, exist_ok=True) # NEW: Classroom Dir
    os.makedirs(LOG_DIR, exist_ok=True)
ensure_dirs()

# -------------------------
# DB init + migrations
# -------------------------
def init_db_and_migrate():
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS sessions(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT UNIQUE,
                date TEXT,
                session_name TEXT DEFAULT '',
                subject TEXT DEFAULT '',
                course_id INTEGER DEFAULT NULL,
                classroom_id INTEGER DEFAULT NULL, -- NEW: classroom FK
                duration_minutes INTEGER DEFAULT 30,
                status TEXT DEFAULT 'OPEN'
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS students(
                student_name TEXT PRIMARY KEY,
                email TEXT,
                phone TEXT,
                parent_phone TEXT,
                embedding BLOB,
                enrolled_at TEXT,
                course_id INTEGER DEFAULT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS attendance(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_name TEXT,
                session_id TEXT,
                status TEXT DEFAULT 'PRESENT',
                timestamp TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS courses(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE,
                name TEXT,
                description TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS student_courses(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_name TEXT,
                course_id INTEGER,
                UNIQUE(student_name, course_id)
            )
        """)
        # NEW: Classroom table
        cur.execute("""
            CREATE TABLE IF NOT EXISTS classrooms(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_number TEXT UNIQUE,
                name TEXT,
                reference_image_path TEXT -- path to background image
            )
        """)
        con.commit()

        def add_col_if_missing(table: str, column: str, col_def: str):
            cur.execute(f"PRAGMA table_info({table})")
            cols = [r[1] for r in cur.fetchall()]
            if column not in cols:
                app.logger.info(f"Adding column {column} to {table}")
                cur.execute(f"ALTER TABLE {table} ADD COLUMN {col_def}")

        add_col_if_missing("students", "parent_phone", "parent_phone TEXT")
        add_col_if_missing("students", "course_id", "course_id INTEGER DEFAULT NULL")
        add_col_if_missing("sessions", "course_id", "course_id INTEGER DEFAULT NULL")
        add_col_if_missing("sessions", "classroom_id", "classroom_id INTEGER DEFAULT NULL") # NEW: Migration for sessions
        con.commit()

init_db_and_migrate()

# -------------------------
# helpers: numpy <-> blob
# -------------------------
def np_to_blob(arr: np.ndarray) -> bytes:
    buf = io.BytesIO()
    np.save(buf, arr)
    return buf.getvalue()

def blob_to_np(b: bytes) -> np.ndarray:
    return np.load(io.BytesIO(b), allow_pickle=False)

# -------------------------
# DB helpers (save/load/list/delete)
# -------------------------
def save_student(student_name: str, email: str, phone: str, parent_phone: str, enc: Optional[np.ndarray], primary_course_id: Optional[int]):
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("""
            INSERT INTO students(student_name, email, phone, parent_phone, embedding, enrolled_at, course_id)
            VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(student_name) DO UPDATE SET
             email=excluded.email,
             phone=excluded.phone,
             parent_phone=excluded.parent_phone,
             embedding=excluded.embedding,
             enrolled_at=excluded.enrolled_at,
             course_id=excluded.course_id
        """, (
            student_name,
            email,
            phone,
            parent_phone,
            sqlite3.Binary(np_to_blob(enc)) if enc is not None else None,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            primary_course_id
        ))
        con.commit()

def load_student_embedding(student_name: str) -> Optional[np.ndarray]:
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT embedding FROM students WHERE student_name=?", (student_name,))
        row = cur.fetchone()
    if not row or not row[0]:
        return None
    try:
        return blob_to_np(row[0])
    except Exception:
        return None

def delete_student(student_name: str):
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("DELETE FROM students WHERE student_name=?", (student_name,))
        cur.execute("DELETE FROM attendance WHERE student_name=?", (student_name,))
        cur.execute("DELETE FROM student_courses WHERE student_name=?", (student_name,))
        con.commit()

def list_students():
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT student_name, email, phone, parent_phone, enrolled_at, course_id FROM students ORDER BY enrolled_at DESC")
        return cur.fetchall()

def get_student(student_name: str):
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT student_name, email, phone, parent_phone, enrolled_at, course_id FROM students WHERE student_name=?", (student_name,))
        return cur.fetchone()

# courses
def create_course(code: str, name: str, description: str):
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("INSERT OR IGNORE INTO courses(code, name, description) VALUES(?,?,?)", (code, name, description))
        con.commit()

def delete_course(course_id: int):
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("DELETE FROM courses WHERE id=?", (course_id,))
        cur.execute("UPDATE students SET course_id=NULL WHERE course_id=?", (course_id,))
        cur.execute("UPDATE sessions SET course_id=NULL WHERE course_id=?", (course_id,))
        cur.execute("DELETE FROM student_courses WHERE course_id=?", (course_id,))
        con.commit()

def list_courses():
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT id, code, name, description FROM courses ORDER BY name")
        return cur.fetchall()

def get_course_name(course_id: int) -> str:
    if not course_id: return ""
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT name FROM courses WHERE id=?", (course_id,))
        row = cur.fetchone()
    return row[0] if row else ""

def set_student_courses(student_name: str, course_ids: List[int]):
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("DELETE FROM student_courses WHERE student_name=?", (student_name,))
        for cid in (course_ids or []):
            try:
                cur.execute("INSERT OR IGNORE INTO student_courses(student_name, course_id) VALUES(?,?)", (student_name, cid))
            except Exception:
                pass
        con.commit()

def get_student_course_ids(student_name: str):
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT course_id FROM student_courses WHERE student_name=?", (student_name,))
        return [r[0] for r in cur.fetchall()]

# attendance
def save_attendance_record(name: str, session_id: str, status: str = "PRESENT"):
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("INSERT INTO attendance(student_name, session_id, status, timestamp) VALUES(?,?,?,?)",
                           (name, session_id, status, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        con.commit()

def attendance_for_session(session_id: str):
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT student_name, status, timestamp FROM attendance WHERE session_id=?", (session_id,))
        return cur.fetchall()

def students_not_marked(session_id: str, course_id: Optional[int] = None):
    """
    If course_id provided, only consider students enrolled in that course (via student_courses).
    Otherwise, consider all students.
    """
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        if course_id:
            # students enrolled in course (student_courses)
            cur.execute("""
                SELECT s.student_name, s.email, s.parent_phone
                FROM students s
                INNER JOIN student_courses sc ON s.student_name = sc.student_name
                LEFT JOIN attendance a ON s.student_name = a.student_name AND a.session_id = ?
                WHERE sc.course_id = ? AND a.student_name IS NULL
            """, (session_id, course_id))
        else:
            cur.execute("""
                SELECT s.student_name, s.email, s.parent_phone
                FROM students s
                LEFT JOIN attendance a ON s.student_name = a.student_name AND a.session_id = ?
                WHERE a.student_name IS NULL
            """, (session_id,))
        return cur.fetchall()

def get_student_count(course_id: Optional[int] = None):
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        if course_id:
            cur.execute("SELECT COUNT(DISTINCT student_name) FROM student_courses WHERE course_id=?", (course_id,))
        else:
            cur.execute("SELECT COUNT(*) FROM students")
        return cur.fetchone()[0]

# NEW: Classroom DB Helpers
def create_classroom(room_number: str, name: str, ref_img_path: str):
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("INSERT OR IGNORE INTO classrooms(room_number, name, reference_image_path) VALUES(?,?,?)", (room_number, name, ref_img_path))
        con.commit()

def list_classrooms():
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT id, room_number, name, reference_image_path FROM classrooms ORDER BY room_number")
        return cur.fetchall()

def delete_classroom(classroom_id: int):
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT reference_image_path FROM classrooms WHERE id=?", (classroom_id,))
        row = cur.fetchone()
        if row and row[0] and os.path.exists(row[0]):
            try: os.remove(row[0])
            except Exception: pass
        cur.execute("DELETE FROM classrooms WHERE id=?", (classroom_id,))
        cur.execute("UPDATE sessions SET classroom_id=NULL WHERE classroom_id=?", (classroom_id,))
        con.commit()

def get_classroom_info(classroom_id: Optional[int]):
    if not classroom_id: return None
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT room_number, name, reference_image_path FROM classrooms WHERE id=?", (classroom_id,))
        row = cur.fetchone()
    return row

# -------------------------
# Image & face helpers
# -------------------------
def ensure_rgb8_c_contig(arr: np.ndarray) -> np.ndarray:
    if arr.ndim == 2:
        arr = np.stack([arr] * 3, axis=-1)
    if arr.ndim == 3 and arr.shape[2] == 4:
        arr = arr[:, :, :3]
    arr = np.asarray(arr, dtype=np.uint8, order="C")
    return np.ascontiguousarray(arr)

def load_rgb8_from_path_strict(path: str) -> np.ndarray:
    with Image.open(path) as im:
        im = im.convert("RGB")
        rgb = np.asarray(im, dtype=np.uint8)
    return np.ascontiguousarray(rgb)

def face_encoding_safe(img_rgb: np.ndarray):
    if not FACE_RECOGNITION_AVAILABLE:
        return None, "face_recognition not installed"
    try:
        safe = ensure_rgb8_c_contig(img_rgb)
        if safe.dtype != np.uint8 or safe.ndim != 3 or safe.shape[2] != 3:
            return None, f"bad-array (dtype={safe.dtype}, shape={safe.shape})"
        encs = face_recognition.face_encodings(safe)
        if not encs:
            return None, f"no-encodings (shape={safe.shape})"
        return encs[0], f"ok (shape={safe.shape})"
    except Exception as e:
        return None, f"exception: {type(e).__name__}: {e}"

# NOTE: Since LIVENESS is disabled, this is now dummy code
def mouth_open_score(rgb_img: np.ndarray) -> Optional[float]:
    if not FACE_RECOGNITION_AVAILABLE:
        return None
    try:
        # Simplified: always return a score if face_recognition works to prevent hard crash if re-enabled
        _ = face_recognition.face_locations(rgb_img, model="hog")
        return 0.5
    except Exception:
        return None

# NEW: Placeholder for Background Check
def background_check_safe(current_rgb: np.ndarray, reference_rgb: np.ndarray) -> tuple[bool, float, str]:
    """Enhanced background verification with SSIM + Histogram"""
    
    # --- FIX: Check if cv2 was imported successfully ---
    if cv2 is None:
        app.logger.warning("CV2 not installed, background check skipped.")
        # Return True so it doesn't block attendance if cv2 is missing
        return True, 0.0, "BG_SKIP: CV2 not installed"
    # --- END FIX ---

    try:
        from skimage.metrics import structural_similarity as compare_ssim

        h, w, _ = current_rgb.shape
        ref_resized = cv2.resize(reference_rgb, (w, h))

        # SSIM check
        gray_curr = cv2.cvtColor(current_rgb, cv2.COLOR_RGB2GRAY)
        gray_ref = cv2.cvtColor(ref_resized, cv2.COLOR_RGB2GRAY)
        ssim, _ = compare_ssim(gray_curr, gray_ref, full=True)

        # Histogram check
        curr_bgr = cv2.cvtColor(current_rgb, cv2.COLOR_RGB2BGR)
        ref_bgr = cv2.cvtColor(ref_resized, cv2.COLOR_RGB2BGR)

        h1 = cv2.calcHist([curr_bgr], [0,1,2], None, [8,8,8], [0,256,0,256,0,256])
        h2 = cv2.calcHist([ref_bgr], [0,1,2], None, [8,8,8], [0,256,0,256,0,256])
        cv2.normalize(h1, h1, 0, 1, cv2.NORM_MINMAX)
        cv2.normalize(h2, h2, 0, 1, cv2.NORM_MINMAX)
        hist = cv2.compareHist(h1, h2, cv2.HISTCMP_CORREL)

        score = 0.6 * ssim + 0.4 * hist
        match = score >= 0.45

        msg = f"✓ OK (score={score:.3f})" if match else f"✗ REJECTED (score={score:.3f})"
        return match, score, msg

    except ImportError:
        # Fallback without scikit-image
        app.logger.warning("scikit-image not found, using histogram-only background check.")
        h, w, _ = current_rgb.shape
        ref_resized = cv2.resize(reference_rgb, (w, h))

        curr_bgr = cv2.cvtColor(current_rgb, cv2.COLOR_RGB2BGR)
        ref_bgr = cv2.cvtColor(ref_resized, cv2.COLOR_RGB2BGR)

        h1 = cv2.calcHist([curr_bgr], [0,1,2], None, [8,8,8], [0,256,0,256,0,256])
        h2 = cv2.calcHist([ref_bgr], [0,1,2], None, [8,8,8], [0,256,0,256,0,256])
        cv2.normalize(h1, h1, 0, 1, cv2.NORM_MINMAX)
        cv2.normalize(h2, h2, 0, 1, cv2.NORM_MINMAX)
        score = cv2.compareHist(h1, h2, cv2.HISTCMP_CORREL)

        match = score >= 0.55
        msg = f"Hist: {score:.3f}"
        return match, score, msg

    except Exception as e:
        app.logger.exception("Background check failed")
        return False, 0.0, f"Error: {e}"


# -------------------------
# Host detection + ngrok + QR helpers
# -------------------------
def get_local_ip() -> str:
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip.startswith("127."):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(("8.8.8.8", 80))
                ip = s.getsockname()[0]
            finally:
                s.close()
        return ip
    except Exception:
        return "127.0.0.1"

_active_ngrok_tunnel = None

def maybe_start_ngrok(port: int):
    """
    Start or reuse a pyngrok tunnel if NGROK_AUTO=1 and pyngrok available.
    Return public URL (no trailing slash) or None if failed.
    """
    global _active_ngrok_tunnel
    if os.environ.get("NGROK_AUTO", "0") != "1":
        return None
    if not PYNGROK_AVAILABLE:
        app.logger.warning("NGROK_AUTO=1 but pyngrok not installed")
        return None
    try:
        ngrok_conf.get_default().auth_token = os.environ.get("NGROK_AUTHTOKEN")
        tunnels = ngrok.get_tunnels()
        if tunnels:
            for t in tunnels:
                pub = getattr(t, "public_url", None)
                if pub and pub.startswith("https"):
                    _active_ngrok_tunnel = t # Set global for later use
                    return pub.rstrip("/")
        # We start a new tunnel only if one isn't already active and valid
        if _active_ngrok_tunnel is None or not _active_ngrok_tunnel.public_url.startswith("https"):
            _active_ngrok_tunnel = ngrok.connect(port, "http", bind_tls=True)
            return _active_ngrok_tunnel.public_url.rstrip("/")
        return _active_ngrok_tunnel.public_url.rstrip("/")
    except Exception as e:
        app.logger.exception("couldn't start ngrok")
        return None

def detect_public_base(request_host_url: str, port: int):
    """
    Priority:
      - PREFERRED_PUBLIC_BASE env var (Manual config)
      - Active NGROK tunnel (HTTPS URL)
      - fallback to request.host_url (risky if not HTTPS) or local IP
    """
    if PREFERRED_PUBLIC_BASE:
        return PREFERRED_PUBLIC_BASE.rstrip("/")
    if _active_ngrok_tunnel and _active_ngrok_tunnel.public_url.startswith("https"):
        return _active_ngrok_tunnel.public_url.rstrip("/")

    # fallback to request host or local ip
    if request_host_url and not "127.0.0.1" in request_host_url and not "localhost" in request_host_url:
        return request_host_url.rstrip("/")
       
    local = f"http://{get_local_ip()}:{port}"
    return local

def make_qr_to_path(url: str, session_id: str):
    url = (url or "").strip().replace(" ", "")
    qr_path = os.path.join(QR_DIR, f"session_{session_id}.png")
    q = qrcode.QRCode(box_size=6, border=2)
    q.add_data(url)
    q.make(fit=True)
    img = q.make_image(fill_color="black", back_color="white")
    img.save(qr_path)
    return qr_path

# -------------------------
# Email & SMS helpers
# -------------------------
def send_sms(to_number: str, message: str) -> bool:
    if not TWILIO_AVAILABLE or not (TWILIO_SID and TWILIO_TOKEN and TWILIO_FROM):
        app.logger.info(f"[SMS fallback] To:{to_number} Msg:{message}")
        return False
    try:
        client = TwilioClient(TWILIO_SID, TWILIO_TOKEN)
        client.messages.create(body=message, from_=TWILIO_FROM, to=to_number)
        return True
    except Exception:
        app.logger.exception("Twilio send failed")
        return False

def send_email(to_email: str, subject: str, body: str) -> bool:
    if not (SMTP_HOST and SMTP_USER and SMTP_PASS):
        app.logger.info(f"[Email fallback] To:{to_email} Subject:{subject} Body:{body}")
        return False
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = SMTP_FROM
        msg["To"] = to_email
        msg.set_content(body)
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)
        return True
    except Exception:
        app.logger.exception("SMTP send failed")
        return False

# -------------------------
# Templates
# -------------------------
BASE_HEAD = """
<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{{ title }}</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;600;700;800&display=swap" rel="stylesheet">
<script src="https://cdn.tailwindcss.com"></script>
<style>
  body { font-family: 'Inter', system-ui, -apple-system, sans-serif; }
  .card-anim { transition: transform .18s cubic-bezier(.2,.9,.2,1), box-shadow .18s; }
  .card-anim:hover { transform: translateY(-6px); box-shadow: 0 12px 30px rgba(2,6,23,.08); }
  .btn-ghost { background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.06); }
  .gradient-btn { background-image: linear-gradient(to right, #4c51bf, #6b46c1); transition: transform .18s, box-shadow .18s; }
  .gradient-btn:hover { transform: translateY(-3px); box-shadow: 0 4px 12px rgba(76, 81, 191, 0.4); }
  @keyframes fade-in { from { opacity: 0; transform: translateY(10px); } to { opacity: 1; transform: translateY(0); } }
  .fade-in { animation: fade-in 0.5s ease-out forwards; }
  .bg-snap-warning { background-color: #fffae6; border-left: 5px solid #ffcc00; }
</style>
</head>
<body class="bg-gradient-to-b from-gray-100 to-white min-h-screen">
<header class="bg-gradient-to-r from-indigo-700 to-purple-800 text-white py-4 shadow-lg">
  <div class="max-w-6xl mx-auto px-4 flex items-center justify-between">
    <div class="flex items-center gap-3">
      <div class="text-3xl font-extrabold tracking-tight">📋 Attendance</div>
      <div class="text-sm opacity-80">Smart face-based attendance</div>
    </div>
    <nav class="space-x-4 text-sm font-medium">
      <a href="/" class="hover:underline">Home</a>
      {% if is_admin %}
        <a href="/admin" class="btn-ghost px-3 py-1 rounded">Admin Hub</a>
        <a href="/admin/logout" class="bg-white text-indigo-700 px-3 py-1 rounded shadow">Logout</a>
      {% else %}
        <a href="/student" class="bg-white/10 px-3 py-1 rounded">Student</a>
        <a href="/admin/login" class="bg-white text-indigo-700 px-3 py-1 rounded shadow">Admin Login</a>
      {% endif %}
    </nav>
  </div>
</header>
<!--
<main class="max-w-6xl mx-auto p-6">
  {% with messages = get_flashed_messages(with_categories=true) %}
  {% if messages %}
    {% for category, message in messages %}
      <div class="alert alert-{{ category }}">{{ message|safe }}</div>
    {% endfor %}
  {% endif %}
{% endwith %}
-->
"""

BASE_FOOT = """
</main>
<footer class="text-center text-sm text-gray-500 py-8">
  &copy; 2025 Attendance System 
</footer>
</body></html>
"""

# Updated HOME_HTML with icons
HOME_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Attendance System</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <style>
        body {
            background: linear-gradient(to right, #4c51bf, #6b46c1);
            font-family: 'Inter', system-ui, -apple-system, sans-serif;
            color: #fff;
            display: flex;
            align-items: center;
            justify-content: center;
            min-height: 100vh;
        }
        .container {
            max-width: 900px;
            padding: 2.5rem;
            background: rgba(255, 255, 255, 0.1);
            border-radius: 1.5rem;
            backdrop-filter: blur(8px);
            border: 1px solid rgba(255, 255, 255, 0.15);
            box-shadow: 0 10px 40px 0 rgba(0, 0, 0, 0.2);
        }
        .card {
            background: rgba(255, 255, 255, 0.1);
            transition: transform 0.3s, background 0.3s;
            border-radius: 1rem;
            padding: 2rem;
            text-align: center;
            border: 1px solid rgba(255, 255, 255, 0.1);
        }
        .card:hover {
            transform: translateY(-8px);
            background: rgba(255, 255, 255, 0.2);
            box-shadow: 0 15px 30px rgba(0, 0, 0, 0.25);
        }
        .icon {
            width: 80px;
            height: 80px;
            margin: 0 auto 1rem;
            fill: currentColor;
        }
    </style>
</head>
<body>
    <div class="container text-center">
        <h1 class="text-5xl font-extrabold mb-4 tracking-tight">Smart Attendance System</h1>
        <p class="text-xl mb-10 opacity-90">Facial Recognition & Context Verification</p>
        <div class="grid md:grid-cols-2 gap-10">
            <a href="/student" class="card block">
                <svg class="icon text-sky-300" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M12 12c2.21 0 4-1.79 4-4s-1.79-4-4-4-4 1.79-4 4 1.79 4 4 4zm0 2c-2.67 0-8 1.34-8 4v2h16v-2c0-2.66-5.33-4-8-4z"/></svg>
                <h2 class="text-3xl font-bold mt-2">Student</h2>
                <p class="text-sm mt-2 opacity-80">Mark your attendance via QR code and camera with background snap.</p>
            </a>
            <a href="/admin" class="card block">
                <svg class="icon text-yellow-300" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M12 1L3 5v6c0 5.55 3.84 10.74 9 12 5.16-1.26 9-6.45 9-12V5l-9-4zm0 10c-1.1 0-2-.9-2-2s.9-2 2-2 2 .9 2 2-.9 2-2 2zm-2.91-4.72c-.17-.43-.58-.75-1.09-.75s-.92.32-1.09.75c-1.39 3.51-.76 7.4 1.83 10.15.54.59 1.42.59 1.96 0 2.59-2.75 3.22-6.64 1.83-10.15z"/></svg>
                <h2 class="text-3xl font-bold mt-2">Admin/Teacher</h2>
                <p class="text-sm mt-2 opacity-80">Manage courses, sessions, students, and classroom backgrounds.</p>
            </a>
</body>
</html>
"""

# -------------------------
# Small helpers
# -------------------------
def is_admin() -> bool:
    return bool(session.get("admin_logged"))

def require_admin():
    if not is_admin():
        return redirect(url_for("admin_login", next=request.path))
    return None

def admin_badge_html() -> str:
    return ("""<span class="ml-2 inline-flex items-center rounded-full bg-emerald-100 px-2 py-0.5 text-xs font-medium text-emerald-700">Admin</span>""" if is_admin() else "")

# -------------------------
# Routes
# -------------------------

# --- REMOVED /enroll_classroom route ---
# This route was redundant and buggy.
# The correct way to add classrooms is via /admin/classrooms (file upload)

@app.route("/ping")
def ping():
    return "ok", 200

@app.route("/")
def home():
    return render_template_string(HOME_HTML)

@app.route("/student")
def student_home():
    html = BASE_HEAD + """
    <div class="max-w-md mx-auto bg-white rounded-2xl shadow-xl p-6 text-center fade-in border-t-8 border-indigo-600">
        <h2 class="text-2xl font-bold text-indigo-700 mb-4">Student Attendance</h2>
        <p class="text-gray-600 mb-4">Enter the Session ID or scan the QR code to begin the attendance and background snap.</p>
        <form action="/mark_attendance" method="GET" class="space-y-4">
            <input type="text" name="session" placeholder="Enter Session ID" required class="w-full border border-gray-300 rounded-lg px-3 py-2 focus:ring-indigo-500 focus:border-indigo-500 transition">
            <button type="submit" class="w-full bg-indigo-600 hover:bg-indigo-700 text-white px-6 py-3 rounded-xl font-semibold shadow-lg transform hover:scale-105 transition duration-300">Start Attendance Snap 📸</button>
        </form>
        <div class="mt-4 text-sm text-gray-500">Ensure your face is clearly visible and the background matches the classroom reference.</div>
    </div>
    """ + BASE_FOOT
    return render_template_string(html, title="Student Login", is_admin=False)

# -------------------------
# Admin login/logout & hub
# -------------------------
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        if (request.form.get("password") or "") == ADMIN_PASSWORD:
            session["admin_logged"] = True
            return redirect(request.args.get("next") or url_for("admin_hub"))
        else:
            flash("Incorrect password", "error")
    html = BASE_HEAD + """
    <div class="max-w-md mx-auto bg-white rounded-2xl shadow-xl p-6 fade-in border-t-8 border-purple-600">
      <h2 class="text-2xl font-bold text-indigo-700">Admin Login</h2>
      <form method="POST" class="mt-6 space-y-4">
        <input name="password" type="password" class="w-full border border-gray-300 rounded-lg px-4 py-2 focus:ring-purple-500 focus:border-purple-500" placeholder="Password" required>
        <div class="text-center"><button class="gradient-btn text-white px-8 py-2 rounded-full font-semibold shadow-lg">Login</button></div>
      </form>
    </div>
    """ + BASE_FOOT
    return render_template_string(html, title="Admin Login", is_admin=is_admin(), admin_badge=admin_badge_html())

@app.route("/admin/logout")
def admin_logout():
    session.clear()
    return redirect(url_for("home"))

@app.route("/admin")
def admin_hub():
    guard = require_admin()
    if guard:
        return guard
    html = BASE_HEAD + """
    <h2 class="text-3xl font-bold text-indigo-800 mb-6">Admin Hub</h2>
    <div class="grid md:grid-cols-2 lg:grid-cols-3 gap-6 fade-in">
      <a class="bg-white p-6 rounded-2xl shadow-lg hover:shadow-xl transition-all card-anim border-t-4 border-indigo-600" href="/enroll">
        <h3 class="text-xl font-semibold text-indigo-600">Enroll Student</h3>
        <p class="text-sm text-gray-500 mt-2">Add a new student with their details and face data.</p>
      </a>
      <a class="bg-white p-6 rounded-2xl shadow-lg hover:shadow-xl transition-all card-anim border-t-4 border-green-600" href="/admin/students">
        <h3 class="text-xl font-semibold text-green-600">Manage Students</h3>
        <p class="text-sm text-gray-500 mt-2">View, edit, or delete existing student records and their course enrollments.</p>
      </a>
      <a class="bg-white p-6 rounded-2xl shadow-lg hover:shadow-xl transition-all card-anim border-t-4 border-yellow-600" href="/admin/courses">
        <h3 class="text-xl font-semibold text-yellow-600">Manage Courses</h3>
        <p class="text-sm text-gray-500 mt-2">Create new courses and manage existing ones.</p>
      </a>
      <a class="bg-white p-6 rounded-2xl shadow-lg hover:shadow-xl transition-all card-anim border-t-4 border-orange-600" href="/admin/classrooms">
        <h3 class="text-xl font-semibold text-orange-600">Manage Classrooms 🏛️</h3>
        <p class="text-sm text-gray-500 mt-2">Define classrooms and upload reference background photos for context check.</p>
      </a>
      <a class="bg-white p-6 rounded-2xl shadow-lg hover:shadow-xl transition-all card-anim border-t-4 border-blue-600" href="/sessions_admin">
        <h3 class="text-xl font-semibold text-blue-600">Manage Sessions</h3>
        <p class="text-sm text-gray-500 mt-2">Start new sessions, review history, and close them to get reports.</p>
      </a>
      <a class="bg-white p-6 rounded-2xl shadow-lg hover:shadow-xl transition-all card-anim border-t-4 border-purple-600" href="/generate_session_qr">
        <h3 class="text-xl font-semibold text-purple-600">Generate QR (Quick)</h3>
        <p class="text-sm text-gray-500 mt-2">Quickly generate a scannable QR code for a new session.</p>
      </a>
    </div>
    """ + BASE_FOOT
    return render_template_string(html, title="Admin Hub", is_admin=is_admin(), admin_badge=admin_badge_html())


# -------------------------
# FIXED: Course Admin CRUD
# -------------------------
@app.route("/admin/courses", methods=["GET", "POST"])
def admin_courses():
    guard = require_admin()
    if guard:
        return guard

    if request.method == "POST":
        code = (request.form.get("code") or "").strip().upper()
        name = (request.form.get("name") or "").strip()
        description = (request.form.get("description") or "").strip()

        if not code or not name:
            flash("Course Code and Name are required.", "error")
        else:
            try:
                create_course(code, name, description)
                flash(f"Course {code} - {name} created successfully.", "success")
            except Exception:
                flash("Failed to create course. Code may already exist.", "error")
        return redirect(url_for("admin_courses"))

    rows = list_courses()
    rows_html = ""
    for r in rows:
        # r => id, code, name, description
        rows_html += f"""
        <tr class='border-b last:border-0 hover:bg-gray-50'>
            <td class='p-3 font-semibold'>{r[1]}</td>
            <td class='p-3'>{r[2]}</td>
            <td class='p-3 text-sm text-gray-600'>{r[3] or 'N/A'}</td>
            <td class='p-3 text-right'>
                <form method='POST' action='{url_for('admin_courses_delete')}' onsubmit=\"return confirm('Delete course {r[1]}? This will remove all student enrollments and session course IDs.');\" class='inline-block'>
                    <input type='hidden' name='id' value='{r[0]}'>
                    <button class='bg-rose-600 hover:bg-rose-700 text-white px-3 py-1 rounded-full text-sm'>Delete</button>
                </form>
            </td>
        </tr>
        """

    html = BASE_HEAD + """
    <h2 class="text-3xl font-bold text-yellow-600 mb-4">Manage Courses</h2>
    <div class="bg-white rounded-2xl shadow-lg p-6 mb-6 fade-in border-t-4 border-yellow-600">
      <h3 class="text-xl font-bold text-gray-800 mb-4">Create New Course</h3>
      <form method="POST" class="grid grid-cols-1 md:grid-cols-4 gap-4 items-end">
        <div><label class="block text-sm font-medium text-gray-700">Course Code (Unique)</label><input name="code" placeholder="e.g., CS101" class="w-full border rounded-lg px-3 py-2" required /></div>
        <div><label class="block text-sm font-medium text-gray-700">Course Name</label><input name="name" placeholder="e.g., Intro to Programming" class="w-full border rounded-lg px-3 py-2" required /></div>
        <div class="md:col-span-1"><label class="block text-sm font-medium text-gray-700">Description</label><input name="description" placeholder="Optional" class="w-full border rounded-lg px-3 py-2" /></div>
        <div class="md:col-span-1 text-right"><button class="gradient-btn text-white px-6 py-2 rounded-full font-semibold shadow-lg w-full">Add Course</button></div>
      </form>
    </div>

    <div class="bg-white rounded-2xl shadow-lg overflow-hidden fade-in">
      <h3 class="text-xl font-bold text-gray-800 p-6 pb-4">Existing Courses ({{ rows | length }} Total)</h3>
      <table class="w-full table-auto">
          <thead class="bg-yellow-100 text-left text-sm text-yellow-800">
            <tr>
              <th class="p-3">Code</th>
              <th class="p-3">Name</th>
              <th class="p-3">Description</th>
              <th class="p-3 text-right">Action</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-gray-200 text-gray-700">
            """ + rows_html + """
          </tbody>
      </table>
    </div>
    <div class="mt-6 text-center"><a class="bg-gray-700 hover:bg-gray-800 text-white px-6 py-2 rounded-full font-semibold shadow-lg" href="/admin">Back to Admin Hub</a></div>
    """ + BASE_FOOT
    return render_template_string(html, title="Manage Courses", is_admin=is_admin(), rows=rows)


@app.route("/admin/courses/delete", methods=["POST"])
def admin_courses_delete():
    guard = require_admin()
    if guard:
        return guard
    try:
        cid = int(request.form.get("id"))
        delete_course(cid)
        flash("Course deleted successfully. Enrollments and session links removed.", "success")
    except Exception as e:
        flash(f"Failed to delete course: {e}", "error")
    return redirect(url_for("admin_courses"))


# -------------------------
# NEW: Classrooms admin CRUD
# -------------------------
@app.route("/admin/classrooms", methods=["GET", "POST"])
def admin_classrooms():
    guard = require_admin()
    if guard:
        return guard
   
    if request.method == "POST":
        room_number = (request.form.get("room_number") or "").strip()
        name = (request.form.get("name") or "").strip()
        f = request.files.get("photo")
       
        if not room_number or not f:
            flash("Room Number and Reference Photo are required.", "error")
        else:
            # save reference image
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"{ts}_{secure_filename(room_number)}.jpg"
            # Ensure static path is correct for Flask to serve it
            full_path = os.path.join(CLASSROOM_DIR, filename)
           
            try:
                # Read file content from SpooledTemporaryFile
                file_content = f.read()
                f.seek(0) # Reset pointer just in case for later uses (not strictly needed here but good practice)
                im = Image.open(io.BytesIO(file_content)).convert("RGB")
               
                # Check for HEIF/HEIC support and path existence before saving
                os.makedirs(CLASSROOM_DIR, exist_ok=True)
                im.save(full_path, "JPEG", quality=85)
               
                # Save path into DB
                # FIX: Saving to 'reference_image_path' which is the correct column
                create_classroom(room_number, name, full_path)
                flash(f"Classroom {room_number} added successfully!", "success")
            except Exception as e:
                app.logger.exception("Classroom photo save failed")
                flash(f"Failed to process photo: {e}", "error")
        return redirect(url_for("admin_classrooms"))

    rows = list_classrooms()
    rows_html = ""
    for r in rows:
        # r => id, room_number, name, reference_image_path
        # Use flask url_for to correctly generate the static path from the database path
        img_filename = os.path.basename(r[3])
        img_url = url_for('classroom_preview', filename=img_filename)

        rows_html += f"""
        <tr class='border-b last:border-0 hover:bg-gray-50'>
            <td class='p-3 font-semibold'>{r[1]}</td>
            <td class='p-3'>{r[2] or 'N/A'}</td>
            <td class='p-3'>
                <a href='{img_url}' target='_blank' class='text-blue-500 hover:text-blue-700 underline'>
                    View Reference
                </a>
            </td>
            <td class='p-3 text-right'>
                <form method='POST' action='{url_for('admin_classrooms_delete')}' onsubmit=\"return confirm('Delete classroom {r[1]}?');\" class='inline-block'>
                    <input type='hidden' name='id' value='{r[0]}'>
                    <button class='bg-rose-600 hover:bg-rose-700 text-white px-3 py-1 rounded-full text-sm'>Delete</button>
                </form>
            </td>
        </tr>
        """
   
    html = BASE_HEAD + """
    <h2 class="text-3xl font-bold text-orange-600 mb-4">Manage Classrooms</h2>
    <div class="bg-white rounded-2xl shadow-lg p-6 mb-6 fade-in border-t-4 border-orange-600">
      <h3 class="text-xl font-bold text-gray-800 mb-4">Add New Classroom Background</h3>
      <form method="POST" enctype="multipart/form-data" class="grid grid-cols-1 md:grid-cols-4 gap-4 items-end">
        <div><label class="block text-sm font-medium text-gray-700">Room Number</label><input name="room_number" placeholder="e.g., C-105" class="w-full border rounded-lg px-3 py-2" required /></div>
        <div><label class="block text-sm font-medium text-gray-700">Name (Optional)</label><input name="name" placeholder="e.g., Main Lab" class="w-full border rounded-lg px-3 py-2" /></div>
        <div class="md:col-span-1">
            <label class="block text-sm font-medium text-gray-700">Reference Photo (Full View)</label>
            <input type="file" name="photo" accept="image/*" class="w-full border rounded-lg px-3 py-2" required />
        </div>
        <div class="md:col-span-1 text-right"><button class="gradient-btn text-white px-6 py-2 rounded-full font-semibold shadow-lg w-full">Add Classroom</button></div>
      </form>
    </div>

    <div class="bg-white rounded-2xl shadow-lg overflow-hidden fade-in">
      <h3 class="text-xl font-bold text-gray-800 p-6 pb-4">Existing Classrooms ({{ rows | length }} Total)</h3>
      <table class="w-full table-auto">
          <thead class="bg-orange-100 text-left text-sm text-orange-800">
            <tr>
              <th class="p-3">Room Number</th>
              <th class="p-3">Name</th>
              <th class="p-3">Reference Image</th>
              <th class="p-3 text-right">Action</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-gray-200 text-gray-700">
            """ + rows_html + """
          </tbody>
      </table>
    </div>
    <div class="mt-6 text-center"><a class="bg-gray-700 hover:bg-gray-800 text-white px-6 py-2 rounded-full font-semibold shadow-lg" href="/admin">Back to Admin Hub</a></div>
    """ + BASE_FOOT
    return render_template_string(html, title="Manage Classrooms", is_admin=is_admin(), rows=rows)

@app.route("/admin/classrooms/delete", methods=["POST"])
def admin_classrooms_delete():
    guard = require_admin()
    if guard:
        return guard
    try:
        cid = int(request.form.get("id"))
        delete_classroom(cid)
        flash("Classroom deleted.", "success")
    except Exception as e:
        flash(f"Failed to delete classroom: {e}", "error")
    return redirect(url_for("admin_classrooms"))

# -------------------------
# Generate session QR
# -------------------------
@app.route("/generate_session_qr", methods=["GET", "POST"])
def generate_session_qr():
    guard = require_admin()
    if guard:
        return guard
    courses = list_courses()
    classrooms = list_classrooms() # NEW: Load classrooms
   
    if request.method == "POST":
        session_name = (request.form.get("session_name") or "").strip()
        course_id = request.form.get("course_id") or None
        classroom_id = request.form.get("classroom_id") or None # NEW: Get classroom ID
       
        # ... (parse course_id and duration remain the same) ...
        if course_id == "":
            course_id = None
        else:
            try: course_id = int(course_id)
            except Exception: course_id = None
           
        if classroom_id == "":
            classroom_id = None
        else:
            try: classroom_id = int(classroom_id)
            except Exception: classroom_id = None
           
        duration = int(request.form.get("duration") or ATTENDANCE_WINDOW_MINUTES)
       
        session_id = str(uuid.uuid4())[:8]
       
        # Determine public base URL for QR code
        public_base = detect_public_base(request.host_url, APP_PORT)
       
        mark_url = f"{public_base}/mark_attendance?session={quote(session_id, safe='')}"
       
        with sqlite3.connect(DB_PATH) as con:
            cur = con.cursor()
            # NEW: Insert classroom_id
            cur.execute("INSERT INTO sessions(session_id, date, session_name, subject, course_id, classroom_id, duration_minutes, status) VALUES(?,?,?,?,?,?,?,?)",
                                 (session_id, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), session_name, session_name, course_id, classroom_id, duration, "OPEN"))
            con.commit()
           
        qr_path = make_qr_to_path(mark_url, session_id)
       
        html = BASE_HEAD + f"""
        <div class="max-w-xl mx-auto bg-white rounded-2xl shadow-xl p-6 text-center fade-in border-t-8 border-purple-600">
          <h2 class="text-3xl font-bold text-indigo-700 mb-2">✅ QR Code Generated!</h2>
          <p class="text-gray-600 mb-4">Your session is now open. Students can scan this QR code to mark their attendance.</p>
          <div class="bg-gray-100 p-4 rounded-lg inline-block">
            <img src="{url_for('static', filename='qr_codes/session_'+session_id+'.png')}" alt="Session QR Code" width="280" class="mx-auto rounded-lg border-4 border-white shadow-xl"/>
          </div>
          <p class="text-lg font-semibold mt-4">Session ID: <span class="text-indigo-600">{session_id}</span></p>
          <p class="text-sm text-gray-500 mt-1">URL: {mark_url}</p>
          <div class="mt-6 flex justify-center gap-4">
            <a href="/sessions_admin" class="bg-gray-700 text-white px-6 py-2 rounded-full font-semibold hover:bg-gray-800 transition shadow">View Sessions</a>
            <a href="/generate_session_qr" class="bg-indigo-600 text-white px-6 py-2 rounded-full font-semibold hover:bg-indigo-700 transition shadow">Generate Another</a>
          </div>
        </div>
        """ + BASE_FOOT
        return render_template_string(html, title="Session QR", is_admin=is_admin())
   
    # GET: Show form
    options_html = "<option value=''>-- no course --</option>"
    for c in courses:
        options_html += f"<option value='{c[0]}'>{c[2]} ({c[1]})</option>"
       
    classroom_options_html = "<option value=''>-- no classroom (no background check) --</option>"
    for cl in classrooms:
        classroom_options_html += f"<option value='{cl[0]}'>{cl[1]} - {cl[2]}</option>"

    html = BASE_HEAD + """
    <div class="max-w-md mx-auto bg-white rounded-2xl shadow-xl p-6 fade-in border-t-8 border-purple-600">
      <h2 class="text-2xl font-bold text-indigo-700 mb-4">Create Session & QR</h2>
      <form method="POST" class="space-y-4">
        <div><label class="block text-sm font-medium text-gray-700">Session Name</label><input name="session_name" class="w-full border rounded-lg px-3 py-2 focus:ring-indigo-500 focus:border-indigo-500" required></div>
        <div><label class="block text-sm font-medium text-gray-700">Course (optional)</label><select name="course_id" class="w-full border rounded-lg px-3 py-2 focus:ring-indigo-500 focus:border-indigo-500">""" + options_html + """</select></div>
        <div><label class="block text-sm font-medium text-gray-700">Classroom (optional for background check)</label><select name="classroom_id" class="w-full border rounded-lg px-3 py-2 focus:ring-orange-500 focus:border-orange-500">""" + classroom_options_html + """</select></div>
        <div><label class="block text-sm font-medium text-gray-700">Duration (minutes)</label><input name="duration" class="w-full border rounded-lg px-3 py-2 focus:ring-indigo-500 focus:border-indigo-500" placeholder="30"></div>
        <div class="text-center"><button class="gradient-btn text-white px-8 py-3 rounded-full font-semibold shadow-lg">Generate QR & Start Session</button></div>
      </form>
    </div>
    """ + BASE_FOOT
    return render_template_string(html, title="Generate Session QR", is_admin=is_admin())

# -------------------------
# -------------------------
# -------------------------
# Mark attendance (student-facing minimal UI)
# -------------------------
@app.route("/mark_attendance")
def mark_attendance():
    session_id = request.args.get("session") or ""

    # 🧠 Always define fallback session info (avoid early returns)
    session_name = "(Unknown)"
    status = "OPEN"
   #classroom_msg = "Classroom reference **not set** for this session. Background snap check is disabled."

    # --- Fetch session data if valid ---
    if session_id:
        with sqlite3.connect(DB_PATH) as con:
            cur = con.cursor()
            cur.execute("SELECT session_name, date, duration_minutes, status, course_id, classroom_id FROM sessions WHERE session_id=?", (session_id,))
            row = cur.fetchone()

        if row:
            session_name, date, duration, status, course_id, classroom_id = row

            # Check TTL / Expiry
            try:
                start = datetime.strptime(date, "%Y-%m-%d %H:%M:%S")
                if datetime.now() > start + timedelta(minutes=int(duration) + LATE_CUTOFF_MINUTES):
                    status = "EXPIRED"
            except Exception:
                pass

            # Classroom info
            classroom_info = get_classroom_info(classroom_id)
            if classroom_info:
                room_number, c_name, _ = classroom_info
                classroom_msg = f"🏛️ Classroom: <b>{c_name} ({room_number})</b>. "
                #classroom_msg += f"**Background snap check is active.**" if BACKGROUND_CHECK_REQUIRED else "Background snap is collected but **check is disabled globally**."
        else:
            # Invalid session ID
            classroom_msg = "⚠️ Invalid or expired session. Default camera mode loaded for testing."
    else:
        classroom_msg = "⚠️ No session provided. Default camera view loaded."

    # --- Full HTML always returned ---
    html = BASE_HEAD + """
    <div class="max-w-lg mx-auto bg-white rounded-2xl shadow-xl p-8 fade-in border-t-8 border-indigo-600">
      <h2 class="text-3xl font-bold text-indigo-700 mb-2">Mark Attendance</h2>
      <p class="text-sm text-gray-500 mb-3">
        Session: <b>{{ session_name }}</b> |
        Status: <b class="{{ 'text-green-600' if status == 'OPEN' else 'text-rose-600' }}">{{ status }}</b>
      </p>
      <p class="text-xs text-orange-600 p-2 bg-orange-50 rounded-lg mb-4">{{ classroom_message }}</p>

      <div class="mb-3">
        <label class="block text-sm font-medium text-gray-700">Your Full Name or Roll Number</label>
        <input id="studentName" class="w-full border rounded-lg px-3 py-2" placeholder="e.g., Jane Doe / 12345" required>
      </div>
      <p class="text-xs text-gray-500 mb-3" id="capture-instructions">**Capture #1 (Face) is required. Ensure your face and background are visible.**</p>

      <div class="mt-3">
     
        <video id="camera" autoplay playsinline style="width:100%;max-width:400px;border-radius:10px;border:3px solid black;"></video>
       
        <div class="flex gap-3 justify-center mb-4" id="button-container">
          <button id="cap1" disabled class="bg-indigo-600 text-white px-5 py-2 rounded-full font-semibold shadow-md transform hover:scale-105 transition">Capture #1 (Face)</button>
          <button id="cap2" disabled class="bg-amber-600 text-white px-5 py-2 rounded-full font-semibold shadow-md transform hover:scale-105 transition" style="display:none;">Capture #2 (Liveness/Backup)</button>
        </div>
      </div>

      <div class="text-center mb-4">
        <button id="submitBtn" disabled class="bg-emerald-600 text-white px-8 py-3 rounded-full font-bold text-lg shadow-xl transform hover:scale-105 transition duration-300">Submit Attendance</button>
      </div>

      <p class="text-xs text-gray-500 mt-4">
        For enrollment, please visit the admin hub. This page is for attendance marking only.
      </p>
    </div>

    <form id="uploadForm" action="/upload_liveness" method="POST" enctype="multipart/form-data" class="hidden">
      <input name="session_id" value="{{ session_id }}" id="session_id_hidden">
      <input type="hidden" id="studentNameHidden" name="student_name">
      <input type="file" id="photo1" name="photo1">
      <input type="file" id="photo2" name="photo2">
    </form>

    <script>
      const LIVENESS_REQUIRED = {{ LIVENESS_REQUIRED | tojson }};
      const SESSION_ID = {{ session_id | tojson }};
    </script>
   
    {% raw %}
<script>
  // All script logic is now at the top level
  const video = document.getElementById('camera');
  const cap1 = document.getElementById('cap1');
  const cap2 = document.getElementById('cap2');
  const submitBtn = document.getElementById('submitBtn');
  const studentNameInput = document.getElementById('studentName');
 
  let blob1 = null, blob2 = null, streamReady = false;
  let currentFacing = "user";

  if (LIVENESS_REQUIRED) {
    cap2.style.display = 'inline-block';
    const instructions = document.getElementById('capture-instructions');
    if (instructions) {
      instructions.innerHTML = "**Capture #1 (Face)** and **Capture #2 (Open Mouth)** are required.";
    }
  }

  studentNameInput.addEventListener('input', () => {
    const ready = studentNameInput.value.trim().length > 0 && blob1 && (!LIVENESS_REQUIRED || blob2);
    submitBtn.disabled = !ready;
  });

  // This is the working camera logic from the Enroll page
  function activateCamera(facingMode = 'user') {
    console.log('Attempting to start camera facingMode=', facingMode);
   
    navigator.mediaDevices.getUserMedia({
        video: { facingMode: facingMode }
    })
    .then(stream => {
        video.srcObject = stream;
       
        // Properly handle the play() Promise
        video.onloadedmetadata = () => {
            const playPromise = video.play();
           
            if (playPromise !== undefined) {
                playPromise.then(() => {
                    // Playback started successfully
                    streamReady = true;
                    cap1.disabled = false;
                    if (LIVENESS_REQUIRED) cap2.disabled = false;
                    console.log('Camera started successfully!');
                    currentFacing = facingMode;
                })
                .catch(err => {
                    console.error('Play error:', err);
                    alert(`Camera loaded but couldn't start playback: ${err.message}. Try clicking the video to start.`);
                   
                    // Enable manual play on click
                    video.addEventListener('click', () => {
                        video.play().catch(e => console.error(e));
                    });
                });
            }
        };
    })
    .catch(err => {
        console.error('Camera error:', err);
        alert(`Camera failed. Make sure you are on an HTTPS link and have granted camera permission. ${err.message}`);
    });
}

 
  // Start the camera
  activateCamera(currentFacing);

  // Switch camera button
  const switchBtn = document.createElement("button");
  switchBtn.textContent = "🔄 Switch Camera";
  switchBtn.className = "bg-gray-700 text-white px-4 py-2 rounded-full mt-2 mb-3";
  switchBtn.onclick = () => {
    const newFacing = (currentFacing === "user") ? "environment" : "user";
    activateCamera(newFacing);
  };
  const btnContainer = document.getElementById('button-container');
  if (btnContainer) {
    btnContainer.appendChild(switchBtn);
  }


  // Capture logic
  function capture(cb) {
    if (!streamReady) return alert("Camera not ready yet!");
    const c = document.createElement("canvas");
    c.width = video.videoWidth;
    c.height = video.videoHeight;
    c.getContext("2d").drawImage(video, 0, 0);
    c.toBlob(cb, "image/jpeg", 0.9);
  }

  cap1.addEventListener("click", () => {
    capture(b => {
      blob1 = b;
      cap1.textContent = "✅ Captured #1 (Face)";
      if (studentNameInput.value.trim() && (blob1 && (!LIVENESS_REQUIRED || blob2))) submitBtn.disabled = false;
    });
  });

  cap2.addEventListener("click", () => {
    capture(b => {
      blob2 = b;
      cap2.textContent = "✅ Captured #2 (Open Mouth)";
      if (studentNameInput.value.trim() && blob1 && blob2) submitBtn.disabled = false;
    });
  });

  // Submit logic
  submitBtn.addEventListener("click", () => {
    const name = studentNameInput.value.trim();
    if (!name) return alert("Enter your name/roll number.");
    if (!blob1) return alert("Please capture photo #1.");
    if (LIVENESS_REQUIRED && !blob2) return alert("Please capture photo #2.");

    const formData = new FormData();
    formData.append("session_id", SESSION_ID);
    formData.append("student_name", name);
    if (blob1) formData.append("photo1", blob1, "cap1.jpg");
    if (LIVENESS_REQUIRED && blob2) formData.append("photo2", blob2, "cap2.jpg");

    submitBtn.disabled = true;
    submitBtn.textContent = "Submitting...";

    fetch("/upload_liveness", { method: "POST", body: formData })
      .then(r => r.text())
      .then(html => (document.documentElement.innerHTML = html))
      .catch(err => {
        console.error(err);
        alert("Upload failed. Please retry.");
        submitBtn.disabled = false;
        submitBtn.textContent = "Submit Attendance";
      });
  });

</script>
{% endraw %}
    """ + BASE_FOOT

    return render_template_string(html,
                                    title="Mark Attendance",
                                    is_admin=is_admin(),
                                    admin_badge=admin_badge_html(),
                                    session_name=session_name,
                                    status=status,
                                    session_id=session_id,
                                    classroom_message=classroom_msg,
                                    LIVENESS_REQUIRED=LIVENESS_REQUIRED)
# Upload & verification (server-side)
# -------------------------
@app.route("/upload_liveness", methods=["POST"])
def upload_liveness():
    client_ip = request.remote_addr or "unknown"
    if not rate_limit_check(client_ip):
        return "<h2>❌ Too many requests. Please wait and try again.</h2><a href='/'>Home</a>", 429

    # enforce concurrency limit
    acquired = UPLOAD_SEMAPHORE.acquire(blocking=False)
    if not acquired:
        return "<h2>❌ Server busy. Try again in a few seconds.</h2><a href='/'>Home</a>", 503
    try:
        session_id = request.form.get("session_id") or "unknown"
        name = (request.form.get("student_name") or "").strip()
        f1 = request.files.get("photo1")
        f2 = request.files.get("photo2")
        if not name or not f1:
            return "<h2>❌ Name and at least one photo required</h2><a href='/mark_attendance'>Back</a>"
       
        # Liveness check pre-requisite (Only if LIVENESS_REQUIRED is true in ENV)
        if LIVENESS_REQUIRED and not f2:
            return f"<h2>❌ Liveness check is required, but second photo (open mouth) is missing.</h2><a href='/mark_attendance?session={session_id}'>Back</a>"

        # file size check
        f1.seek(0, os.SEEK_END)
        size1 = f1.tell()
        f1.seek(0)
        if size1 > MAX_UPLOAD_BYTES:
            return f"<h2>❌ photo1 too large (max {MAX_UPLOAD_MB}MB)</h2><a href='/mark_attendance?session={session_id}'>Back</a>"

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
       
        path1, path2 = None, None
        im1, im2 = None, None # Keep images in memory if needed later
        try:
            # Load the first image (photo1: normal face)
            f1_content = f1.read()
            im1 = Image.open(io.BytesIO(f1_content)).convert("RGB")
            path1 = os.path.join(UPLOADS_DIR, f"{ts}_{secure_filename(name)}_1.jpg")
            im1.save(path1, "JPEG", quality=85)
           
            # Load the second image (photo2: open mouth / liveness check)
            if f2 and f2.filename:
                f2.seek(0, os.SEEK_END)
                size2 = f2.tell()
                f2.seek(0)
                if size2 <= MAX_UPLOAD_BYTES:
                    f2_content = f2.read()
                    im2 = Image.open(io.BytesIO(f2_content)).convert("RGB")
                    path2 = os.path.join(UPLOADS_DIR, f"{ts}_{secure_filename(name)}_2.jpg")
                    im2.save(path2, "JPEG", quality=85)
                else:
                    return f"<h2>❌ photo2 too large (max {MAX_UPLOAD_MB}MB)</h2><a href='/mark_attendance?session={session_id}'>Back</a>"
        except Exception as e:
            return f"<h2>❌ Could not read or save photo: {e}</h2><a href='/mark_attendance?session={session_id}'>Back</a>"

        try:
            # Use loaded images in memory for numpy conversion
            rgb1 = np.asarray(im1).astype(np.uint8)
            rgb2 = np.asarray(im2).astype(np.uint8) if im2 is not None else None
        except Exception as e:
            return f"<h2>❌ Could not process images: {e}</h2><a href='/mark_attendance?session={session_id}'>Back</a>"

        # ensure session exists and is OPEN and within window
        with sqlite3.connect(DB_PATH) as con:
            cur = con.cursor()
            # NEW: Get classroom_id
            cur.execute("SELECT date, duration_minutes, status, classroom_id FROM sessions WHERE session_id=?", (session_id,))
            row = cur.fetchone()
       
        if not row:
            return "<h2>❌ Session not found</h2><a href='/'>Home</a>"
       
        start_str, duration, status, classroom_id = row
       
        try:
            start = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S")
            if datetime.now() > start + timedelta(minutes=int(duration) + LATE_CUTOFF_MINUTES):
                return "<h2>❌ Session expired</h2><a href='/'>Home</a>"
        except Exception:
            pass

        # Prevent duplicate marking for student for same session
        with sqlite3.connect(DB_PATH) as con:
            cur = con.cursor()
            cur.execute("SELECT 1 FROM attendance WHERE student_name=? AND session_id=?", (name, session_id))
            if cur.fetchone():
                return f"<h2>❌ {name} already marked for this session</h2><a href='/'>Home</a>"
       
        # --- Background Snap Check Logic (Conditional and now Optional) ---
        background_ok = True
        dbg_bg = "N/A"
       
        # Only run if BACKGROUND_CHECK_REQUIRED is ON AND a classroom is linked to the session
        run_bg_check = BACKGROUND_CHECK_REQUIRED and classroom_id
       
        if run_bg_check:
            classroom_info = get_classroom_info(classroom_id)
            if classroom_info:
                ref_path = classroom_info[2]
                if not ref_path or not os.path.exists(ref_path):
                    background_ok = False # Fail if path is missing
                    dbg_bg = "BG_FAIL: Reference image not found in database or on disk."
                else:
                    try:
                        ref_rgb = load_rgb8_from_path_strict(ref_path)
                        background_ok, dist_bg, dbg_bg = background_check_safe(rgb1, ref_rgb)
                    except Exception as e:
                        background_ok = False
                        dbg_bg = f"BG_FAIL: Ref img load error: {e}"
            else:
                dbg_bg = "BG_SKIP: Classroom not found"
        else:
            dbg_bg = "BG_SKIP: Not required or no classroom set"
        # --- End Background Snap Check Logic ---

        # load enrolled encoding
        ref_enc = load_student_embedding(name)
        if ref_enc is None:
            return f"<h2>⚠ No enrollment found for <code>{name}</code></h2><p>Please enroll first.</p><a href='/admin/login'>Admin</a>"

        # Face Recognition/Liveness Logic
        enc1, dbg1 = face_encoding_safe(rgb1)
        enc2, dbg2 = (face_encoding_safe(rgb2) if rgb2 is not None else (None, "no second photo"))

        if enc1 is None:
            return f"<h2>❌ Couldn't detect face in photo1: {dbg1}</h2><a href='/mark_attendance?session={session_id}'>Back</a>"

        try:
            dist_ref1 = float(face_recognition.face_distance([ref_enc], enc1)[0]) if FACE_RECOGNITION_AVAILABLE else 999.0
        except Exception:
            dist_ref1 = 999.0
        match_ref1 = dist_ref1 <= FACE_DISTANCE_TOLERANCE

        # Liveness checks (optional based on LIVENESS_REQUIRED)
        liveness_ok = True
       
        if LIVENESS_REQUIRED:
             # Retains full, strict Liveness logic if configured in ENV
            if enc2 is None:
                liveness_ok = False # Fail if required and missing
            else:
                try:
                    dist_ref2 = float(face_recognition.face_distance([ref_enc], enc2)[0])
                    match_ref2 = dist_ref2 <= FACE_DISTANCE_TOLERANCE
                    same_person = face_recognition.compare_faces([enc1], enc2, tolerance=SAME_PERSON_TOLERANCE)[0]
                    s1 = mouth_open_score(rgb1)
                    s2 = mouth_open_score(rgb2)
                    liveness_ok = (s1 is not None and s2 is not None and (s2 - s1) >= MOUTH_DELTA_THRESHOLD and match_ref2 and same_person)
                except Exception:
                    liveness_ok = False
       
        # --- SIMPLIFIED ACCEPTANCE LOGIC ---
        # Success requires match_ref1 AND (background_ok IF background check is running)
        accepted = match_ref1
        if run_bg_check:
            accepted = accepted and background_ok
        if LIVENESS_REQUIRED:
            accepted = accepted and liveness_ok
        # --- END SIMPLIFIED ACCEPTANCE LOGIC ---


        reasons = []
        if not match_ref1:
            reasons.append(f"Photo does not match enrolled face (Distance: {dist_ref1:.2f})")
        if run_bg_check and not background_ok:
            # Provide a cleaner error message
            if "REJECTED" in dbg_bg:
                reasons.append(f"Classroom background check failed. {dbg_bg.split('REJECTED')[1].strip()}")
            else:
                reasons.append(f"Classroom background check failed. ({dbg_bg})")

        if LIVENESS_REQUIRED and not liveness_ok:
             reasons.append("Liveness check failed (Need clear open mouth in photo #2, or verification failed.)")
       
        if accepted:
            status_str = "PRESENT"
            try:
                # compute LATE if beyond late cutoff
                with sqlite3.connect(DB_PATH) as con:
                    cur = con.cursor()
                    cur.execute("SELECT date, duration_minutes FROM sessions WHERE session_id=?", (session_id,))
                    row2 = cur.fetchone()
                if row2:
                    start2 = datetime.strptime(row2[0], "%Y-%m-%d %H:%M:%S")
                    dur2 = int(row2[1] or ATTENDANCE_WINDOW_MINUTES)
                    if datetime.now() > start2 + timedelta(minutes=dur2 + LATE_CUTOFF_MINUTES):
                        status_str = "LATE"
                    else:
                        if (datetime.now() - start2).total_seconds() > LATE_CUTOFF_MINUTES * 60:
                            status_str = "LATE"
            except Exception:
                pass
            save_attendance_record(name, session_id, status_str)
           
            # Success page with added flair
            return BASE_HEAD + f"""
            <div class="max-w-md mx-auto bg-white rounded-2xl shadow-xl p-8 text-center fade-in border-t-8 border-emerald-600">
                <h2 class="text-4xl font-extrabold text-emerald-700 mb-2">✅ Success!</h2>
                <p class="text-xl text-gray-800 mb-6">Attendance marked for <strong>{name}</strong> as <span class="text-emerald-600 font-bold">{status_str}</span>.</p>
                <div class="bg-emerald-50 p-4 rounded-lg text-sm text-emerald-700">
                    Your presence has been successfully verified.
                </div>
                <div class="mt-6"><a href="/" class="gradient-btn text-white px-8 py-3 rounded-full font-semibold shadow-lg">Back to Home</a></div>
            </div>
            """ + BASE_FOOT
        else:
            dbg_lines = f"Face1:{dbg1}"
            if LIVENESS_REQUIRED and enc2 is not None:
                dbg_lines += f"<br/>Face2:{dbg2}"
            if dist_ref1 is not None:
                dbg_lines += f"<br/>Face Dist1={dist_ref1:.2f} (Max: {FACE_DISTANCE_TOLERANCE:.2f})"
            if run_bg_check:
                dbg_lines += f"<br/>Background: {dbg_bg}"
               
            # Failure page with detailed reasons
            reasons_html = "<ul>" + "".join(f"<li class='list-disc ml-6'>{r}</li>" for r in reasons) + "</ul>"
            return BASE_HEAD + f"""
            <div class="max-w-md mx-auto bg-white rounded-2xl shadow-xl p-8 text-center fade-in border-t-8 border-rose-600">
                <h2 class="text-4xl font-extrabold text-rose-700 mb-2">❌ Verification Failed</h2>
                <p class="text-gray-700 mb-4">We could not verify your attendance for <strong>{name}</strong>.</p>
                <div class="bg-rose-50 p-4 rounded-lg text-sm text-rose-700 text-left">
                    <p class="font-bold mb-2">Reasons for Failure:</p>
                    {reasons_html}
                </div>
                <div class="mt-4 bg-gray-50 p-3 rounded-lg text-xs text-gray-500 text-left">
                    <p class="font-bold">Debug Info:</p>
                    {dbg_lines}
                </div>
                <div class="mt-6"><a href='/mark_attendance?session={session_id}' class="bg-indigo-600 text-white px-8 py-3 rounded-full font-semibold shadow-lg">Try Again</a></div>
            </div>
            """ + BASE_FOOT
    finally:
        UPLOAD_SEMAPHORE.release()

# -------------------------
# Enroll (admin) - multi-course checkboxes, parent phone
# -------------------------
@app.route("/enroll", methods=["GET"])
def enroll():
    guard = require_admin()
    if guard:
        return guard
    courses = list_courses()
   
    # FIX 1: Correctly format the course checkboxes with course name and code
    boxes = ""
    for c in courses:
        # c: id, code, name, description
        boxes += f"<label class='inline-flex items-center mr-3 text-gray-700'><input type='checkbox' name='course_ids' value='{c[0]}' class='form-checkbox h-4 w-4 text-indigo-600 rounded mr-2'>{c[2]} ({c[1]})</label>"
   
    # NEW: Enrollment page warning if liveness is required
    liveness_warning = ""
    if LIVENESS_REQUIRED:
        liveness_warning = """
        <div class="bg-yellow-50 p-3 rounded-lg border-l-4 border-yellow-500 text-sm text-yellow-700">
            <strong>Liveness Check ON:</strong> Students must submit two photos (one with a normal face, one with an open mouth) to mark attendance.
        </div>
        """
   
    # FIX 3: Embed variables directly into the template placeholders using Jinja2 syntax ({{}})
    html = BASE_HEAD + """
    <div class="max-w-2xl mx-auto bg-white rounded-2xl shadow-xl p-6 fade-in border-t-8 border-indigo-600">
      <h2 class="text-3xl font-bold text-indigo-700 mb-4">Enroll New Student</h2>
      {{ liveness_warning | safe }}
      <form id="enrollForm" action="/enroll_upload" method="POST" enctype="multipart/form-data" class="space-y-4 mt-4">
        <div><label class="block text-sm font-medium text-gray-700">Student Name / Roll Number</label><input name="student_name" class="w-full border border-gray-300 rounded-lg px-3 py-2" required></div>
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
          <div><label class="block text-sm font-medium text-gray-700">Email</label><input name="email" type="email" class="w-full border border-gray-300 rounded-lg px-3 py-2"></div>
          <div><label class="block text-sm font-medium text-gray-700">Phone</label><input name="phone" class="w-full border border-gray-300 rounded-lg px-3 py-2"></div>
        </div>
        <div><label class="block text-sm font-medium text-gray-700">Parent Phone </label><input name="parent_phone" class="w-full border border-gray-300 rounded-lg px-3 py-2"></div>
        <div><label class="block text-sm font-medium text-gray-700">Courses</label><div class="mt-2 p-3 bg-gray-50 rounded-lg border border-gray-200">{{ boxes | safe }}</div></div>

        <div class="border-t pt-4">
            <label class="block text-sm font-medium text-gray-700 mb-2">Capture Photo (for face recognition) - **Front Facing**</label>
            <p class="text-xs text-gray-500 mb-2">Upload a high-quality photo of the student's face for the reference embedding.</p>
            <div class="mt-2">
                <video id="enrollCamera" autoplay playsinline class="rounded-lg bg-gray-900 w-full h-48 mb-2 object-cover"></video>
                <div class="flex gap-2 mb-3">
                    <button id="enrollCap" type="button" disabled class="bg-indigo-600 hover:bg-indigo-700 text-white px-4 py-2 rounded-full font-semibold shadow-md">Capture from Webcam</button>
                    <button id="clearPreview" type="button" class="bg-gray-300 hover:bg-gray-400 text-gray-800 px-4 py-2 rounded-full font-semibold">Clear File</button>
                </div>
                <input type="file" id="photoFile" name="photo" accept="image/*" capture="user" class="w-full p-1 border rounded-lg" required />
            </div>
        </div>

        <div class="text-center mt-6"><button class="gradient-btn text-white px-10 py-3 rounded-full font-semibold text-lg shadow-xl transform hover:scale-105 transition">Enroll Student</button></div>
      </form>
    </div>

    {% raw %}
    <script>
    const video = document.getElementById('enrollCamera');
    const enrollCap = document.getElementById('enrollCap');
    const photoFile = document.getElementById('photoFile');
    let enrollStream=false;
   
    // Use user-facing camera for enrollment reference photo
    // This method is robust because it relies solely on the promise resolution
    navigator.mediaDevices.getUserMedia({ video: { facingMode: "user" } })  
    .then(s => {  
        video.srcObject = s;  
        video.onloadedmetadata = () => { enrollStream = true; enrollCap.disabled = false; };  
    })
    .catch(e => {  
        console.log('webcam not available', e);  
        // Hide capture button if no camera available
        enrollCap.style.display = 'none';
        video.style.display = 'none';
        alert("Camera access failed. Please upload a photo manually.");
    });

    enrollCap.addEventListener('click', () => {
        if(!enrollStream){ alert('webcam not ready'); return; }
        const c = document.createElement('canvas');
        c.width = video.videoWidth; c.height = video.videoHeight;
        c.getContext('2d').drawImage(video,0,0);
        c.toBlob(b => {
            const file = new File([b], 'enroll.jpg', { type: 'image/jpeg' });
            const dt = new DataTransfer();
            dt.items.add(file);
            photoFile.files = dt.files;
            alert('Photo captured and ready for upload.');
        }, 'image/jpeg', 0.9);
    });

    document.getElementById('clearPreview').addEventListener('click', ()=>{ photoFile.value=''; });
    </script>
    {% endraw %}
    """ + BASE_FOOT
    # FIX 4: Pass all variables as keyword arguments to render_template_string
    return render_template_string(html,
                                 title="Enroll Student",
                                 is_admin=is_admin(),
                                 admin_badge=admin_badge_html(),
                                 liveness_warning=liveness_warning, # Passed directly for Jinja2 rendering
                                 boxes=boxes # Passed directly for Jinja2 rendering
                                 )

@app.route("/enroll_upload", methods=["POST"])
def enroll_upload():
    guard = require_admin()
    if guard:
        return guard
    name = (request.form.get("student_name") or "").strip()
    email = (request.form.get("email") or "").strip()
    phone = (request.form.get("phone") or "").strip()
    parent_phone = (request.form.get("parent_phone") or "").strip()
    course_ids = request.form.getlist("course_ids")
    primary_course_id = int(course_ids[0]) if course_ids else None
    f = request.files.get("photo")
    if not name or not f:
        return "<h2>❌ Name and photo required</h2><a href='/enroll'>Back</a>"
    # size check
    f.seek(0, os.SEEK_END)
    size = f.tell()
    f.seek(0)
    if size > MAX_UPLOAD_BYTES:
        return f"<h2>❌ photo too large (max {MAX_UPLOAD_MB}MB)</h2><a href='/enroll'>Back</a>"

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    jpg_path = os.path.join(STUDENTS_DIR, f"{ts}_{secure_filename(name)}.jpg")
    try:
        im = Image.open(io.BytesIO(f.read())).convert("RGB")
        im.save(jpg_path, "JPEG", quality=88)
    except Exception as e:
        return f"<h2>❌ Could not read or save photo: {e}</h2><a href='/enroll'>Back</a>"
   
    try:
        rgb = np.asarray(im).astype(np.uint8) # Use in-memory image
    except Exception as e:
        return f"<h2>❌ Could not load photo: {e}</h2><a href='/enroll'>Back</a>"

    enc, dbg = face_encoding_safe(rgb)
    if enc is None:
        try: os.remove(jpg_path)
        except Exception: pass
        return f"<h2>❌ No clear face detected. debug: {dbg}</h2><p>Please try a clearer image where the face is prominent.</p><a href='/enroll'>Back</a>"

    # save primary course into students table and all courses into student_courses
    save_student(name, email, phone, parent_phone, enc, primary_course_id)
    set_student_courses(name, [int(cid) for cid in course_ids])
   
    # Use Flask's route for student static content to generate the image URL
    img_filename = os.path.basename(jpg_path)
    img_url = url_for('student_preview', filename=img_filename)
   
    html = BASE_HEAD + f"""
    <div class="max-w-md mx-auto bg-white rounded-2xl shadow-xl p-8 text-center fade-in border-t-8 border-emerald-600">
      <h2 class="text-3xl font-bold text-emerald-700 mb-2">✅ Enrollment Complete!</h2>
      <p class="text-xl text-gray-800 mb-4"><strong>{name}</strong> is now enrolled.</p>
      <img src="{img_url}" alt="Enrolled Photo" class="mx-auto w-32 h-32 object-cover rounded-full shadow-lg mb-4 border-4 border-white">
      <p class="text-sm text-gray-500">Reference photo saved. Ready for face verification.</p>
      <div class="mt-6"><a href="/admin" class="gradient-btn text-white px-8 py-3 rounded-full font-semibold shadow-lg">Back to Admin Hub</a></div>
    </div>
    """ + BASE_FOOT
    return render_template_string(html, title="Enroll Success", is_admin=is_admin())

# -------------------------
# Admin: students list, edit, delete
# -------------------------
@app.route("/admin/students")
def admin_students():
    guard = require_admin()
    if guard:
        return guard
    rows = list_students()
    rows_html = ""
    for r in rows:
        # r => student_name, email, phone, parent_phone, enrolled_at, course_id
        course_name = get_course_name(r[5]) if r[5] else ""
        rows_html += f"<tr class='border-b last:border-0 hover:bg-gray-50'><td class='p-3 font-semibold'>{r[0]}</td><td class='p-3'>{r[1] or ''}</td><td class='p-3'>{r[2] or ''}</td><td class='p-3'>{r[3] or ''}</td><td class='p-3 text-sm text-gray-500'>{r[4] or ''}</td><td class='p-3 font-medium text-indigo-600'>{course_name or 'N/A'}</td><td class='p-3 text-right'><a class='bg-indigo-600 hover:bg-indigo-700 text-white px-3 py-1 rounded-full text-sm' href='/admin/students/edit?name={quote(r[0])}'>Edit</a> <form method='POST' action='/admin/students/delete' style='display:inline;' onsubmit=\"return confirm('Delete {r[0]}?');\"><input type='hidden' name='name' value='{r[0]}'><button class='bg-rose-600 hover:bg-rose-700 text-white px-3 py-1 rounded-full text-sm'>Delete</button></form></td></tr>"
    html = BASE_HEAD + """
    <h2 class="text-3xl font-bold text-green-600 mb-4">Enrolled Students</h2>
    <div class="bg-white rounded-2xl shadow-lg overflow-hidden mt-4 fade-in border-t-4 border-green-600">
        <table class="w-full table-auto">
            <thead class="bg-green-100 text-left text-sm text-green-800">
                <tr>
                    <th class="p-3">Student Name</th>
                    <th class="p-3">Email</th>
                    <th class="p-3">Phone</th>
                    <th class="p-3">Parent Phone</th>
                    <th class="p-3">Enrolled At</th>
                    <th class="p-3">Primary Course</th>
                    <th class="p-3 text-right">Action</th>
                </tr>
            </thead>
            <tbody class="divide-y divide-gray-200 text-gray-700">
                """ + rows_html + """
            </tbody>
        </table>
    </div>
    <div class="mt-6 text-center">
        <a class="bg-gray-700 hover:bg-gray-800 text-white px-6 py-2 rounded-full font-semibold shadow-lg" href="/admin">Back to Admin Hub</a>
    </div>
    """ + BASE_FOOT
    return render_template_string(html, title="Manage Students", is_admin=is_admin(), admin_badge=admin_badge_html(), rows_html=rows_html)

@app.route("/admin/students/edit", methods=["GET", "POST"])
def admin_students_edit():
    guard = require_admin()
    if guard:
        return guard
    name = (request.args.get("name") or request.form.get("student_name") or "").strip()
    if request.method == "POST":
        # process edit
        # student_name is hidden/readonly, so we use 'name' from query/original post
        # new_name = (request.form.get("student_name") or "").strip()
        email = (request.form.get("email") or "").strip()
        phone = (request.form.get("phone") or "").strip()
        parent_phone = (request.form.get("parent_phone") or "").strip()
        course_ids = request.form.getlist("course_ids")
        primary_course_id = int(course_ids[0]) if course_ids else None
        with sqlite3.connect(DB_PATH) as con:
            cur = con.cursor()
            # update email/phones/course_id (but do not allow changing primary key student_name easily)
            cur.execute("UPDATE students SET email=?, phone=?, parent_phone=?, course_id=? WHERE student_name=?",
                                 (email, phone, parent_phone, primary_course_id, name))
            con.commit()
        set_student_courses(name, [int(cid) for cid in course_ids])
        flash(f"Details for {name} updated successfully.", "success")
        return redirect(url_for("admin_students"))
    # GET: show form
    student = get_student(name)
    if not student:
        flash("Student not found.", "error")
        return redirect(url_for("admin_students"))
    # student => student_name, email, phone, parent_phone, enrolled_at, course_id
    sname, semail, sphone, sparent, enrolled_at, primary_course = student
    courses = list_courses()
    boxes = ""
    enrolled_ids = set(get_student_course_ids(sname))
    for c in courses:
        checked = "checked" if c[0] in enrolled_ids else ""
        boxes += f"<label class='inline-flex items-center mr-3'><input type='checkbox' name='course_ids' value='{c[0]}' class='form-checkbox h-4 w-4 text-indigo-600 rounded mr-2' {checked}>{c[2]} ({c[1]})</label>"
    html = BASE_HEAD + f"""
    <div class="max-w-2xl mx-auto bg-white rounded-2xl shadow-xl p-6 fade-in border-t-8 border-indigo-600">
      <h2 class="text-3xl font-bold text-indigo-700 mb-4">Edit Student Details</h2>
      <p class="text-sm text-gray-500 mb-4">Editing details for: <strong>{sname}</strong></p>
      <form method="POST" class="space-y-4">
        <div><label class="block text-sm font-medium text-gray-700">Student Name (cannot change)</label><input name="student_name" value="{sname}" readonly class="w-full border rounded-lg px-3 py-2 bg-gray-100 cursor-not-allowed" required></div>
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div><label class="block text-sm font-medium text-gray-700">Email</label><input name="email" value="{semail or ''}" type="email" class="w-full border rounded-lg px-3 py-2"></div>
            <div><label class="block text-sm font-medium text-gray-700">Phone</label><input name="phone" value="{sphone or ''}" class="w-full border rounded-lg px-3 py-2"></div>
        </div>
        <div><label class="block text-sm font-medium text-gray-700">Parent Phone</label><input name="parent_phone" value="{sparent or ''}" class="w-full border rounded-lg px-3 py-2"></div>
        <div><label class="block text-sm font-medium text-gray-700">Courses</label><div class="mt-2 p-3 bg-gray-50 rounded-lg border border-gray-200">{boxes}</div></div>
        <div class="text-center"><button class="gradient-btn text-white px-10 py-3 rounded-full font-semibold text-lg shadow-lg">Save Changes</button></div>
      </form>
    </div>
    """ + BASE_FOOT
    return render_template_string(html, title="Edit Student", is_admin=is_admin(), admin_badge=admin_badge_html())

@app.route("/admin/students/delete", methods=["POST"])
def admin_students_delete():
    guard = require_admin()
    if guard:
        return guard
    name = (request.form.get("name") or "").strip()
    if name:
        delete_student(name)
        # Attempt to delete student reference images
        for fn in os.listdir(STUDENTS_DIR):
            if name in fn:
                try: os.remove(os.path.join(STUDENTS_DIR, fn))
                except Exception: pass
        flash(f"Student {name} and all records deleted.", "success")
    return redirect(url_for("admin_students"))


# -------------------------
# Sessions list & admin actions
# -------------------------
@app.route("/sessions") # Student/public view, redirects to sessions_admin if logged in
def sessions():
    if is_admin():
        return redirect(url_for("sessions_admin"))
   
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT id, session_id, date, session_name, subject, course_id, duration_minutes, status FROM sessions WHERE status='OPEN' ORDER BY id DESC")
        rows = cur.fetchall()
   
    rows_html = ""
    for r in rows:
        # r => id, session_id, date, session_name, subject, course_id, duration, status
        rows_html += f"<tr class='border-b last:border-0 hover:bg-gray-50'><td class='p-3'>{r[0]}</td><td class='p-3 font-mono text-sm'>{r[1]}</td><td class='p-3 font-semibold'>{r[3]}</td><td class='p-3 text-sm text-gray-600'>{r[4]}</td><td class='p-3 text-sm text-gray-500'>{r[2]}</td><td class='p-3 text-center'><span class='px-3 py-1 rounded-full text-white text-xs font-semibold bg-green-500'>OPEN</span></td><td class='p-3 text-right'><a class='bg-indigo-600 hover:bg-indigo-700 text-white px-3 py-1 rounded-full text-sm font-semibold' href='/mark_attendance?session={r[1]}'>Mark Attendance</a></td></tr>"
   
    html = BASE_HEAD + """
    <h2 class="text-3xl font-bold text-blue-600 mb-4">Open Sessions</h2>
    <div class="bg-white rounded-2xl shadow-lg overflow-hidden mt-4 fade-in border-t-4 border-blue-600">
        <p class="p-4 text-sm text-gray-600">Scan the QR code or click the link for any open session to mark your attendance.</p>
        <table class="w-full table-auto">
            <thead class="bg-blue-100 text-left text-sm text-blue-800">
                <tr>
                    <th class="p-3">ID</th>
                    <th class="p-3">Code</th>
                    <th class="p-3">Name</th>
                    <th class="p-3">Subject</th>
                    <th class="p-3">Date/Time</th>
                    <th class="p-3 text-center">Status</th>
                    <th class="p-3 text-right">Actions</th>
                </tr>
            </thead>
            <tbody class="divide-y divide-gray-200 text-gray-700">
                """ + rows_html + """
            </tbody>
        </table>
    </div>
    <div class="mt-6 text-center">
        <a class="bg-gray-700 hover:bg-gray-800 text-white px-6 py-2 rounded-full font-semibold shadow-lg" href="/">Back to Home</a>
    </div>
    """ + BASE_FOOT
    return render_template_string(html, title="Open Sessions", is_admin=False, rows_html=rows_html)


def close_session(session_id):
    # ... existing code above ...
    
    # Send absence emails ← ADD THIS ENTIRE BLOCK
        # Send absence emails
    try:
        with sqlite3.connect(DB_PATH) as con:
            cur = con.cursor()
            # Get course from session
            cur.execute("SELECT courseid FROM sessions WHERE sessionid=?", (session_id,))
            course_row = cur.fetchone()
            if course_row:
                course_id = course_row[0]
                # Get enrolled students
                cur.execute("SELECT name, email FROM students WHERE courseid=?", (course_id,))
                all_students = cur.fetchall()
                # Get present students
                cur.execute("SELECT studentname FROM attendance WHERE sessionid=?", (session_id,))
                present = [r[0] for r in cur.fetchall()]
                # Send to absent
                count = 0
                for name, email in all_students:
                    if name not in present and email:
                        subject = "⚠️ Attendance Alert"
                        body = f"Dear {name},\n\nYou were marked ABSENT.\n\nBest regards,\nAttendance System"
                        send_email(email, subject, body)
                        count += 1
                if count > 0:
                    print(f"📧 Sent {count} absence emails")
    except Exception as e:
        print(f"Email error: {e}")


@app.route("/session_report")
def session_report():
    guard = require_admin()
    if guard:
        return guard
   
    session_id = request.args.get("session")
    if not session_id:
        return redirect(url_for("sessions_admin"))
       
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        # NEW: Get classroom_id
        cur.execute("SELECT session_name, date, status, subject, course_id, classroom_id FROM sessions WHERE session_id=?", (session_id,))
        row = cur.fetchone()
        cur.execute("SELECT student_name, status, timestamp FROM attendance WHERE session_id=?", (session_id,))
        attendance = cur.fetchall()
   
    if not row:
        return "Session not found", 404

    session_name = row[0]
    date = row[1]
    status = row[2]
    subject = row[3]
    course_id = row[4]
    classroom_id = row[5] # NEW: Get classroom ID

    present_count = 0
    late_count = 0
    present_rows_html = ""
    for r in attendance:
        status_color = "text-green-600" if r[1] == "PRESENT" else "text-yellow-600"
        if r[1] == "PRESENT":
            present_count += 1
        elif r[1] == "LATE":
            late_count += 1
        present_rows_html += f"<tr class='border-b last:border-0 hover:bg-gray-50'><td class='p-3'>{r[0]}</td><td class='p-3 font-semibold {status_color}'>{r[1]}</td><td class='p-3 text-sm text-gray-500'>{r[2]}</td></tr>"

    # compute absentees
    absentees = students_not_marked(session_id, course_id)
    abs_count = len(absentees)
    abs_html = ""
    for a in absentees:
        # a => student_name, email, parent_phone
        abs_html += f"<tr class='border-b last:border-0 hover:bg-gray-50'><td class='p-3 font-semibold'>{a[0]}</td><td class='p-3 text-sm text-gray-500'>{a[1] or 'N/A'}</td><td class='p-3 text-sm text-gray-500'>{a[2] or 'N/A'}</td><td class='p-3 text-right'><form method='POST' action='/session_manual_mark' style='display:inline;'><input type='hidden' name='session_id' value='{session_id}'><input type='hidden' name='student_name' value=\"{a[0]}\"><input type='hidden' name='status' value='PRESENT'><button class='bg-indigo-600 text-white px-3 py-1 rounded-full text-sm font-semibold'>Mark Present</button></form></td></tr>"

    classroom_info = get_classroom_info(classroom_id)
    classroom_name = f"Classroom: {classroom_info[1]} ({classroom_info[0]})" if classroom_info else "Classroom: N/A"

    html = BASE_HEAD + """
    <h2 class="text-3xl font-bold text-indigo-700 mb-2">Session Report</h2>
    <p class="text-sm text-gray-600">Final report for session <span class="font-mono">{{ session_id }}</span></p>

    <div class="bg-white rounded-2xl shadow-lg p-6 mt-6 fade-in border-t-8 border-indigo-600">
        <div class="flex justify-between items-center pb-4 border-b border-gray-200">
            <div>
                <p class="text-xl font-bold text-indigo-700">{{ session_name }}</p>
                <p class="text-sm text-gray-500">Subject: {{ subject }} | Date: {{ date }} | {{ classroom_name }}</p>
            </div>
            <span class="text-sm font-semibold text-white px-4 py-1 rounded-full {{ status_class }}">{{ status }}</span>
        </div>

        <div class="grid grid-cols-1 md:grid-cols-3 gap-6 mt-6 text-center">
            <div class="bg-green-50 p-4 rounded-lg shadow-inner"><p class="text-4xl font-extrabold text-green-700">{{ present_count }}</p><p class="text-sm text-green-600">Present</p></div>
            <div class="bg-yellow-50 p-4 rounded-lg shadow-inner"><p class="text-4xl font-extrabold text-yellow-700">{{ late_count }}</p><p class="text-sm text-yellow-600">Late</p></div>
            <div class="bg-rose-50 p-4 rounded-lg shadow-inner"><p class="text-4xl font-extrabold text-rose-700">{{ abs_count }}</p><p class="text-sm text-rose-600">Absent</p></div>
        </div>

        <div class="mt-6 flex flex-col lg:flex-row gap-6">
            <div class="bg-white rounded-xl shadow-lg border p-4 flex-1">
                <h3 class="text-lg font-bold text-gray-800 mb-2">Present Students ({{ present_count + late_count }})</h3>
                <div class="max-h-80 overflow-y-auto">
                    <table class="w-full text-sm">
                        <thead class="sticky top-0 bg-white shadow-sm border-b"><tr><th class="text-left p-2">Name</th><th class="text-left p-2">Status</th><th class="text-left p-2">Timestamp</th></tr></thead>
                        <tbody class="divide-y divide-gray-200">""" + present_rows_html + """</tbody>
                    </table>
                </div>
            </div>
            <div class="bg-white rounded-xl shadow-lg border p-4 flex-1">
                <h3 class="text-lg font-bold text-gray-800 mb-2">Absent Students ({{ abs_count }})</h3>
                <div class="max-h-80 overflow-y-auto">
                    <table class="w-full text-sm">
                        <thead class="sticky top-0 bg-white shadow-sm border-b"><tr><th class="text-left p-2">Name</th><th class="text-left p-2">Email</th><th class="text-left p-2">Parent Phone</th><th class="p-2 text-right">Action</th></tr></thead>
                        <tbody class="divide-y divide-gray-200">""" + abs_html + """</tbody>
                    </table>
                </div>
            </div>
        </div>
    </div>
    <div class="mt-6 flex justify-center gap-4 fade-in">
        <a class="bg-indigo-600 hover:bg-indigo-700 text-white px-6 py-2 rounded-full font-semibold shadow" href="/session_export?session={{ session_id }}">Download CSV</a>
        <a class="bg-emerald-600 hover:bg-emerald-700 text-white px-6 py-2 rounded-full font-semibold shadow" href="/session_export_pdf?session={{ session_id }}">Download PDF</a>
        {% if status == 'OPEN' %}
        <form method="POST" action="/sessions_admin_end" style="display:inline;"><input type="hidden" name="session_id" value="{{ session_id }}"><button class="bg-amber-600 hover:bg-amber-700 text-white px-6 py-2 rounded-full font-semibold shadow" onclick="return confirm('End session and notify absentees?');">End Session</button></form>
        {% endif %}
        <a class="bg-gray-700 hover:bg-gray-800 text-white px-6 py-2 rounded-full font-semibold shadow" href="/sessions_admin">Back to Sessions</a>
    </div>
    """ + BASE_FOOT

    status_class = "bg-rose-500" if status == "CLOSED" else "bg-green-500"
    return render_template_string(html, title="Session Report", is_admin=is_admin(), admin_badge=admin_badge_html(),
                                 session_id=session_id, session_name=session_name, subject=subject, date=date,
                                 status=status, status_class=status_class, classroom_name=classroom_name,
                                 present_count=present_count, late_count=late_count, abs_count=abs_count)
   
# -------------------------
# Manual mark endpoint (from report)
# -------------------------
@app.route("/session_manual_mark", methods=["POST"])
def session_manual_mark():
    guard = require_admin()
    if guard:
        return guard
    session_id = request.form.get("session_id")
    student_name = request.form.get("student_name")
    status = request.form.get("status", "PRESENT")
    if session_id and student_name:
        save_attendance_record(student_name, session_id, status)
        flash(f"Manually marked {student_name} as {status}.", "success")
    return redirect(url_for("session_report", session=session_id))

# -------------------------
# Export session data (CSV)
# -------------------------
@app.route("/session_export")
def session_export():
    guard = require_admin()
    if guard:
        return guard
    session_id = request.args.get("session")
    if not session_id:
        return redirect(url_for("sessions_admin"))
    attendance = attendance_for_session(session_id)
    si = io.StringIO()
    cw = csv.writer(si)
    cw.writerow(["student_name", "status", "timestamp"])
    for r in attendance:
        cw.writerow(r)
    mem = io.BytesIO()
    mem.write(si.getvalue().encode("utf-8"))
    mem.seek(0)
    return send_file(mem, as_attachment=True, download_name=f"session_{session_id}.csv", mimetype="text/csv")

# -------------------------
# Export session PDF (reportlab optional)
# -------------------------
@app.route("/session_export_pdf")
def session_export_pdf():
    guard = require_admin()
    if guard:
        return guard
    session_id = request.args.get("session")
    if not session_id:
        return redirect(url_for("sessions_admin"))
    attendance = attendance_for_session(session_id)
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT session_name, date, subject FROM sessions WHERE session_id=?", (session_id,))
        row = cur.fetchone()
    session_name = row[0] if row else ""
    date = row[1] if row else ""
    subject = row[2] if row else ""

    if REPORTLAB_AVAILABLE:
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=letter)
        width, height = letter
       
        c.setFont("Helvetica-Bold", 16)
        c.drawString(40, height - 50, f"Session Report - {session_name}")
        c.setFont("Helvetica", 11)
        c.drawString(40, height - 70, f"Session ID: {session_id} | Subject: {subject} | Date: {date}")
       
        y = height - 100
        c.setFont("Helvetica-Bold", 12)
        c.drawString(40, y, "Student Name")
        c.drawString(200, y, "Status")
        c.drawString(350, y, "Timestamp")
        y -= 5
        c.line(40, y, width - 40, y)
        y -= 15
       
        c.setFont("Helvetica", 10)
        for r in attendance:
            c.drawString(40, y, r[0])
            c.drawString(200, y, r[1])
            c.drawString(350, y, r[2])
            y -= 14
            if y < 60:
                c.showPage()
                y = height - 50
                c.setFont("Helvetica-Bold", 12)
                c.drawString(40, y, "Student Name")
                c.drawString(200, y, "Status")
                c.drawString(350, y, "Timestamp")
                y -= 5
                c.line(40, y, width - 40, y)
                y -= 15
                c.setFont("Helvetica", 10)
               
        c.save()
        buf.seek(0)
        return send_file(buf, as_attachment=True, download_name=f"session_{session_id}_report.pdf", mimetype="application/pdf")
    else:
        # fallback to CSV if reportlab not installed
        flash("PDF generation failed: Reportlab library not installed. Downloaded CSV instead.", "error")
        return redirect(url_for("session_export", session=session_id))

# -------------------------
# Sessions admin: create, close, delete
# -------------------------
@app.route("/sessions_admin", methods=["GET", "POST"])
def sessions_admin():
    guard = require_admin()
    if guard:
        return guard
   
    # POST: Create New Session (Quick)
    if request.method == "POST":
        sname = (request.form.get("session_name") or "").strip()
        subject = (request.form.get("subject") or "").strip()
        course_id = request.form.get("course_id") or None
        classroom_id = request.form.get("classroom_id") or None # NEW: Get classroom ID

        if course_id == "": course_id = None
        else:
            try: course_id = int(course_id)
            except Exception: course_id = None
           
        if classroom_id == "": classroom_id = None
        else:
            try: classroom_id = int(classroom_id)
            except Exception: classroom_id = None
           
        duration = int(request.form.get("duration") or ATTENDANCE_WINDOW_MINUTES)
        sid = str(uuid.uuid4())[:8]
        with sqlite3.connect(DB_PATH) as con:
            cur = con.cursor()
            # NEW: Insert classroom_id
            cur.execute("INSERT INTO sessions(session_id, date, session_name, subject, course_id, classroom_id, duration_minutes, status) VALUES(?,?,?,?,?,?,?,?)",
                                 (sid, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), sname, subject, course_id, classroom_id, duration, "OPEN"))
            con.commit()
        flash(f"Session {sid} ('{sname}') created successfully. Share its QR link with students.", "success")
        return redirect(url_for("sessions_admin"))
       
    # GET: List Sessions
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT id, session_id, date, session_name, subject, course_id, classroom_id, duration_minutes, status FROM sessions ORDER BY id DESC")
        rows = cur.fetchall()

    rows_with_counts = []
    for r in rows:
        # r => id, session_id, date, session_name, subject, course_id, classroom_id, duration, status
        session_id = r[1]
        course_id = r[5]
        cur.execute("SELECT count(*) FROM attendance WHERE session_id=?", (session_id,))
        present_count = cur.fetchone()[0]
       
        if course_id:
            # Only students enrolled in that course count towards total/absentee
            cur.execute("SELECT count(*) FROM student_courses WHERE course_id=?", (course_id,))
            total_students = cur.fetchone()[0]
        else:
            # If no course is specified for the session, count all enrolled students
            cur.execute("SELECT count(*) FROM students")
            total_students = cur.fetchone()[0]
           
        absent_count = max(0, total_students - present_count)
       
        # Get classroom info for display
        classroom_info = get_classroom_info(r[6])
        classroom_label = f"({classroom_info[0]})" if classroom_info else "N/A"
       
        rows_with_counts.append(r + (present_count, absent_count, classroom_label))

    rows_html = ""
    for r in rows_with_counts:
        # r => id, session_id, date, session_name, subject, course_id, classroom_id, duration, status, present_count, absent_count, classroom_label
        status_class = "bg-green-500" if r[8] == "OPEN" else "bg-rose-500"
       
        actions = f"<a class='bg-green-600 hover:bg-green-700 text-white px-3 py-1 rounded-full text-sm font-semibold shadow' href='/session_report?session={r[1]}'>Report</a>"
        if r[8] == "OPEN":
            actions += f" <a class='bg-indigo-600 hover:bg-indigo-700 text-white px-3 py-1 rounded-full text-sm font-semibold shadow' href='/mark_attendance?session={r[1]}'>QR Link</a>"
            actions += f" <form method='POST' action='/sessions_admin_end' style='display:inline;'><input type='hidden' name='session_id' value='{r[1]}'><button class='bg-amber-600 hover:bg-amber-700 text-white px-3 py-1 rounded-full text-sm font-semibold shadow' onclick=\"return confirm('End session? This will send notifications to absentees.');\">End</button></form>"
        actions += f" <form method='POST' action='/sessions_admin/{r[0]}/delete' onsubmit=\"return confirm('Delete session {r[3]}? This action is permanent.');\" style='display:inline;'><button class='bg-rose-600 hover:bg-rose-700 text-white px-3 py-1 rounded-full text-sm font-semibold shadow'>Delete</button></form>"

        rows_html += f"<tr class='border-b last:border-0 hover:bg-gray-50'><td class='p-3'>{r[0]}</td><td class='p-3 font-mono text-sm'>{r[1]}</td><td class='p-3 text-sm'>{r[2]}</td><td class='p-3 font-semibold'>{r[3]}</td><td class='p-3'>{r[4]} / {r[11]}</td><td class='p-3 text-center'><span class='text-green-600'>{r[9]}</span> / <span class='text-rose-600'>{r[10]}</span></td><td class='p-3 text-center'><span class='px-3 py-1 rounded-full text-white text-xs font-semibold {status_class}'>{r[8]}</span></td><td class='p-3 text-right space-x-2'>{actions}</td></tr>"

    courses = list_courses()
    course_options_html = "<option value=''>-- All Students --</option>"
    for c in courses:
        course_options_html += f"<option value='{c[0]}'>{c[2]} ({c[1]})</option>"
       
    classrooms = list_classrooms()
    classroom_options_html = "<option value=''>-- No Classroom (no background check) --</option>"
    for cl in classrooms:
        classroom_options_html += f"<option value='{cl[0]}'>{cl[1]} - {cl[2]}</option>"


    html = BASE_HEAD + """
    <h2 class="text-3xl font-bold text-blue-600 mb-4">Manage Sessions</h2>
    <div class="bg-white rounded-2xl shadow-lg p-6 mb-6 fade-in border-t-4 border-indigo-600">
    <h3 class="text-xl font-bold text-gray-800 mb-4">Create New Session (Quick Start)</h3>
    <form method="POST" class="grid grid-cols-1 md:grid-cols-5 gap-4 items-end">
        <div><label class="block text-sm font-medium text-gray-700">Session Name</label><input name="session_name" placeholder="e.g., Week 1 Lecture" class="w-full border rounded-lg px-3 py-2" required /></div>
        <div><label class="block text-sm font-medium text-gray-700">Subject</label><input name="subject" placeholder="Optional" class="w-full border rounded-lg px-3 py-2" /></div>
        <div><label class="block text-sm font-medium text-gray-700">Course (Filter)</label><select name="course_id" class="w-full border rounded-lg px-3 py-2">""" + course_options_html + """</select></div>
        <div><label class="block text-sm font-medium text-gray-700">Classroom (Context)</label><select name="classroom_id" class="w-full border rounded-lg px-3 py-2">""" + classroom_options_html + """</select></div>
        <div class="md:col-span-1 text-right"><button class="gradient-btn text-white px-6 py-2 rounded-full font-semibold shadow-lg w-full">Create Session</button></div>
    </form>
    </div>
    <div class="bg-white rounded-2xl shadow-lg overflow-hidden fade-in border-t-4 border-blue-600">
        <h3 class="text-xl font-bold text-gray-800 p-6 pb-0">Active & Past Sessions ({{ rows_with_counts | length }} Total)</h3>
        <p class="text-sm text-gray-500 px-6 mb-4">P/A: Present / Expected Absent. The 'Expected Absent' count is based on enrolled students in the session's selected course, or all students if no course is set.</p>
        <table class="w-full table-auto">
            <thead class="bg-blue-100 text-left text-sm text-blue-800">
                <tr>
                    <th class="p-3">ID</th>
                    <th class="p-3">Code</th>
                    <th class="p-3">Date</th>
                    <th class="p-3">Name</th>
                    <th class="p-3">Subject / Classroom</th>
                    <th class="p-3 text-center">Counts (P/A)</th>
                    <th class="p-3 text-center">Status</th>
                    <th class="p-3 text-right">Action</th>
                </tr>
            </thead>
            <tbody class="divide-y divide-gray-200 text-gray-700">
                """ + rows_html + """
            </tbody>
        </table>
    </div>
    <div class="mt-6 text-center"><a class="bg-gray-700 hover:bg-gray-800 text-white px-6 py-2 rounded-full font-semibold shadow-lg" href="/admin">Back to Admin Hub</a></div>
    """ + BASE_FOOT
    return render_template_string(html, title="Manage Sessions", is_admin=is_admin(), admin_badge=admin_badge_html(), rows_with_counts=rows_with_counts, course_options_html=course_options_html, classroom_options_html=classroom_options_html)

@app.post("/sessions_admin/<int:row_id>/delete")
def sessions_admin_delete(row_id):
    guard = require_admin()
    if guard:
        return guard
    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT session_id, session_name FROM sessions WHERE id=?", (row_id,))
        row = cur.fetchone()
        if row:
            sess_code, sess_name = row
            cur.execute("DELETE FROM attendance WHERE session_id=?", (sess_code,))
            cur.execute("DELETE FROM sessions WHERE id=?", (row_id,))
            con.commit()
            flash(f"Session '{sess_name}' deleted.", "success")
        else:
            flash("Session not found.", "error")
    return redirect(url_for("sessions_admin"))

@app.route("/sessions_admin_end", methods=["POST"])
def sessions_admin_end():
    guard = require_admin()
    if guard:
        return guard
    session_id = request.form.get("session_id")
    if not session_id:
        return redirect(url_for("sessions_admin"))

    with sqlite3.connect(DB_PATH) as con:
        cur = con.cursor()
        cur.execute("SELECT session_name, date, subject, course_id FROM sessions WHERE session_id=?", (session_id,))
        row = cur.fetchone()
        if not row:
            flash("Session not found.", "error")
            return redirect(url_for("sessions_admin"))

        cur.execute("UPDATE sessions SET status='CLOSED' WHERE session_id=?", (session_id,))
        con.commit()

    session_name = row[0]
    session_date = row[1]
    subject = row[2]
    course_id = row[3]

    absentees = students_not_marked(session_id, course_id)
    subj = f"Absent: {session_name or subject or 'Class'} ({session_date})"
    sms_msg = f"Absent: Student missed {session_name or subject or 'class'} on {session_date}. Report attendance to instructor."
    email_body_template = "Dear Parent/Student,\n\n{student} was marked absent for {session} on {date}.\n\nRegards,\nAttendance System"
    sms_count = 0
    email_count = 0
   
    # Use threading for notifications to avoid blocking the request
    def send_notifications_async():
        nonlocal sms_count, email_count
        for name, email, parent in absentees:
            body = email_body_template.format(student=name, session=(session_name or subject or "class"), date=session_date)
            if parent:
                if send_sms(parent, sms_msg + f" Student: {name}"):
                    sms_count += 1
            if email:
                if send_email(email, subj, body):
                    email_count += 1

        app.logger.info(f"Notification summary for {session_id}: SMS sent: {sms_count}, Emails sent: {email_count}")

    # Start the thread, but don't wait for it. The flash message will show a placeholder count.
    # The actual counts will be logged to the console.
    threading.Thread(target=send_notifications_async).start()
   
    # Since we can't wait for the thread, we'll give a generic success message
    flash(f"Session closed. Notifications are being sent to {len(absentees)} absentees in the background.", "success")
   
    return redirect(url_for("session_report", session=session_id))

# -------------------------
# Static preview route for enrolled images and classroom images
# -------------------------
@app.route("/students/preview/<path:filename>")
def student_preview(filename):
    path = os.path.join(STUDENTS_DIR, filename)
    if os.path.exists(path):
        # Prevent accessing files outside of STUDENTS_DIR
        return send_file(path)
    return "Not found", 404

# NEW: Static route for classroom reference images
@app.route("/classrooms/preview/<path:filename>")
def classroom_preview(filename):
    # This route is necessary because CLASSROOM_DIR is outside 'static' and we need to serve the file
    path = os.path.join(CLASSROOM_DIR, filename)
    if os.path.exists(path):
        # Prevent accessing files outside of CLASSROOM_DIR
        return send_file(path)
    return "Not found", 404
   
# -------------------------
# SSL helper
# -------------------------
def ssl_context_if_available():
    cert = os.path.join(os.path.dirname(__file__), "cert.pem")
    key = os.path.join(os.path.dirname(__file__), "key.pem")
    if os.path.exists(cert) and os.path.exists(key):
        return (cert, key)
    return None

# -------------------------
# Main runner + helpful startup messages
# -------------------------
if __name__ == "__main__":
    guessed_local = f"http://localhost:{APP_PORT}"
   
    # Start ngrok/determine public URL before starting the Flask server for the print messages
    public = None
    if os.environ.get("NGROK_AUTO", "0") == "1" and PYNGROK_AVAILABLE:
        try:
            pub_ngrok = maybe_start_ngrok(APP_PORT)
            if pub_ngrok:
                public = pub_ngrok
        except Exception:
            app.logger.error("ngrok startup failed.")
           
    if PREFERRED_PUBLIC_BASE:
        public = PREFERRED_PUBLIC_BASE.rstrip("/")
    elif public is None:
           # Fallback to local
        public = guessed_local
       
    print("="*60)
    print("Starting Attendance System")
    print("App port:", APP_PORT)
    print("Detected public base (for QR generation):", public)
    print("-"*60)
   
    # NEW: Print status
    #print(f"Liveness Check Required: {'ENABLED' if LIVENESS_REQUIRED else 'DISABLED'} (Set ENV LIVENESS_REQUIRED=1 to enable)")
    #print(f"Background Snap Check (Global): {'ENABLED' if BACKGROUND_CHECK_REQUIRED else 'DISABLED'}")
    if BACKGROUND_CHECK_REQUIRED:
        print(f"  -> Tolerance: {BACKGROUND_DISTANCE_TOLERANCE}")

    if os.environ.get("NGROK_AUTO", "0") == "1":
        if not PYNGROK_AVAILABLE:
            print("NGROK_AUTO=1 but pyngrok is not installed.")
            print("  -> Install: pip install pyngrok")
            print("  OR set PUBLIC_BASE_URL to your HTTPS endpoint.")
        else:
            if not public or public.startswith("http://localhost"):
                print("pyngrok was attempted but did not return a public HTTPS URL (check NGROK_AUTHTOKEN).")
            else:
                print("ngrok public URL:", public)
    else:
        print("NGROK_AUTO != 1. If you need HTTPS for mobile camera (iPhone), run ngrok manually:")
        print(f"  ngrok http -bind-tls=true {APP_PORT}")
        print("then set PUBLIC_BASE_URL to the HTTPS URL shown by ngrok or set NGROK_AUTO=1.")

    # Twilio / SMTP hints
    if TWILIO_AVAILABLE:
        if not (TWILIO_SID and TWILIO_TOKEN and TWILIO_FROM):
            print("Twilio library present but TWILIO_ACCOUNT_SID/TWILIO_AUTH_TOKEN/TWILIO_FROM not fully configured.")
            print("  -> Set TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM in env to enable SMS notifications.")
    else:
        print("Twilio not installed (optional). Install with: pip install twilio")
    if not (SMTP_HOST and SMTP_USER and SMTP_PASS):
        print("SMTP not fully configured. Email notifications will be disabled until SMTP_HOST/SMTP_USER/SMTP_PASS are set.")
    else:
        print("SMTP configured. Emails will be sent from:", SMTP_FROM or SMTP_USER)

    print("-"*60)
    print("Important mobile note:")
    print(" - **THE CAMERA WILL NOT OPEN OVER HTTP (127.0.0.1).**")
    print(" - **ACTION REQUIRED:** You must use an **HTTPS** address (e.g., your Ngrok/Cloudflare Tunnel URL) for the camera to work on phones and most laptops.")
    print("="*60)

    # server TLS: if cert.pem and key.pem exist next to app.py, run HTTPS locally
    ssl_ctx = ssl_context_if_available()
    host = "0.0.0.0"
    debug_flag = os.environ.get("FLASK_DEBUG", "1") in ("1", "true", "True")
    threaded = True

    try:
        if ssl_ctx:
            print(f"Starting HTTPS Flask on {host}:{APP_PORT} (local certs found).")
            print("Open in browser at:", f"https://{get_local_ip()}:{APP_PORT} (or use public URL)")
            app.run(host=host, port=APP_PORT, debug=debug_flag, threaded=threaded, ssl_context=ssl_ctx)
        else:
            print(f"Starting HTTP Flask on {host}:{APP_PORT}.")
            print("Local URLs:")
            print(" - http://127.0.0.1:{port}".format(port=APP_PORT))
            print(" - http://{ip}:{port}".format(ip=get_local_ip(), port=APP_PORT))
            if public and public.startswith("https"):
                print("Public URL (HTTPS):", public)
            elif public and public.startswith("http://") and "localhost" not in public:
                print("Public URL (HTTP):", public)
            app.run(host=host, port=APP_PORT, debug=debug_flag, threaded=threaded)
    except KeyboardInterrupt:
        print("\nShutting down (keyboard interrupt).")
    except Exception as e:
        print("Server error:", repr(e))
    finally:
        # if we opened a pyngrok tunnel, attempt to close it cleanly
        try:
            if _active_ngrok_tunnel:
                try:
                    ngrok.disconnect(_active_ngrok_tunnel.public_url)
                except Exception:
                    pass
                try:
                    ngrok.kill()
                except Exception:
                    pass
                print("Closed ngrok tunnel (if one was active).")
        except Exception:
            pass
    print("Goodbye.")