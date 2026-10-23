"""Small macOS receiver window; no adaptation credentials or device access."""
from pathlib import Path
import socket
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import subprocess
import sys

from log_receiver import ReceiverStore, create_server, receiver_token


def local_address():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(('192.0.2.1', 9))  # Route lookup only; no packet sent.
            return sock.getsockname()[0]
    except OSError:
        return '127.0.0.1'


class ReceiverApp:
    def __init__(self, root):
        self.root = root
        self.server = None
        self.store = None
        self.token = ''
        self.folder = tk.StringVar(value=str(Path.home()/'Documents/APK-Tool-Received'))
        self.port = tk.StringVar(value='8766')
        self.address = tk.StringVar(value='启动后显示同事需要填写的接收地址')
        self.status = tk.StringVar(value='尚未启动；日志保存在所选目录，不影响适配后台')
        root.title('APK Tool 日志接收端')
        root.geometry('720x330')
        body = ttk.Frame(root, padding=18)
        body.pack(fill='both', expand=True)
        ttk.Label(body, text='接收同一局域网内客户端的适配日志与执行报告').pack(anchor='w', pady=(0,12))
        row = ttk.Frame(body)
        row.pack(fill='x')
        ttk.Label(row, text='保存目录：').pack(side='left')
        self.folder_entry = ttk.Entry(row, textvariable=self.folder)
        self.folder_entry.pack(side='left', fill='x', expand=True)
        ttk.Button(row, text='选择', command=self.choose_folder).pack(side='left', padx=5)
        row = ttk.Frame(body)
        row.pack(fill='x', pady=10)
        ttk.Label(row, text='监听端口：').pack(side='left')
        self.port_entry = ttk.Entry(row, textvariable=self.port, width=8)
        self.port_entry.pack(side='left')
        self.start_button = ttk.Button(row, text='启动接收', command=self.start)
        self.start_button.pack(side='left', padx=12)
        ttk.Button(row, text='停止接收', command=self.stop).pack(side='left')
        ttk.Entry(body, textvariable=self.address, state='readonly').pack(fill='x', pady=8)
        row = ttk.Frame(body)
        row.pack(fill='x', pady=8)
        ttk.Button(row, text='复制接收地址', command=lambda:self.copy(self.address.get())).pack(side='left')
        ttk.Button(row, text='复制接入密钥', command=lambda:self.copy(self.token) if self.token else None).pack(side='left', padx=8)
        ttk.Button(row, text='打开日志目录', command=self.open_folder).pack(side='left')
        ttk.Label(body, textvariable=self.status, wraplength=670).pack(anchor='w', pady=12)
        root.protocol('WM_DELETE_WINDOW', self.close)
        self.poll_id = root.after(1000, self.poll)

    def copy(self, value):
        self.root.clipboard_clear()
        self.root.clipboard_append(value)

    def choose_folder(self):
        if self.server:
            return messagebox.showinfo('正在接收', '请先停止接收，再修改目录。', parent=self.root)
        folder = filedialog.askdirectory(parent=self.root)
        if folder:
            self.folder.set(folder)

    def open_folder(self):
        folder = Path(self.folder.get()).expanduser()
        if folder.is_dir() and sys.platform == 'darwin':
            subprocess.Popen(['open', str(folder)])

    def start(self):
        if self.server:
            return
        try:
            port = int(self.port.get())
            if not 1024 <= port <= 65535:
                raise ValueError('端口应在 1024～65535 之间')
            folder = Path(self.folder.get()).expanduser()
            self.token = receiver_token(folder)
            store = ReceiverStore(folder/'runs')
            server = create_server(('0.0.0.0', port), store, self.token)
        except (OSError, ValueError) as exc:
            return messagebox.showerror('无法启动', str(exc), parent=self.root)
        self.store, self.server = store, server
        threading.Thread(target=server.serve_forever, daemon=True, name='log-receiver').start()
        self.address.set(f'http://{local_address()}:{port}')
        self.start_button.config(state='disabled')
        self.folder_entry.config(state='disabled')
        self.port_entry.config(state='disabled')
        self.status.set('正在接收；请保持电脑在线，并允许 macOS 防火墙的入站连接。')

    def stop(self):
        server, self.server = self.server, None
        if server:
            threading.Thread(target=lambda:(server.shutdown(), server.server_close()), daemon=True).start()
        self.start_button.config(state='normal')
        self.folder_entry.config(state='normal')
        self.port_entry.config(state='normal')
        self.status.set('已停止接收；客户端未发送的日志将继续缓存在各自电脑。')

    def poll(self):
        if self.server and self.store:
            self.status.set(f'正在接收｜本次新收 {self.store.received} 份，重复确认 {self.store.duplicates} 份｜目录占用 {self.store.used_bytes/1024/1024:.1f} MiB（上限 10 GiB）')
        self.poll_id = self.root.after(1000, self.poll)

    def close(self):
        self.root.after_cancel(self.poll_id)
        self.stop()
        self.root.destroy()


def main():
    root = tk.Tk()
    ReceiverApp(root)
    root.mainloop()


if __name__ == '__main__':
    main()
