from gevent import monkey
monkey.patch_all()
from flask import Flask, render_template, request, make_response, jsonify, send_from_directory
from flask_socketio import SocketIO, send, emit
import sqlite3
import os
from datetime import datetime
import pytz
from werkzeug.utils import secure_filename
import uuid
from pywebpush import webpush, WebPushException
import json

VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY', 'BGbN60JkWvNjmY1wqZdialidyDl5UC23gDIkWM0bTZtUzdAYGWILscSPdC682CXg8av5aUOElDSbaN6cbNvEsrc')
VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY', '')
VAPID_CLAIMS = {"sub": "mailto:helangusdianto@gmail.com"} 

app = Flask(__name__)
app.config['SECRET_KEY'] = 'rahasia_kita_berdua'

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# DATA_DIR: arahkan ke volume Railway (mis. /data) agar database & foto tidak hilang saat deploy
DATA_DIR = os.environ.get('DATA_DIR', BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, 'chat_v3.db')

UPLOAD_FOLDER = os.path.join(DATA_DIR, 'uploads') if os.environ.get('DATA_DIR') else os.path.join(BASE_DIR, 'static', 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 5 * 1024 * 1024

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
    ringkas = isi if tipe == 'teks' else "📷 Mengirim foto"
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
def kirim_push_ke_semua(pengirim, isi, lewati=()):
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
                    "title": f"Pesan baru dari {pengirim}",
                    "body": isi if jumlah <= 1 else f"{jumlah} pesan baru · {isi}",
                    "icon": "/static/icon-192.png",
                    "badge": "/static/icon-192.png",
                    "tag": f"chat-{pengirim}",
                    "unread": jumlah,
                    "url": "/"
                }),
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims=VAPID_CLAIMS
            )
            print(f"✅ Push terkirim ke {nama}")
        except WebPushException as e:
            print(f"❌ Gagal kirim push ke {nama}: {e}")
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

# --- TYPING ---
@socketio.on('typing')
def handle_typing(data):
    emit('typing', data, broadcast=True, include_self=False)

@socketio.on('stop_typing')
def handle_stop_typing():
    emit('stop_typing', broadcast=True, include_self=False)

# --- ADMIN ---
ADMIN_PIN = "123456"

@app.route('/admin-chat', methods=['GET', 'POST'])
def admin_chat():
    if request.method == 'POST' and 'login' in request.form:
        if request.form['pin'] == ADMIN_PIN:
            resp = make_response(render_template('admin_chat.html', login_sukses=True))
            resp.set_cookie('admin_chat_login', 'true', max_age=3600)
            return resp
        else:
            return render_template('admin_chat.html', login_sukses=False, error="PIN Salah!")

    if request.cookies.get('admin_chat_login') == 'true':
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("SELECT id, pengirim, isi, waktu FROM pesan ORDER BY id DESC")
        rows = c.fetchall()
        conn.close()
        return render_template('admin_chat.html', login_sukses=True, data_chat=rows)

    return render_template('admin_chat.html', login_sukses=False)

@app.route('/admin-hapus-chat/<int:id_chat>', methods=['POST'])
def admin_hapus_chat(id_chat):
    if request.cookies.get('admin_chat_login') == 'true':
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("DELETE FROM pesan WHERE id = ?", (id_chat,))
        conn.commit()
        conn.close()
        return jsonify({'status': 'ok', 'message': 'Pesan berhasil dihapus'})
    return jsonify({'status': 'error', 'message': 'Akses ditolak'}), 403

@app.route('/admin-hapus-semua-chat', methods=['POST'])
def admin_hapus_semua_chat():
    if request.cookies.get('admin_chat_login') == 'true':
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("DELETE FROM pesan")
        conn.commit()
        conn.close()
        return jsonify({'status': 'ok', 'message': 'Semua pesan berhasil dihapus'})
    return jsonify({'status': 'error', 'message': 'Akses ditolak'}), 403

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
            INSERT OR REPLACE INTO push_subscriptions (nama, endpoint, p256dh, auth)
            VALUES (?, ?, ?, ?)
        ''', (nama, endpoint, p256dh, auth))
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
