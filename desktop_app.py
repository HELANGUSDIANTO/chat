import threading
import webview
from app import app, socketio

def jalankan_server():
    # Jalankan server SocketIO di background (tanpa munculin log di terminal)
    socketio.run(app, host='127.0.0.1', port=5002, debug=False, use_reloader=False)

if __name__ == '__main__':
    # 1. Jalankan server Flask di thread terpisah
    server_thread = threading.Thread(target=jalankan_server)
    server_thread.daemon = True
    server_thread.start()

    # 2. Buka jendela aplikasi desktop
    webview.create_window(
        title='Fake WhatsApp ❤️', 
        url='http://127.0.0.1:5002', 
        width=450, 
        height=700,
        resizable=True
    )
    webview.start()