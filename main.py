import multiprocessing
import tkinter as tk
from app_paths import app_data_dir


def create_root():
    return tk.Tk()


def main():
    from gui import APKToolApp

    app_data_dir().mkdir(parents=True, exist_ok=True)
    root = create_root()
    app = APKToolApp(root)
    app.start_background_services()
    root.mainloop()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
