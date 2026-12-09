"""자체 Tk 콜백으로 최종 확인과 두 데모 작업의 UI 연결을 검사한다."""

import time
import tkinter as tk
import unittest
from unittest.mock import patch

from partition_copy.app import ConfirmDialog, CopyApp


class GuiTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = CopyApp(self.root, demo=True)
        self.app.disks = self.app.backend.discover()
        self.app.source_var.set(self.app.disks[0].title)
        self.app.target_var.set(self.app.disks[1].title)
        self.app.update_selection()

    def tearDown(self):
        if self.app.busy:
            self.app.cancel_event.set()
            self.app.worker.join(5)
        self.app.on_close()

    def test_confirmation_requires_exact_target_text_and_checkbox(self):
        source, target = self.app.disks
        dialog = ConfirmDialog(self.root, source, target, "sector")
        self.assertTrue(dialog.go.instate(["disabled"]))
        dialog.text.set("디스크 1 삭제")
        dialog.agree.set(True)
        dialog.update_button()
        self.assertTrue(dialog.go.instate(["disabled"]))
        dialog.text.set("디스크 2 삭제")
        self.assertFalse(dialog.go.instate(["disabled"]))
        dialog.agree.set(False)
        dialog.update_button()
        self.assertTrue(dialog.go.instate(["disabled"]))
        dialog.destroy()

    def test_same_disk_disables_start(self):
        self.app.target_var.set(self.app.source_var.get())
        self.app.update_selection()
        self.assertTrue(self.app.start_btn.instate(["disabled"]))

    def test_two_modes_complete_through_gui_worker(self):
        # OS 입력을 흉내내지 않고 실제 최종 확인 창의 입력/버튼 콜백을 실행한다.
        def confirm():
            dialogs = [w for w in self.root.winfo_children() if isinstance(w, ConfirmDialog)]
            self.assertEqual(len(dialogs), 1)
            dialog = dialogs[0]
            dialog.text.set("디스크 2 삭제")
            dialog.agree.set(True)
            dialog.update_button()
            dialog.go.invoke()

        with patch("partition_copy.app.messagebox.showinfo") as complete:
            for mode in ("sector", "files"):
                self.app.mode.set(mode)
                self.root.after(20, confirm)
                self.app.start()
                deadline = time.monotonic() + 10
                while self.app.worker is not None and time.monotonic() < deadline:
                    self.root.update()
                    time.sleep(0.01)
                self.assertIsNone(self.app.worker, "GUI 워커 완료 이벤트 시간 초과")
                self.assertEqual(self.app.percent.get(), "100%")
                self.assertIn("완료", self.app.phase.get())
            self.assertEqual(complete.call_count, 2)


if __name__ == "__main__":
    unittest.main()
