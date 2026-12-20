from gevent import monkey
monkey.patch_all()
from flask import Flask, render_template, request, jsonify, send_from_directory, session, make_response
from flask_socketio import SocketIO, send, emit
import sqlite3
import os
from datetime import datetime
import pytz
from werkzeug.utils import secure_filename
import uuid
from pywebpush import webpush, WebPushException
import json
import hmac
import secrets
import time

VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY', 'BGbN60JkWvNjmY1wqZdialidyDl5UC23gDIkWM0bTZtUzdAYGWILscSPdC682CXg8av5aUOElDSbaN6cbNvEsrc')
VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY', '')
VAPID_CLAIMS = {"sub": "mailto:helangusdianto@gmail.com"} 

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# DATA_DIR: arahkan ke volume Railway (mis. /data) agar database & foto tidak hilang saat deploy
DATA_DIR = os.environ.get('DATA_DIR', BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, 'chat_v3.db')

def muat_secret_key():
    """SECRET_KEY dari env; jika tidak ada, buat acak sekali dan simpan di DATA_DIR agar sesi tetap valid setelah restart."""
    dari_env = os.environ.get('SECRET_KEY')
    if dari_env:
        return dari_env
    path = os.path.join(DATA_DIR, '.secret_key')
    try:
        with open(path) as f:
            kunci = f.read().strip()
            if kunci:
                return kunci
    except OSError:
        pass
    kunci = secrets.token_hex(32)
    try:
        with open(path, 'w') as f:
            f.write(kunci)
        os.chmod(path, 0o600)
    except OSError:
        pass
    return kunci

app.config['SECRET_KEY'] = muat_secret_key()
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = bool(os.environ.get('RAILWAY_ENVIRONMENT'))
app.config['PERMANENT_SESSION_LIFETIME'] = 3600

