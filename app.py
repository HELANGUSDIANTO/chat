from flask import Flask, render_template, request, make_response, jsonify
from flask_socketio import SocketIO, send, emit
import sqlite3
from datetime import datetime
import os
from datetime import datetime
import pytz 

app = Flask(__name__)
app.config['SECRET_KEY'] = 'rahasia_kita_berdua'

# Dapatkan folder tempat app.py berada
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, 'chat_v2.db')

# Tambahkan baris ini agar database selalu dibuat saat server menyala
def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS pesan (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pengirim TEXT,
            isi TEXT,
            waktu TEXT,
            status_baca INTEGER DEFAULT 0  -- 0: Terkirim, 1: Dibaca
        )
    ''')
    conn.commit()
    conn.close()

# Panggil fungsinya di sini
init_db()

socketio = SocketIO(app, cors_allowed_origins="*", async_mode='gevent')

online_users = {}  

@app.route('/')
def index():
    return render_template('index.html')

# --- FUNGSI AMBIL RIWAYAT CHAT ---
@socketio.on('connect')
def handle_connect():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    # Pastikan SELECT menyertakan status_baca
    c.execute("SELECT pengirim, isi, waktu, status_baca FROM pesan ORDER BY id ASC")
    rows = c.fetchall()
    conn.close()
    
    riwayat = [{'pengirim': r[0], 'isi': r[1], 'waktu': r[2], 'status_baca': r[3]} for r in rows]
    emit('load_history', riwayat)

@socketio.on('user_online')
def handle_user_online(data):
    nama = data.get('nama')
    if nama:
        online_users[request.sid] = nama
        print(f"🟢 {nama} ONLINE")
        
        # Update semua pesan belum dibaca dari orang lain menjadi dibaca
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("UPDATE pesan SET status_baca = 1 WHERE pengirim != ? AND status_baca = 0", (nama,))
        conn.commit()
        conn.close()
        
        # Beri tahu semua orang agar ceklis berubah real-time
        emit('pesan_telah_dibaca', broadcast=True)

@socketio.on('disconnect')
def handle_disconnect():
    nama = online_users.pop(request.sid, None)
    if nama:
        print(f"🔴 {nama} OFFLINE")

@socketio.on('message')
def handle_message(data):
    tz_jakarta = pytz.timezone('Asia/Jakarta')
    waktu_sekarang = datetime.now(tz_jakarta).strftime("%H:%M")
    pengirim = data.get('pengirim')
    isi = data.get('isi')
    
    # Cek apakah ada user lain yang sedang di ruang chat
    daftar_online = list(online_users.values())
    penerima_online = any(nama != pengirim for nama in daftar_online)
    
    status_awal = 1 if penerima_online else 0
    
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("INSERT INTO pesan (pengirim, isi, waktu, status_baca) VALUES (?, ?, ?, ?)", 
              (pengirim, isi, waktu_sekarang, status_awal))
    conn.commit()
    conn.close()

    emit('message', {
        'pengirim': pengirim,
        'isi': isi,
        'waktu': waktu_sekarang,
        'status_baca': status_awal
    }, broadcast=True)

    # 3. KUNCI: Langsung tandai pesan sebagai dibaca oleh penerima (karena online)
    #    Dan kirim sinyal ke pengirim bahwa pesannya sudah dibaca
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("UPDATE pesan SET status_baca = 1 WHERE pengirim != ?", (pengirim,))
    conn.commit()
    conn.close()
    
    # Kirim sinyal ke semua orang (termasuk pengirim) untuk update ceklis
    emit('pesan_telah_dibaca', {'pembaca': pengirim}, broadcast=True)

@socketio.on('pesan_dibaca')
def handle_pesan_dibaca(data):
    pembaca = data.get('pembaca')
    
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    # Hanya update pesan yang BUKAN dari si pembaca
    c.execute("UPDATE pesan SET status_baca = 1 WHERE pengirim != ?", (pembaca,))
    conn.commit()
    conn.close()
    
    # Kirim sinyal ke semua orang, bahwa status baca berubah
    emit('pesan_telah_dibaca', {'pembaca': pembaca}, broadcast=True)


# --- FUNGSI INDIKATOR MENGETIK ---
@socketio.on('typing')
def handle_typing(data):
    # Siarkan ke orang LAIN (bukan pengirimnya) kalau dia sedang mengetik
    emit('typing', data, broadcast=True, include_self=False)

@socketio.on('stop_typing')
def handle_stop_typing():
    emit('stop_typing', broadcast=True, include_self=False)



# ==========================================
# FITUR ADMIN: MENGHAPUS RIWAYAT CHAT
# ==========================================
ADMIN_PIN = "123456" # GANTI PIN INI DENGAN PIN RAHASIAMU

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
        # Pastikan query-nya mengambil semua data
        c.execute("SELECT id, pengirim, isi, waktu FROM pesan ORDER BY id DESC")
        rows = c.fetchall()
        conn.close()
        # Pastikan variabelnya 'data_chat'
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

from flask import send_from_directory

# ... (kode lainnya) ...

@app.route('/static/sw.js')
def serve_sw():
    return send_from_directory('static', 'sw.js', mimetype='application/javascript')

if __name__ == '__main__':
    if os.environ.get('RAILWAY_ENVIRONMENT'):
        print("Running in production mode via Gunicorn")
    else:
        socketio.run(app, debug=True, host='0.0.0.0', port=5002)
