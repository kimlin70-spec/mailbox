import pytest

tk = pytest.importorskip("tkinter")


def test_window_opens_and_closes():
    from mailbackup import gui

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("화면이 없는 환경")
    app = gui.App(root)
    root.update()
    assert app.start_btn.instate(["!disabled"])
    assert app.pass_entry.cget("show")  # 비밀번호는 가려서 표시
    root.destroy()


def test_error_messages_are_korean():
    from mailbackup import ews, gui

    for exc in (ews.LoginError(), ews.CertificateProblem(), ews.ConnectionProblem(),
                ews.UnexpectedServer("HTTP 302"), ews.EwsError("ErrorServerBusy"),
                ews.EwsError("ErrorAccessDenied"), ValueError("x")):
        assert gui.friendly_error(exc)


def test_result_lines_include_calendar(monkeypatch, tmp_path):
    from mailbackup import backup, ews, gui, schedule, textcopy

    monkeypatch.setenv("APPDATA", str(tmp_path))
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("화면이 없는 환경")
    app = gui.App(root)
    assert app.cal_var.get() is True and app.weeks_var.get() == "4"
    app.set_running(True)
    assert app.cal_chk.instate(["disabled"])
    p = backup.Progress(saved=3, skipped=10)
    t = textcopy.TextResult(threads=5, written=2)
    app.finish("done", (p, t, schedule.CalendarResult(weeks=4, in_range=7, mine=5, reference=2,
                                                                new=2, changed=1, removed=1)))
    assert "일정: 앞으로 4주 7개 (내 일정 5 · 참고 2) · 새로 2 · 바뀜 1 · 취소·삭제 1" in app.detail_var.get()
    app.finish("done", (p, t, ews.EwsError("ErrorAccessDenied")))
    assert "일정: 받지 못했습니다." in app.detail_var.get() and "ErrorAccessDenied" in app.detail_var.get()
    assert "메일: 새로 저장 3통" in app.detail_var.get()
    root.destroy()