UPLOAD_FOLDER = os.path.join(DATA_DIR, 'uploads') if os.environ.get('DATA_DIR') else os.path.join(BASE_DIR, 'static', 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 12 * 1024 * 1024

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS pesan (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pengirim TEXT,
            isi TEXT,
            waktu TEXT,
            status_baca INTEGER DEFAULT 0,
            tipe TEXT DEFAULT 'teks'
        )
    ''')
    # Tabel untuk menyimpan push subscription
    c.execute('''
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nama TEXT,
            endpoint TEXT UNIQUE,
            p256dh TEXT,
            auth TEXT
        )
    ''')
    # Migrasi: kolom untuk balas, edit, hapus, dan id klien (anti dobel saat kirim ulang)
    c.execute("PRAGMA table_info(pesan)")
    kolom = {row[1] for row in c.fetchall()}
    if 'balas_id' not in kolom:
        c.execute("ALTER TABLE pesan ADD COLUMN balas_id INTEGER")
    if 'diedit' not in kolom:
        c.execute("ALTER TABLE pesan ADD COLUMN diedit INTEGER DEFAULT 0")
    if 'dihapus' not in kolom:
        c.execute("ALTER TABLE pesan ADD COLUMN dihapus INTEGER DEFAULT 0")
    if 'klien_id' not in kolom:
        c.execute("ALTER TABLE pesan ADD COLUMN klien_id TEXT")
    c.execute("PRAGMA table_info(push_subscriptions)")
    kolom_sub = {row[1] for row in c.fetchall()}
    for nama_kolom in ('terakhir_daftar', 'terakhir_push', 'hasil_push'):
        if nama_kolom not in kolom_sub:
            c.execute(f"ALTER TABLE push_subscriptions ADD COLUMN {nama_kolom} TEXT")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_pesan_klien_id ON pesan(klien_id) WHERE klien_id IS NOT NULL")
    conn.commit()
    conn.close()

init_db()

JUMLAH_PER_HALAMAN = 50
PESAN_KOLOM = "id, pengirim, isi, waktu, status_baca, tipe, balas_id, diedit, dihapus, klien_id"

def baris_ke_dict(conn, r):
    """Ubah satu baris tabel pesan menjadi dict untuk dikirim ke klien."""
    d = {
        'id': r[0], 'pengirim': r[1], 'isi': '' if r[8] else r[2], 'waktu': r[3],
        'status_baca': r[4], 'tipe': r[5], 'diedit': r[7], 'dihapus': r[8],
        'klien_id': r[9], 'balas': None,
    }
    if r[6]:
        b = conn.execute("SELECT id, pengirim, isi, tipe, dihapus FROM pesan WHERE id = ?", (r[6],)).fetchone()
        if b:
            d['balas'] = {'id': b[0], 'pengirim': b[1], 'isi': '' if b[4] else b[2], 'tipe': b[3], 'dihapus': b[4]}
    return d

def ambil_pesan(sebelum_id=None):
    """Ambil sampai 50 pesan terakhir (atau yang lebih lama dari sebelum_id), urut lama ke baru."""
    conn = sqlite3.connect(DB_PATH)
    if sebelum_id:
        rows = conn.execute(f"SELECT {PESAN_KOLOM} FROM pesan WHERE id < ? ORDER BY id DESC LIMIT ?",
                            (sebelum_id, JUMLAH_PER_HALAMAN + 1)).fetchall()
    else:
        rows = conn.execute(f"SELECT {PESAN_KOLOM} FROM pesan ORDER BY id DESC LIMIT ?",
                            (JUMLAH_PER_HALAMAN + 1,)).fetchall()
    ada_lagi = len(rows) > JUMLAH_PER_HALAMAN
    rows = rows[:JUMLAH_PER_HALAMAN][::-1]
    hasil = [baris_ke_dict(conn, r) for r in rows]
    conn.close()
    return hasil, ada_lagi

socketio = SocketIO(app, cors_allowed_origins="*", async_mode='gevent')

# ONLINE USERS
online_users = {}   # { sid: nama }
aktif_users = set()  # sid yang sedang membuka chat (layar terlihat & fokus)
last_seen = {}      # { nama: "HH:MM" }
# Privasi: siapa yang boleh melihat last seen orang lain
CAN_VIEW_LAST_SEEN = {"toni"}   # hanya toni yang boleh lihat last seen

@app.route('/static/uploads/<path:filename>')
def serve_upload(filename):
    return send_from_directory(UPLOAD_FOLDER, filename)

@app.route('/sw.js')
def service_worker():
    # Disajikan dari root agar scope-nya '/' (kalau dari /static/ scope-nya hanya /static/)
    resp = make_response(send_from_directory(os.path.join(BASE_DIR, 'static'), 'sw.js'))
    resp.headers['Content-Type'] = 'application/javascript'
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['Service-Worker-Allowed'] = '/'
    return resp

@app.route('/')
def index():
    return render_template('index.html')

# --- CONNECT ---
@socketio.on('connect')
def handle_connect():
    # Riwayat diminta klien lewat 'minta_history' (per halaman)
    pass

@socketio.on('minta_history')
def handle_minta_history(data=None):
    sebelum_id = (data or {}).get('sebelum_id') if isinstance(data, dict) else None
    pesan, ada_lagi = ambil_pesan(sebelum_id)
    emit('load_history', {'pesan': pesan, 'ada_lagi': ada_lagi, 'tambahan': bool(sebelum_id)})

# --- USER ONLINE ---
@socketio.on('user_online')
def handle_user_online(data):
    nama = data.get('nama')
    if not nama:
        return

    online_users[request.sid] = nama
    print(f"🟢 {nama} ONLINE")

    # Panggilan yang masih berdering (mis. penerima baru membuka aplikasi dari notifikasi)
    if panggilan and panggilan['status'] == 'berdering' and panggilan['penelpon'] != nama:
        emit('call_incoming', {'dari': panggilan['penelpon']})

    # Broadcast status online ke semua
    emit('update_status', {'nama': nama, 'status': 'online'}, broadcast=True)

    # Kirim last_seen hanya ke user yang berhak
    last_seen_lawan = {k: v for k, v in last_seen.items() if k != nama}
    for sid, nm in online_users.items():
        if nm in CAN_VIEW_LAST_SEEN:
            emit('update_last_seen', last_seen_lawan, to=sid)

def tandai_dibaca(nama):
    """Tandai pesan dari orang lain sebagai dibaca oleh `nama`, lalu kabari pengirimnya."""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT DISTINCT pengirim FROM pesan WHERE pengirim != ? AND status_baca = 0", (nama,))
    pengirim_list = [row[0] for row in c.fetchall()]
    c.execute("UPDATE pesan SET status_baca = 1 WHERE pengirim != ? AND status_baca = 0", (nama,))
    conn.commit()
    conn.close()
    for pengirim in pengirim_list:
        emit('pesan_telah_dibaca', {'untuk': pengirim}, broadcast=True)

# --- CHAT SEDANG DIBUKA / DITUTUP ---
@socketio.on('status_aktif')
def handle_status_aktif(data):
    nama = online_users.get(request.sid)
    if not nama:
        return
    if data.get('aktif'):
        aktif_users.add(request.sid)
        tandai_dibaca(nama)
    else:
        aktif_users.discard(request.sid)

@socketio.on('tandai_dibaca')
def handle_tandai_dibaca():
    nama = online_users.get(request.sid)
    if nama and request.sid in aktif_users:
        tandai_dibaca(nama)

# --- DISCONNECT ---
@socketio.on('disconnect')
def handle_disconnect():
    nama = online_users.pop(request.sid, None)
    aktif_users.discard(request.sid)
    akhiri_panggilan_jika_terlibat(request.sid, 'terputus')
    if nama:
        print(f"🔴 {nama} OFFLINE")
        tz_jakarta = pytz.timezone('Asia/Jakarta')
        jam = datetime.now(tz_jakarta).strftime("%H:%M")
        last_seen[nama] = jam

        # Broadcast status offline ke semua (tanpa last_seen)
        emit('update_status', {'nama': nama, 'status': 'offline'}, broadcast=True)

        # Kirim last_seen hanya ke user yang berhak
        last_seen_lawan = {k: v for k, v in last_seen.items() if k != nama}
        for sid, nm in online_users.items():
            if nm in CAN_VIEW_LAST_SEEN:
                emit('update_last_seen', last_seen_lawan, to=sid)

# --- MINTA STATUS ---
@socketio.on('minta_status')
def handle_minta_status(data):
    nama = data.get('nama')
    if not nama:
        return

    # Kirim status online lawan chat (siapa saja boleh lihat online)
    for sid, nm in online_users.items():
        if nm != nama:
            emit('update_status', {'nama': nm, 'status': 'online'}, to=request.sid)

    # Kirim last_seen HANYA jika user berhak
    if nama in CAN_VIEW_LAST_SEEN:
        last_seen_lawan = {k: v for k, v in last_seen.items() if k != nama}
        emit('update_last_seen', last_seen_lawan, to=request.sid)

# --- PESAN MASUK ---
@socketio.on('message')
def handle_message(data):
    tz_jakarta = pytz.timezone('Asia/Jakarta')
    waktu_sekarang = datetime.now(tz_jakarta).strftime("%Y-%m-%d %H:%M")
    pengirim = data.get('pengirim')
    isi = data.get('isi')
    tipe = data.get('tipe', 'teks')
    if tipe not in ('teks', 'gambar', 'suara'):
        return {'status': 'error'}
    if tipe != 'teks' and (not isinstance(isi, str) or os.path.basename(isi) != isi):
        return {'status': 'error'}
    balas_id = data.get('balas_id')
    klien_id = data.get('klien_id')

    if not pengirim or not isi:
        return {'status': 'error'}

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    # Kirim ulang dari klien (ack hilang): jangan simpan dua kali
    if klien_id:
        ada = c.execute("SELECT id FROM pesan WHERE klien_id = ?", (klien_id,)).fetchone()
        if ada:
            conn.close()
            return {'status': 'ok', 'id': ada[0], 'klien_id': klien_id}

    # Dibaca langsung hanya jika lawan chat sedang membuka chat (bukan sekadar online)
    penerima_aktif = any(online_users.get(sid) != pengirim for sid in aktif_users if sid in online_users)
    status_awal = 1 if penerima_aktif else 0

    c.execute("INSERT INTO pesan (pengirim, isi, waktu, status_baca, tipe, balas_id, klien_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
              (pengirim, isi, waktu_sekarang, status_awal, tipe, balas_id, klien_id))
    pesan_id = c.lastrowid
    conn.commit()
    row = c.execute(f"SELECT {PESAN_KOLOM} FROM pesan WHERE id = ?", (pesan_id,)).fetchone()
    payload = baris_ke_dict(conn, row)
    conn.close()

    emit('message', payload, broadcast=True)

    # Push hanya ke yang tidak sedang membuka chat
    nama_aktif = {online_users[sid] for sid in aktif_users if sid in online_users}
    ringkas = isi if tipe == 'teks' else ("🎤 Pesan suara" if tipe == 'suara' else "📷 Mengirim foto")
    kirim_push_ke_semua(pengirim, ringkas, lewati=nama_aktif)
    return {'status': 'ok', 'id': pesan_id, 'klien_id': klien_id}

# --- HAPUS PESAN (milik sendiri) ---
@socketio.on('hapus_pesan')
def handle_hapus_pesan(data):
    pesan_id = data.get('id')
    nama = online_users.get(request.sid)
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT pengirim FROM pesan WHERE id = ?", (pesan_id,)).fetchone()
    if not row or row[0] != nama:
        conn.close()
        return {'status': 'error'}
    conn.execute("UPDATE pesan SET dihapus = 1, isi = '' WHERE id = ?", (pesan_id,))
    conn.commit()
    conn.close()
    emit('pesan_dihapus', {'id': pesan_id}, broadcast=True)
    return {'status': 'ok'}

# --- EDIT PESAN (teks milik sendiri) ---
@socketio.on('edit_pesan')
def handle_edit_pesan(data):
    pesan_id = data.get('id')
    isi_baru = (data.get('isi') or '').strip()
    nama = online_users.get(request.sid)
    if not isi_baru:
        return {'status': 'error'}
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT pengirim, tipe, dihapus FROM pesan WHERE id = ?", (pesan_id,)).fetchone()
    if not row or row[0] != nama or row[1] != 'teks' or row[2]:
        conn.close()
        return {'status': 'error'}
    conn.execute("UPDATE pesan SET isi = ?, diedit = 1 WHERE id = ?", (isi_baru, pesan_id))
    conn.commit()
    conn.close()
    emit('pesan_diedit', {'id': pesan_id, 'isi': isi_baru}, broadcast=True)
    return {'status': 'ok'}

# --- FUNGSI KIRIM PUSH KE SEMUA SUBSCRIBER ---
def waktu_jakarta():
    return datetime.now(pytz.timezone('Asia/Jakarta')).strftime("%Y-%m-%d %H:%M")

def catat_hasil_push(endpoint, hasil):
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("UPDATE push_subscriptions SET terakhir_push = ?, hasil_push = ? WHERE endpoint = ?",
                     (waktu_jakarta(), hasil[:200], endpoint))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Gagal mencatat hasil push: {e}")

def kirim_push_ke_semua(pengirim, isi, lewati=(), judul=None, tag=None):
    """Kirim push ke semua subscriber kecuali pengirim dan yang sedang membuka chat."""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "SELECT nama, endpoint, p256dh, auth FROM push_subscriptions WHERE nama != ?",
        (pengirim,)
    )
    subs = c.fetchall()
    belum_dibaca = {}
    for nama in {s[0] for s in subs}:
        belum_dibaca[nama] = c.execute(
            "SELECT COUNT(*) FROM pesan WHERE pengirim != ? AND status_baca = 0 AND dihapus = 0", (nama,)
        ).fetchone()[0]
    conn.close()

    for nama, endpoint, p256dh, auth in subs:
        if nama in lewati:
            continue
        jumlah = belum_dibaca.get(nama, 1) or 1
        try:
            webpush(
                subscription_info={
                    "endpoint": endpoint,
                    "keys": {"p256dh": p256dh, "auth": auth}
                },
                data=json.dumps({
                    "title": judul or f"Pesan baru dari {pengirim}",
                    "body": isi if (judul or jumlah <= 1) else f"{jumlah} pesan baru · {isi}",
                    "icon": "/static/icon-192.png",
                    "badge": "/static/icon-192.png",
                    "tag": tag or f"chat-{pengirim}",
                    "unread": jumlah,
                    "url": "/"
                }),
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims=VAPID_CLAIMS
            )
            catat_hasil_push(endpoint, "ok")
            print(f"✅ Push terkirim ke {nama}")
        except WebPushException as e:
            print(f"❌ Gagal kirim push ke {nama}: {e}")
            kode = e.response.status_code if e.response is not None else '-'
            catat_hasil_push(endpoint, f"gagal ({kode})")
            # Hapus subscription yang sudah expired (404/410)
            if e.response is not None and e.response.status_code in [404, 410]:
                conn = sqlite3.connect(DB_PATH)
                c = conn.cursor()
                c.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
                conn.commit()
                conn.close()
                print(f"🗑️ Subscription {nama} dihapus (expired)")
        except Exception as e:
            print(f"❌ Error push ke {nama}: {e}")
            catat_hasil_push(endpoint, f"error: {type(e).__name__}")

# --- TELEPON SUARA (signaling WebRTC; suara lewat peer-to-peer, bukan lewat server) ---
panggilan = None  # {'penelpon','penelpon_sid','penerima_sid','status': 'berdering'|'aktif','id'}
DERING_DETIK = 45

def sid_lawan(nama):
    return [sid for sid, nm in online_users.items() if nm != nama]

def akhiri_panggilan(alasan, kecuali=None):
    global panggilan
    p = panggilan
    panggilan = None
    if not p:
        return
    target = {p['penelpon_sid'], p.get('penerima_sid')}
    if p['status'] == 'berdering':
        target |= set(sid_lawan(p['penelpon']))
    for sid in target:
        if sid and sid != kecuali:
            socketio.emit('call_ended', {'alasan': alasan}, to=sid)

def akhiri_panggilan_jika_terlibat(sid, alasan):
    p = panggilan
    if not p:
        return
    if sid == p['penelpon_sid'] or sid == p.get('penerima_sid'):
        akhiri_panggilan(alasan, kecuali=sid)

def batas_dering(id_panggilan):
    socketio.sleep(DERING_DETIK)
    if panggilan and panggilan['id'] == id_panggilan and panggilan['status'] == 'berdering':
        akhiri_panggilan('tidak_dijawab')

@socketio.on('call_invite')
def handle_call_invite(data=None):
    global panggilan
    nama = online_users.get(request.sid)
    if not nama:
        return {'status': 'error'}
    if panggilan:
        return {'status': 'sibuk'}
    panggilan = {'id': uuid.uuid4().hex, 'penelpon': nama, 'penelpon_sid': request.sid,
                 'penerima_sid': None, 'status': 'berdering'}
    for sid in sid_lawan(nama):
        emit('call_incoming', {'dari': nama}, to=sid)
    nama_aktif = {online_users[s] for s in aktif_users if s in online_users}
    socketio.start_background_task(
        kirim_push_ke_semua, nama, "Ketuk untuk menjawab", nama_aktif,
        f"Panggilan suara dari {nama}", f"call-{nama}")
    socketio.start_background_task(batas_dering, panggilan['id'])
    return {'status': 'ok'}

@socketio.on('call_accept')
def handle_call_accept(data=None):
    p = panggilan
    nama = online_users.get(request.sid)
    if not p or p['status'] != 'berdering' or not nama or nama == p['penelpon']:
        return {'status': 'error'}
    p['status'] = 'aktif'
    p['penerima_sid'] = request.sid
    emit('call_accepted', {}, to=p['penelpon_sid'])
    for sid in sid_lawan(p['penelpon']):
        if sid != request.sid:
            emit('call_taken', {}, to=sid)
    return {'status': 'ok'}

@socketio.on('call_reject')
def handle_call_reject(data=None):
    p = panggilan
    nama = online_users.get(request.sid)
    if p and p['status'] == 'berdering' and nama and nama != p['penelpon']:
        akhiri_panggilan('ditolak')

@socketio.on('call_end')
def handle_call_end(data=None):
    p = panggilan
    if p and request.sid in (p['penelpon_sid'], p.get('penerima_sid')):
        akhiri_panggilan('selesai', kecuali=request.sid)
    elif p and p['status'] == 'berdering' and online_users.get(request.sid) == p['penelpon']:
        akhiri_panggilan('selesai', kecuali=request.sid)

@socketio.on('call_signal')
def handle_call_signal(data):
    p = panggilan
    if not p or p['status'] != 'aktif':
        return
    if request.sid == p['penelpon_sid']:
        tujuan = p['penerima_sid']
    elif request.sid == p['penerima_sid']:
        tujuan = p['penelpon_sid']
    else:
        return
    if tujuan:
        emit('call_signal', data, to=tujuan)

@app.route('/ice-config')
def ice_config():
    servers = [{'urls': 'stun:stun.l.google.com:19302'}]
    turn = os.environ.get('TURN_URL')
    if turn:
        servers.append({'urls': [u.strip() for u in turn.split(',') if u.strip()],
                        'username': os.environ.get('TURN_USERNAME', ''),
                        'credential': os.environ.get('TURN_CREDENTIAL', '')})
    return jsonify({'iceServers': servers})

# --- TYPING ---
@socketio.on('typing')
def handle_typing(data):
    emit('typing', data, broadcast=True, include_self=False)

@socketio.on('stop_typing')
def handle_stop_typing():
    emit('stop_typing', broadcast=True, include_self=False)

# --- ADMIN ---
# PIN dibaca dari environment. Tanpa ADMIN_PIN, login admin dinonaktifkan (tidak ada PIN bawaan).
ADMIN_PIN = os.environ.get('ADMIN_PIN', '')
MAKS_GAGAL = 5
KUNCI_DETIK = 300
gagal_login = {}  # { ip: {'jumlah': n, 'sampai': epoch} }

def ip_klien():
    xff = request.headers.get('X-Forwarded-For', '')
    return (xff.split(',')[0].strip() if xff else request.remote_addr) or '?'

def sisa_kunci(ip):
    info = gagal_login.get(ip)
    if info and info['sampai'] > time.time():
        return int(info['sampai'] - time.time()) + 1
    return 0

def catat_gagal(ip):
    info = gagal_login.setdefault(ip, {'jumlah': 0, 'sampai': 0})
    if info['sampai'] and info['sampai'] <= time.time():
        info['jumlah'], info['sampai'] = 0, 0
    info['jumlah'] += 1
    if info['jumlah'] >= MAKS_GAGAL:
        info['sampai'] = time.time() + KUNCI_DETIK
        info['jumlah'] = 0

def admin_login():
    return session.get('admin') is True

def butuh_admin(fn):
    from functools import wraps
    @wraps(fn)
    def bungkus(*a, **kw):
        if not admin_login():
            return jsonify({'status': 'error', 'message': 'Akses ditolak'}), 401
        return fn(*a, **kw)
    return bungkus

@app.route('/admin-chat', methods=['GET', 'POST'])
def admin_chat():
    if not ADMIN_PIN:
        return render_template('admin_chat.html', login_sukses=False, nonaktif=True), 503
    if request.method == 'POST' and 'login' in request.form:
        ip = ip_klien()
        tunggu = sisa_kunci(ip)
        if tunggu:
            return render_template('admin_chat.html', login_sukses=False,
                                   error=f"Terlalu banyak percobaan. Coba lagi dalam {tunggu} detik."), 429
        pin = request.form.get('pin', '')
        if hmac.compare_digest(pin.encode(), ADMIN_PIN.encode()):
            gagal_login.pop(ip, None)
            session.clear()
            session['admin'] = True
            session.permanent = True
            return render_template('admin_chat.html', login_sukses=True)
        catat_gagal(ip)
        return render_template('admin_chat.html', login_sukses=False, error="PIN salah."), 401
    return render_template('admin_chat.html', login_sukses=admin_login())

@app.route('/admin-keluar', methods=['POST'])
def admin_keluar():
    session.clear()
    return jsonify({'status': 'ok'})

def ukuran_folder(path):
    total = 0
    for akar, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(akar, f))
            except OSError:
                pass
    return total

@app.route('/admin/api/ringkasan')
@butuh_admin
def admin_api_ringkasan():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    hari_ini = waktu_jakarta()[:10]
    total = c.execute("SELECT COUNT(*) FROM pesan").fetchone()[0]
    hari = c.execute("SELECT COUNT(*) FROM pesan WHERE waktu LIKE ?", (hari_ini + '%',)).fetchone()[0]
    foto = c.execute("SELECT COUNT(*) FROM pesan WHERE tipe = 'gambar'").fetchone()[0]
    suara = c.execute("SELECT COUNT(*) FROM pesan WHERE tipe = 'suara'").fetchone()[0]
    dihapus = c.execute("SELECT COUNT(*) FROM pesan WHERE dihapus = 1").fetchone()[0]
    diedit = c.execute("SELECT COUNT(*) FROM pesan WHERE diedit = 1").fetchone()[0]
    per_pengirim = [{'nama': n, 'jumlah': j} for n, j in
                    c.execute("SELECT pengirim, COUNT(*) FROM pesan GROUP BY pengirim ORDER BY COUNT(*) DESC")]
    # Belum dibaca oleh siapa: pesan dari pengirim lain yang status_baca = 0
    belum = [{'dari': n, 'jumlah': j} for n, j in
             c.execute("SELECT pengirim, COUNT(*) FROM pesan WHERE status_baca = 0 AND dihapus = 0 GROUP BY pengirim")]
    subs = c.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0]
    conn.close()
    try:
        ukuran_db = os.path.getsize(DB_PATH)
    except OSError:
        ukuran_db = 0
    return jsonify({
        'total': total, 'hari_ini': hari, 'foto': foto, 'suara': suara, 'dihapus': dihapus, 'diedit': diedit,
        'per_pengirim': per_pengirim, 'belum_dibaca': belum, 'jumlah_langganan': subs,
        'ukuran_db': ukuran_db, 'ukuran_foto': ukuran_folder(UPLOAD_FOLDER),
    })

@app.route('/admin/api/status')
@butuh_admin
def admin_api_status():
    online = {}
    for sid, nama in online_users.items():
        info = online.setdefault(nama, {'nama': nama, 'koneksi': 0, 'chat_terbuka': False})
        info['koneksi'] += 1
        if sid in aktif_users:
            info['chat_terbuka'] = True
    conn = sqlite3.connect(DB_PATH)
    subs = conn.execute(
        "SELECT nama, endpoint, terakhir_daftar, terakhir_push, hasil_push FROM push_subscriptions ORDER BY nama, id"
    ).fetchall()
    conn.close()
    langganan = []
    for nama, endpoint, daftar, push, hasil in subs:
        host = endpoint.split('/')[2] if endpoint and endpoint.count('/') >= 2 else '-'
        langganan.append({'nama': nama, 'layanan': host, 'terakhir_daftar': daftar,
                          'terakhir_push': push, 'hasil_push': hasil})
    sekarang = set(online)
    terakhir = [{'nama': n, 'jam': j} for n, j in last_seen.items() if n not in sekarang]
    return jsonify({'online': list(online.values()), 'terakhir_dilihat': terakhir, 'langganan': langganan})

@app.route('/admin/api/pesan')
@butuh_admin
def admin_api_pesan():
    q = (request.args.get('q') or '').strip()
    pengirim = (request.args.get('pengirim') or '').strip()
    dari = (request.args.get('dari') or '').strip()
    sampai = (request.args.get('sampai') or '').strip()
    tipe = (request.args.get('tipe') or '').strip()
    try:
        halaman = max(1, int(request.args.get('halaman', 1)))
    except ValueError:
        halaman = 1
    kondisi, param = [], []
    if q:
        kondisi.append("isi LIKE ? ESCAPE '\\'")
        param.append('%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%')
    if pengirim:
        kondisi.append("pengirim = ?"); param.append(pengirim)
    if dari:
        kondisi.append("waktu >= ?"); param.append(dari)
    if sampai:
        kondisi.append("waktu < ?"); param.append(sampai + ' 24')
    if tipe == 'gambar':
        kondisi.append("tipe = 'gambar'")
    elif tipe == 'suara':
        kondisi.append("tipe = 'suara'")
    elif tipe == 'teks':
        kondisi.append("tipe = 'teks'")
    elif tipe == 'dihapus':
        kondisi.append("dihapus = 1")
    elif tipe == 'diedit':
        kondisi.append("diedit = 1")
    where = (" WHERE " + " AND ".join(kondisi)) if kondisi else ""
    conn = sqlite3.connect(DB_PATH)
    total = conn.execute("SELECT COUNT(*) FROM pesan" + where, param).fetchone()[0]
    baris = conn.execute(
        "SELECT id, pengirim, isi, waktu, status_baca, tipe, diedit, dihapus FROM pesan" + where +
        " ORDER BY id DESC LIMIT ? OFFSET ?", param + [JUMLAH_ADMIN, (halaman - 1) * JUMLAH_ADMIN]).fetchall()
    pengirim_ada = [r[0] for r in conn.execute("SELECT DISTINCT pengirim FROM pesan ORDER BY pengirim")]
    conn.close()
    return jsonify({
        'total': total, 'halaman': halaman, 'per_halaman': JUMLAH_ADMIN,
        'pengirim': pengirim_ada,
        'pesan': [{'id': r[0], 'pengirim': r[1], 'isi': r[2], 'waktu': r[3], 'dibaca': bool(r[4]),
                   'tipe': r[5], 'diedit': bool(r[6]), 'dihapus': bool(r[7])} for r in baris],
    })

JUMLAH_ADMIN = 25

@app.route('/admin-hapus-chat/<int:id_chat>', methods=['POST'])
@butuh_admin
def admin_hapus_chat(id_chat):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM pesan WHERE id = ?", (id_chat,))
    conn.commit()
    conn.close()
    return jsonify({'status': 'ok', 'message': 'Pesan berhasil dihapus'})

@app.route('/admin-hapus-semua-chat', methods=['POST'])
@butuh_admin
def admin_hapus_semua_chat():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM pesan")
    conn.commit()
    conn.close()
    return jsonify({'status': 'ok', 'message': 'Semua pesan berhasil dihapus'})

# --- UPLOAD GAMBAR ---
@app.route('/upload-image', methods=['POST'])
def upload_image():
    if 'file' not in request.files:
        return jsonify({'status': 'error', 'message': 'Tidak ada file'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'status': 'error', 'message': 'Nama file kosong'}), 400

    allowed = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
    ext = file.filename.rsplit('.', 1)[-1].lower()
    if ext not in allowed:
        return jsonify({'status': 'error', 'message': 'Format tidak didukung'}), 400

    filename = f"{uuid.uuid4().hex}.{ext}"
    filepath = os.path.join(UPLOAD_FOLDER, filename)
    file.save(filepath)

    return jsonify({'status': 'ok', 'filename': filename})

# --- UPLOAD PESAN SUARA ---
@app.route('/upload-audio', methods=['POST'])
def upload_audio():
    file = request.files.get('file')
    if not file:
        return jsonify({'status': 'error', 'message': 'Tidak ada file'}), 400
    jenis = (file.mimetype or '').split(';')[0].strip().lower()
    ekstensi = {'audio/webm': 'webm', 'audio/ogg': 'ogg', 'audio/mp4': 'm4a', 'audio/x-m4a': 'm4a',
                'audio/mpeg': 'mp3', 'audio/wav': 'wav', 'audio/x-wav': 'wav', 'video/webm': 'webm'}
    ext = ekstensi.get(jenis)
    if not ext:
        return jsonify({'status': 'error', 'message': 'Format audio tidak didukung'}), 400
    filename = f"{uuid.uuid4().hex}.{ext}"
    file.save(os.path.join(UPLOAD_FOLDER, filename))
    return jsonify({'status': 'ok', 'filename': filename})

# --- SIMPAN PUSH SUBSCRIPTION ---
@app.route('/save-subscription', methods=['POST'])
def save_subscription():
    data = request.json
    nama = data.get('nama')
    sub = data.get('subscription')

    if not nama or not sub:
        return jsonify({'status': 'error', 'message': 'Data tidak lengkap'}), 400

    try:
        endpoint = sub.get('endpoint')
        keys = sub.get('keys', {})
        p256dh = keys.get('p256dh')
        auth = keys.get('auth')

        if not endpoint or not p256dh or not auth:
            return jsonify({'status': 'error', 'message': 'Subscription tidak valid'}), 400

        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('''
            INSERT INTO push_subscriptions (nama, endpoint, p256dh, auth, terakhir_daftar)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET
                nama = excluded.nama, p256dh = excluded.p256dh,
                auth = excluded.auth, terakhir_daftar = excluded.terakhir_daftar
        ''', (nama, endpoint, p256dh, auth, waktu_jakarta()))
        conn.commit()
        conn.close()

        return jsonify({'status': 'ok', 'message': 'Subscription disimpan'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

if __name__ == '__main__':
    if os.environ.get('RAILWAY_ENVIRONMENT'):
        print("Running in production mode via Gunicorn")
    else:
        socketio.run(app, debug=False, host='0.0.0.0', port=5002)
