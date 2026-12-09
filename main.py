"""실행: python main.py 또는 python main.py --demo"""

import argparse
import ctypes
import os
import sys
import tkinter as tk

from partition_copy.app import CopyApp


def main():
    parser = argparse.ArgumentParser(description="이동식 저장장치 파티션 복사 프로그램")
    parser.add_argument("--demo", action="store_true", help="임시 파일만 사용하는 안전한 데모")
    args = parser.parse_args()
    if os.name == "nt":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (OSError, AttributeError):
            pass
    root = tk.Tk()
    CopyApp(root, demo=args.demo)
    root.mainloop()


if __name__ == "__main__":
    main()
