"""Tkinter 화면. 워커는 queue로만 UI와 통신한다."""

from datetime import datetime
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .demo import DemoBackend
from .models import Cancelled, CopyError, human_size, validate_pair
from .windows import WindowsBackend, is_admin, relaunch_as_admin

NAVY = "#14243D"
BLUE = "#2563EB"
BG = "#F3F6FB"
INK = "#17243B"
MUTED = "#65748B"


class ConfirmDialog(tk.Toplevel):
    def __init__(self, parent, source, target, mode):
        super().__init__(parent)
        self.result = False
        self.title("복사 전 최종 확인")
        self.resizable(False, False)
        self.transient(parent)
        self.configure(bg="white")
        frame = ttk.Frame(self, padding=26, style="Card.TFrame")
        frame.pack(fill="both", expand=True)
        title = "데모 복사를 시작할까요?" if source.demo else "대상 디스크의 모든 데이터가 지워집니다"
        ttk.Label(frame, text=title, style="WarnTitle.TLabel").pack(anchor="w")
        ttk.Label(frame, text=f"원본  {source.title}\n대상  {target.title}", style="Card.TLabel", justify="left").pack(anchor="w", pady=(18, 8))
        ttk.Label(frame, text=f"방식  {'섹터 단위 복제' if mode == 'sector' else '데이터 파티션 재생성 + 파일 복사'}", style="Card.TLabel").pack(anchor="w")
        notice = ("임시 테스트 파일만 변경됩니다." if source.demo else
                  f"대상 장치 ID: {target.serial or target.path}\n기존 파티션과 파일을 덮어쓰며 복구를 보장할 수 없습니다.\n중지하거나 실패하면 대상은 불완전한 상태로 남을 수 있습니다.")
        if mode == "files":
            notice += "\n파일 복사는 부팅 정보·ACL·대체 데이터 스트림·하드 링크 관계를 보존하지 않습니다."
        ttk.Label(frame, text=notice, style="CardMuted.TLabel", wraplength=650, justify="left").pack(anchor="w", pady=14)
        self.token = f"디스크 {target.number} 삭제"
        ttk.Label(frame, text=f"계속하려면 아래에  {self.token}  를 입력하세요.", style="Card.TLabel").pack(anchor="w")
        self.text = tk.StringVar()
        entry = ttk.Entry(frame, textvariable=self.text, width=48)
        entry.pack(fill="x", pady=(8, 10))
        self.agree = tk.BooleanVar()
        ttk.Checkbutton(frame, text="원본과 대상을 확인했고 대상 데이터 삭제에 동의합니다.", variable=self.agree,
                        style="Card.TCheckbutton", command=self.update_button).pack(anchor="w")
        row = ttk.Frame(frame, style="Card.TFrame")
        row.pack(fill="x", pady=(20, 0))
        ttk.Button(row, text="돌아가기", command=self.destroy).pack(side="right")
        self.go = ttk.Button(row, text="확인 후 복사 시작", style="Danger.TButton", command=self.accept, state="disabled")
        self.go.pack(side="right", padx=(0, 8))
        self.text.trace_add("write", lambda *_: self.update_button())
        self.bind("<Escape>", lambda _: self.destroy())
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.update_idletasks()
        x = parent.winfo_rootx() + max(0, (parent.winfo_width() - self.winfo_reqwidth()) // 2)
        y = parent.winfo_rooty() + max(0, (parent.winfo_height() - self.winfo_reqheight()) // 2)
        self.geometry(f"+{x}+{y}")
        self.grab_set()
        entry.focus_set()

    def update_button(self):
        self.go.configure(state="normal" if self.text.get() == self.token and self.agree.get() else "disabled")

    def accept(self):
        if self.text.get() == self.token and self.agree.get():
            self.result = True
            self.destroy()


class CopyApp:
    def __init__(self, root, demo=False):
        self.root = root
        self.root.title("Partition Copy | 이동식 저장장치 복제")
        self.root.geometry("1160x950")
        self.root.minsize(1010, 900)
        self.root.configure(bg=BG)
        self.events = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker = None
        self.scanning = False
        self.disks = []
        self.backend = DemoBackend() if demo else WindowsBackend()
        self.demo_var = tk.BooleanVar(value=demo)
        self.mode = tk.StringVar(value="sector")
        self.verify = tk.BooleanVar(value=True)
        self.source_var, self.target_var = tk.StringVar(), tk.StringVar()
        self.phase = tk.StringVar(value="장치를 확인하고 있습니다")
        self.percent = tk.StringVar(value="0%")
        self.speed = tk.StringVar(value="— MB/s")
        self.eta = tk.StringVar(value="—")
        self.amount = tk.StringVar(value="복사할 장치를 선택하세요")
        self.logger = logging.getLogger(f"partition_copy.{id(self)}")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        self.log_path = None
        try:
            logdir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "PartitionCopy/logs"
            logdir.mkdir(parents=True, exist_ok=True)
            self.log_path = logdir / "partition_copy.log"
            handler = RotatingFileHandler(self.log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            self.logger.addHandler(handler)
        except OSError:
            self.logger.addHandler(logging.NullHandler())
        self._styles()
        self._build()
        self.root.update_idletasks()
        height = min(self.root.winfo_screenheight() - 100, max(900, self.root.winfo_reqheight()))
        width = min(self.root.winfo_screenwidth() - 80, max(1120, self.root.winfo_reqwidth()))
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(min(1010, width), min(800, height))
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self.poll)
        self.root.after(250, self.refresh)
        self.root.after(5000, self.auto_refresh)
        self.log("프로그램 시작 · Python / Tkinter · 2412010 김하진")
        self.log("[데모] 임시 파일 전용 모드" if demo else "시스템·부팅·내장 디스크를 제외한 USB/SD/MMC 장치만 표시합니다.")

    @property
    def busy(self):
        return self.worker is not None and self.worker.is_alive()

    def _styles(self):
        s = ttk.Style()
        s.theme_use("clam")
        font = ("맑은 고딕", 10)
        self.root.option_add("*Font", font)
        s.configure(".", font=font, foreground=INK)
        s.configure("TFrame", background=BG)
        s.configure("TLabel", background=BG, foreground=INK)
        s.configure("Card.TFrame", background="white")
        s.configure("Card.TLabel", background="white")
        s.configure("CardMuted.TLabel", background="white", foreground=MUTED, font=("맑은 고딕", 9))
        s.configure("CardTitle.TLabel", background="white", foreground=INK, font=("맑은 고딕", 11, "bold"))
        s.configure("WarnTitle.TLabel", background="white", foreground="#B42318", font=("맑은 고딕", 13, "bold"))
        s.configure("TButton", padding=(12, 7), background="#E7ECF5", borderwidth=0)
        s.map("TButton", background=[("active", "#D9E3F5")])
        s.configure("Primary.TButton", background=BLUE, foreground="white", font=("맑은 고딕", 11, "bold"), padding=(22, 10))
        s.map("Primary.TButton", background=[("disabled", "#D3DCEB"), ("active", "#1D4ED8")], foreground=[("disabled", "#7A879B")])
        s.configure("Danger.TButton", background="#B42318", foreground="white")
        s.map("Danger.TButton", background=[("disabled", "#E9C5C3"), ("active", "#8D1B14")])
        s.configure("Card.TCheckbutton", background="white", padding=3)
        s.configure("Card.TRadiobutton", background="white", padding=3)
        s.configure("TCheckbutton", background=BG)
        s.configure("Copy.Horizontal.TProgressbar", background=BLUE, troughcolor="#E8EEF8", borderwidth=0, thickness=13)
        s.configure("Treeview", background="white", fieldbackground="white", rowheight=25, font=("맑은 고딕", 9), borderwidth=0)
        s.configure("Treeview.Heading", font=("맑은 고딕", 9), background="#F0F4FA", padding=5)
        s.map("Treeview", background=[("selected", "#DBEAFE")], foreground=[("selected", INK)])
        s.configure("TCombobox", padding=6)

    def _build(self):
        header = tk.Frame(self.root, bg=NAVY, padx=28, pady=20)
        header.pack(fill="x")
        tk.Label(header, text="PARTITION COPY", bg=NAVY, fg="#93B8FF", font=("맑은 고딕", 10, "bold")).pack(anchor="w")
        tk.Label(header, text="이동식 저장장치 복제", bg=NAVY, fg="white", font=("맑은 고딕", 22, "bold")).pack(anchor="w", pady=(4, 3))
        tk.Label(header, text="원본 확인부터 복사 검증까지, 한 화면에서", bg=NAVY, fg="#C5D1E5", font=("맑은 고딕", 10)).pack(anchor="w")
        body = ttk.Frame(self.root, padding=(24, 14, 24, 12))
        body.pack(fill="both", expand=True)
        toolbar = ttk.Frame(body)
        toolbar.pack(fill="x", pady=(0, 12))
        self.badge = ttk.Label(toolbar, text="", font=("맑은 고딕", 10, "bold"))
        self.badge.pack(side="left")
        self.demo_toggle = ttk.Checkbutton(toolbar, text="안전한 데모 모드", variable=self.demo_var, command=self.toggle_demo)
        self.demo_toggle.pack(side="right", padx=(12, 0))
        self.refresh_btn = ttk.Button(toolbar, text="↻  새로고침", command=self.refresh)
        self.refresh_btn.pack(side="right")
        self.admin_btn = ttk.Button(toolbar, text="관리자 권한 재실행", command=self.elevate)
        if not is_admin():
            self.admin_btn.pack(side="right", padx=8)
        selectors = ttk.Frame(body)
        selectors.pack(fill="x")
        selectors.columnconfigure(0, weight=1, uniform="card")
        selectors.columnconfigure(1, weight=1, uniform="card")
        self.source_box, self.source_info, self.source_tree = self._disk_card(selectors, 0, "01   원본 디스크", "데이터를 읽을 장치", self.source_var)
        self.target_box, self.target_info, self.target_tree = self._disk_card(selectors, 1, "02   대상 디스크", "모든 데이터가 지워질 장치", self.target_var)
        options = ttk.Frame(body, padding=(18, 12), style="Card.TFrame")
        options.pack(fill="x", pady=(12, 0))
        ttk.Label(options, text="03   복사 방식", style="CardTitle.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.sector_radio = ttk.Radiobutton(options, text="섹터 단위 복제", variable=self.mode, value="sector", style="Card.TRadiobutton", command=self.mode_changed)
        self.sector_radio.grid(row=1, column=0, sticky="w", padx=(0, 18))
        ttk.Label(options, text="파티션·부트 영역·빈 공간까지 복제 / 대상 크기 ≥ 원본", style="CardMuted.TLabel").grid(row=1, column=1, sticky="w")
        self.files_radio = ttk.Radiobutton(options, text="파일 기반 스마트 복사", variable=self.mode, value="files", style="Card.TRadiobutton", command=self.mode_changed)
        self.files_radio.grid(row=2, column=0, sticky="w", padx=(0, 18))
        ttk.Label(options, text="데이터 파티션 재생성 후 파일 복사 / 작은 대상도 사용 가능", style="CardMuted.TLabel").grid(row=2, column=1, sticky="w")
        self.verify_check = ttk.Checkbutton(options, text="복사 후 SHA-256 검증 (권장)", variable=self.verify, style="Card.TCheckbutton")
        self.verify_check.grid(row=3, column=0, columnspan=2, sticky="w", pady=(5, 0))
        progress = ttk.Frame(body, padding=(18, 12), style="Card.TFrame")
        progress.pack(fill="x", pady=(12, 0))
        top = ttk.Frame(progress, style="Card.TFrame")
        top.pack(fill="x")
        ttk.Label(top, textvariable=self.phase, style="CardTitle.TLabel").pack(side="left")
        ttk.Label(top, textvariable=self.percent, style="CardTitle.TLabel", foreground=BLUE).pack(side="right")
        self.bar = ttk.Progressbar(progress, style="Copy.Horizontal.TProgressbar", maximum=100)
        self.bar.pack(fill="x", pady=(10, 7))
        stats = ttk.Frame(progress, style="Card.TFrame")
        stats.pack(fill="x")
        ttk.Label(stats, textvariable=self.amount, style="CardMuted.TLabel").pack(side="left")
        ttk.Label(stats, textvariable=self.eta, style="CardMuted.TLabel").pack(side="right")
        ttk.Label(stats, text="남은 시간  ", style="CardMuted.TLabel").pack(side="right", padx=(18, 0))
        ttk.Label(stats, textvariable=self.speed, style="CardMuted.TLabel").pack(side="right")
        logs = ttk.Frame(body)
        logs.pack(fill="both", expand=True, pady=(12, 0))
        logtitle = ttk.Frame(logs)
        logtitle.pack(fill="x", pady=(0, 5))
        ttk.Label(logtitle, text="작업 로그", font=("맑은 고딕", 10, "bold")).pack(side="left")
        ttk.Button(logtitle, text="로그 저장", command=self.save_log, padding=(8, 2)).pack(side="right")
        logbody = ttk.Frame(logs)
        logbody.pack(fill="both", expand=True)
        self.console = tk.Text(logbody, height=5, wrap="word", bg=NAVY, fg="#D4E0F4", insertbackground="white",
                               font=("맑은 고딕", 9), padx=12, pady=8, relief="flat", state="disabled")
        scrollbar = ttk.Scrollbar(logbody, command=self.console.yview)
        self.console.configure(yscrollcommand=scrollbar.set)
        self.console.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        footer = ttk.Frame(body)
        # 작은 창에서도 시작/중지 버튼 영역을 먼저 확보한다.
        footer.pack(side="bottom", before=toolbar, fill="x", pady=(12, 0))
        self.notice = ttk.Label(footer, text="대상의 모든 데이터가 삭제됩니다. 시작 전 장치를 다시 확인하세요.", foreground="#9A3412", font=("맑은 고딕", 9))
        self.notice.pack(side="left")
        self.start_btn = ttk.Button(footer, text="복사 시작  →", style="Primary.TButton", command=self.start, state="disabled")
        self.start_btn.pack(side="right")
        self.stop_btn = ttk.Button(footer, text="중지", command=self.stop, state="disabled")
        self.stop_btn.pack(side="right", padx=8)
        ttk.Button(footer, text="도움말", command=self.help).pack(side="right", padx=(0, 4))
        self.update_badge()

    def _disk_card(self, parent, column, title, subtitle, variable):
        frame = ttk.Frame(parent, padding=16, style="Card.TFrame")
        frame.grid(row=0, column=column, sticky="nsew", padx=(0, 6) if column == 0 else (6, 0))
        ttk.Label(frame, text=title, style="CardTitle.TLabel").pack(anchor="w")
        ttk.Label(frame, text=subtitle, style="CardMuted.TLabel").pack(anchor="w", pady=(2, 9))
        box = ttk.Combobox(frame, textvariable=variable, state="readonly", width=42)
        box.pack(fill="x")
        box.bind("<<ComboboxSelected>>", lambda _: self.update_selection())
        info = ttk.Label(frame, text="장치 검색 중…", style="CardMuted.TLabel")
        info.pack(anchor="w", pady=(7, 8))
        tree = ttk.Treeview(frame, columns=("part", "fs", "size", "used"), show="headings", height=3)
        for key, label, width in [("part", "파티션", 110), ("fs", "파일 시스템", 90), ("size", "용량", 90), ("used", "사용량", 90)]:
            tree.heading(key, text=label)
            tree.column(key, width=width, minwidth=55, anchor="w")
        tree.pack(fill="x")
        return box, info, tree

    def update_badge(self):
        if self.backend.demo:
            self.badge.configure(text="●  DEMO · 실제 디스크에 접근하지 않습니다", foreground=BLUE)
            self.notice.configure(text="데모는 임시 이미지와 폴더만 변경합니다.", foreground=BLUE)
        else:
            self.badge.configure(text="●  실제 장치 모드" + (" · 관리자" if is_admin() else " · 조회 가능 / 복사는 관리자 필요"), foreground="#13795B")
            self.notice.configure(text="대상의 모든 데이터가 삭제됩니다. 장치를 다시 확인하세요.", foreground="#9A3412")

    def log(self, text):
        self.logger.info(text)
        self.console.configure(state="normal")
        self.console.insert("end", f"[{datetime.now():%H:%M:%S}] {text}\n")
        if int(self.console.index("end-1c").split(".")[0]) > 1500:
            self.console.delete("1.0", "300.0")
        self.console.see("end")
        self.console.configure(state="disabled")

    def emit(self, kind, payload):
        self.events.put((kind, payload))

    def refresh(self, automatic=False):
        if self.busy or self.scanning:
            return
        self.scanning = True
        self.refresh_btn.configure(state="disabled")
        self.start_btn.configure(state="disabled")
        backend = self.backend
        def work():
            try:
                self.emit("disks", backend.discover())
            except Exception as exc:
                self.emit("scan_error", (str(exc), automatic))
        threading.Thread(target=work, daemon=True).start()

    def auto_refresh(self):
        if not self.busy and not self.scanning and not self.backend.demo:
            self.refresh(automatic=True)
        self.root.after(5000, self.auto_refresh)

    def selected(self):
        mapping = {d.title: d for d in self.disks}
        return mapping.get(self.source_var.get()), mapping.get(self.target_var.get())

    def update_selection(self):
        source, target = self.selected()
        for disk, info, tree in [(source, self.source_info, self.source_tree), (target, self.target_info, self.target_tree)]:
            tree.delete(*tree.get_children())
            if not disk:
                info.configure(text="연결된 이동식 장치가 없습니다")
                continue
            info.configure(text=f"{disk.style}  ·  {disk.bus}  ·  섹터 {disk.sector_size} B  ·  ID {disk.serial or '경로로 식별'}")
            for p in disk.partitions:
                name = (p.root[:2] + "  ") if p.root and not disk.demo else ""
                tree.insert("", "end", values=(f"{name}#{p.number} {p.label}", p.filesystem or "미인식", human_size(p.size), human_size(p.used)))
        can_start = bool(source and target and not self.busy and not self.scanning)
        if can_start:
            try:
                validate_pair(source, target, self.mode.get())
            except CopyError as exc:
                can_start = False
                self.amount.set(str(exc))
            else:
                self.amount.set(f"{human_size(source.size)} 원본 → {human_size(target.size)} 대상")
        if not source or not target:
            self.amount.set("USB 두 개를 연결하거나 데모 모드를 켜세요")
        self.start_btn.configure(state="normal" if can_start else "disabled")
        if not self.busy:
            self.phase.set("복사 준비 완료" if can_start else "장치를 선택해 주세요")

    def mode_changed(self):
        self.update_selection()

    def toggle_demo(self):
        if self.busy or self.scanning:
            self.demo_var.set(self.backend.demo)
            return
        if isinstance(self.backend, DemoBackend):
            self.backend.close()
        self.backend = DemoBackend() if self.demo_var.get() else WindowsBackend()
        self.disks = []
        self.source_var.set("")
        self.target_var.set("")
        self.update_badge()
        self.log("데모 모드로 전환" if self.backend.demo else "실제 장치 모드로 전환")
        self.refresh()

    def set_busy(self, busy):
        for widget in (self.refresh_btn, self.demo_toggle, self.sector_radio, self.files_radio, self.verify_check, self.admin_btn):
            widget.configure(state="disabled" if busy else "normal")
        for box in (self.source_box, self.target_box):
            box.configure(state="disabled" if busy else "readonly")
        self.stop_btn.configure(state="normal" if busy else "disabled")
        self.start_btn.configure(state="disabled")

    def start(self):
        if self.busy or self.scanning:
            return
        source, target = self.selected()
        if source is None or target is None:
            return
        mode, verify = self.mode.get(), self.verify.get()
        try:
            validate_pair(source, target, mode)
            if not self.backend.demo and not is_admin():
                raise CopyError("실제 복사에는 관리자 권한이 필요합니다. 상단의 관리자 권한 재실행을 눌러 주세요.")
        except CopyError as exc:
            messagebox.showerror("시작할 수 없습니다", str(exc), parent=self.root)
            return
        dialog = ConfirmDialog(self.root, source, target, mode)
        self.root.wait_window(dialog)
        if not dialog.result:
            self.log("최종 확인 취소 · 디스크를 변경하지 않았습니다.")
            return
        self.cancel_event.clear()
        self.bar.configure(value=0)
        self.percent.set("0%")
        self.speed.set("— MB/s")
        self.eta.set("계산 중")
        self.phase.set("원본 검사 중")
        self.set_busy(True)
        self.log(f"최종 확인 완료: {source.title} → {target.title}")
        if not verify:
            self.log("사용자가 SHA-256 검증을 해제했습니다.")
        def work():
            try:
                self.backend.run(source, target, mode, verify, self.cancel_event, self.emit)
            except Cancelled as exc:
                self.emit("finished", ("cancelled", str(exc)))
            except Exception as exc:
                self.emit("finished", ("error", str(exc)))
            else:
                self.emit("finished", ("ok", "복사 및 검증 완료" if verify else "복사 완료 · SHA-256 검증 생략"))
        self.worker = threading.Thread(target=work, daemon=False)
        self.worker.start()

    def stop(self):
        if self.busy and messagebox.askyesno("작업 중지", "작업을 중지할까요? 대상 디스크는 불완전한 상태로 남을 수 있습니다.\n포맷 명령이 실행 중이면 해당 명령이 끝난 뒤 중지됩니다.", parent=self.root):
            self.cancel_event.set()
            self.stop_btn.configure(state="disabled")
            self.phase.set("현재 작업이 끝나는 대로 중지합니다")
            self.log("중지 요청")

    def poll(self):
        # 한 번에 처리할 이벤트 수를 제한해 대량 파일 스캔 중에도 UI를 유지한다.
        for _ in range(150):
            try:
                kind, data = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self.log(data)
            elif kind == "scan":
                self.phase.set(f"원본 파일 확인 중 · {data:,}개")
            elif kind == "disks":
                self.scanning = False
                changed = [(d.fingerprint, d.partitions) for d in data] != [(d.fingerprint, d.partitions) for d in self.disks]
                self.disks = data
                values = [d.title for d in data]
                self.source_box.configure(values=values)
                self.target_box.configure(values=values)
                if self.source_var.get() not in values:
                    self.source_var.set(values[0] if values else "")
                if self.target_var.get() not in values:
                    self.target_var.set(values[1] if len(values) > 1 else "")
                self.refresh_btn.configure(state="normal")
                if changed:
                    self.log(f"이동식 장치 {len(data)}개 감지")
                self.update_selection()
            elif kind == "scan_error":
                self.scanning = False
                self.refresh_btn.configure(state="normal")
                self.disks = []
                self.source_box.configure(values=[])
                self.target_box.configure(values=[])
                self.source_var.set("")
                self.target_var.set("")
                self.update_selection()
                self.log("장치 조회 실패: " + data[0])
                if not data[1]:
                    messagebox.showerror("디스크 조회 실패", data[0] + "\n데모 모드로 기능을 확인할 수 있습니다.", parent=self.root)
            elif kind == "progress":
                total, done = data["total"], data["done"]
                percent = min(100, done / total * 100) if total else 100
                self.bar.configure(value=percent)
                self.percent.set(f"{percent:.1f}%")
                self.phase.set(data["phase"])
                self.speed.set(f"{data['speed'] / 1_000_000:.1f} MB/s")
                eta = data["eta"]
                self.eta.set(f"{int(eta) // 60:02d}:{int(eta) % 60:02d}" if eta is not None else "계산 중")
                self.amount.set(f"{human_size(done)} / {human_size(total)}")
            elif kind == "finished":
                self.worker = None
                self.set_busy(False)
                self.update_selection()
                status, text = data
                self.phase.set(text if status == "ok" else "중지됨" if status == "cancelled" else "작업 실패")
                if status == "ok":
                    self.bar.configure(value=100)
                    self.percent.set("100%")
                    self.eta.set("00:00")
                self.log(text)
                if status == "error":
                    messagebox.showerror("작업 실패", text + "\n\n대상이 일부 변경되었을 수 있습니다. 로그를 확인해 주세요.", parent=self.root)
                elif status == "ok":
                    detail = "\n실제 디스크는 변경하지 않았습니다." if self.backend.demo else (
                        "\n섹터 복제 후에는 원본을 분리하고 대상을 다시 연결하세요.\n대상 데이터를 확인한 뒤 장치를 안전하게 제거하세요."
                        if self.mode.get() == "sector" else "\n대상 데이터를 확인한 뒤 장치를 안전하게 제거하세요.")
                    messagebox.showinfo("완료", text + detail, parent=self.root)
        self.root.after(100, self.poll)

    def save_log(self):
        name = filedialog.asksaveasfilename(parent=self.root, title="현재 작업 로그 저장", defaultextension=".txt",
                                          initialfile=f"partition_copy_{datetime.now():%Y%m%d_%H%M%S}.txt", filetypes=[("텍스트", "*.txt")])
        if name:
            try:
                Path(name).write_text(self.console.get("1.0", "end-1c"), encoding="utf-8")
            except OSError as exc:
                messagebox.showerror("저장 실패", str(exc), parent=self.root)

    def elevate(self):
        if self.busy or self.scanning:
            return
        try:
            relaunch_as_admin(self.backend.demo)
        except CopyError as exc:
            messagebox.showerror("관리자 실행", str(exc), parent=self.root)
        else:
            self.on_close()

    def help(self):
        messagebox.showinfo("사용 안내", "1. 원본과 대상을 선택하고 복사 방식을 고릅니다.\n2. 복사 시작을 누르고 대상 번호를 입력해 최종 확인합니다.\n3. 진행률과 로그를 확인합니다.\n\n섹터 복제: 모든 섹터와 부트 영역을 복제합니다. 큰 GPT 대상의 보조 헤더는 끝으로 이동합니다. 파티션 크기는 자동 확장하지 않습니다.\n\n파일 복사: NTFS/exFAT/FAT32 데이터 파티션만 지원합니다. EFI·복구·링크는 지원하지 않습니다. ACL·대체 데이터 스트림·부팅 정보는 복제하지 않습니다. 원본을 사용하는 앱을 닫아 주세요.\n\n데모는 실제 디스크에 접근하지 않습니다. 실제 복사는 관리자 권한이 필요합니다.\n자동 로그: " + (str(self.log_path) if self.log_path else "파일 로그를 생성할 수 없음"), parent=self.root)

    def on_close(self):
        if self.busy:
            messagebox.showinfo("작업 진행 중", "먼저 중지를 누르고 작업이 끝날 때까지 기다려 주세요.", parent=self.root)
            return
        if self.scanning:
            # 조회 스레드는 읽기 전용 daemon이며 backend를 변경하지 않는다.
            pass
        if isinstance(self.backend, DemoBackend):
            self.backend.close()
        for handler in self.logger.handlers[:]:
            handler.close()
            self.logger.removeHandler(handler)
        for timer in self.root.tk.call("after", "info"):
            self.root.after_cancel(timer)
        self.root.destroy()
