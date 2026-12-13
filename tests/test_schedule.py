import glob
import json
import os
import time
from datetime import datetime, timezone

import pytest

from mailbackup import backup, ews, schedule
from tests import fake_ews

NOW = datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc)  # 마다가스카르 시간 08:00 (월)


@pytest.fixture(autouse=True)
def madagascar_time(monkeypatch):
    monkeypatch.setenv("TZ", "EAT-3")
    time.tzset()
    yield
    monkeypatch.delenv("TZ")
    time.tzset()


@pytest.fixture
def server():
    mb = fake_ews.FakeMailbox()
    srv, url = fake_ews.start(mb)
    yield mb, url
    srv.shutdown()


def client(url):
    return ews.EwsClient("TOAMASINA\\kim", "pw", url=url, pause=0)


def fill(mb):
    mb.add_event("E1", "보일러 점검 회의", "2026-12-15T06:00:00Z", "2026-12-15T07:00:00Z",
                 location="7400 회의실", required=[("Élodie Dupont", "elodie@ambatovy.mg")],
                 optional=[("John", "john@ambatovy.mg")], body="안건:\n1. 점검 일정\n2. 인원; 장비, 기타")
    for i, day in enumerate(("2026-12-16", "2026-12-23", "2026-12-30")):
        mb.add_event("R%d" % i, "주간 회의", day + "T05:00:00Z", day + "T05:30:00Z", uid="UID-WEEKLY",
                     item_type="Occurrence", rid=day + "T05:00:00Z", response="Accept")
    mb.add_event("A1", "Fête nationale", "2026-12-24T21:00:00Z", "2026-12-25T21:00:00Z", all_day=True,
                 busy="Free", organizer=None, response="Organizer")
    mb.add_event("C1", "취소된 교육", "2026-12-17T10:00:00Z", "2026-12-17T11:00:00Z", cancelled=True)
    mb.add_event("FAR", "먼 일정", "2027-03-01T06:00:00Z", "2027-03-01T07:00:00Z")      # 범위 밖
    mb.add_event("OLD", "지난 일정", "2026-12-01T06:00:00Z", "2026-12-01T07:00:00Z")    # 범위 밖


def ics_events(base):
    text = open(os.path.join(base, "일정", "회사일정.ics"), "rb").read().decode("utf-8")
    unfolded = text.replace("\r\n ", "")
    return text, unfolded


def test_calendar_export(server, tmp_path):
    mb, url = server
    fill(mb)
    base = str(tmp_path)
    res = schedule.run_calendar(client(url), base, weeks=4, now=NOW)
    assert (res.in_range, res.new, res.changed, res.removed, res.failed) == (6, 6, 0, 0, 0)

    # 읽기 요청만 보냈다
    assert set(mb.operations) <= set(ews.ALLOWED_OPERATIONS)

    raw, ics = ics_events(base)
    assert raw.startswith("BEGIN:VCALENDAR\r\n") and raw.endswith("END:VCALENDAR\r\n")
    assert all(len(line.encode("utf-8")) <= 75 for line in raw.split("\r\n"))
    assert "METHOD:PUBLISH" in ics
    assert ics.count("BEGIN:VEVENT") == 6
    assert "UID:UID-E1\r\n" in ics
    for day in ("20261216", "20261223", "20261230"):
        assert "UID:UID-WEEKLY-%sT050000Z\r\n" % day in ics       # 반복 일정은 날짜별 고정 UID
    assert "DTSTART:20261215T060000Z" in ics
    assert "DTSTART;VALUE=DATE:20261225\r\nDTEND;VALUE=DATE:20261226" in ics  # 종일 일정은 현지 날짜
    assert "TRANSP:TRANSPARENT" in ics
    assert "STATUS:CANCELLED" in ics
    assert "SUMMARY:보일러 점검 회의" in ics and "LOCATION:7400 회의실" in ics
    assert "2. 인원\\; 장비\\, 기타" in ics                         # 특수문자 처리
    assert "ORGANIZER" not in ics and "ATTENDEE" not in ics       # 초대로 오인되지 않게
    assert "먼 일정" not in ics and "지난 일정" not in ics

    up = open(os.path.join(base, "일정", "다가오는일정.md"), encoding="utf-8").read()
    assert "## 2026-12-15 (화)" in up and "- 09:00~10:00 보일러 점검 회의 — 7400 회의실" in up
    assert "## 2026-12-25 (금)" in up and "종일 Fête nationale" in up
    assert "[취소] 취소된 교육" in up
    assert up.index("보일러 점검 회의") < up.index("주간 회의") < up.index("Fête nationale")

    month = open(os.path.join(base, "일정", "2026-12.md"), encoding="utf-8").read()
    assert "### 09:00~10:00 보일러 점검 회의" in month
    assert "- 필수 참석자: Élodie Dupont <elodie@ambatovy.mg>" in month
    assert "- 선택 참석자: John <john@ambatovy.mg>" in month
    assert "1. 점검 일정" in month
    assert "- 상태: 내 응답: 수락 · 반복 일정" in month
    assert "취소됨" in month


def test_same_uid_every_run_and_changes(server, tmp_path):
    mb, url = server
    fill(mb)
    base = str(tmp_path)
    schedule.run_calendar(client(url), base, weeks=4, now=NOW)
    first = json.load(open(os.path.join(base, "상태", "일정목록.json"), encoding="utf-8"))["events"]

    res = schedule.run_calendar(client(url), base, weeks=4, now=NOW)
    assert (res.new, res.changed, res.removed) == (0, 0, 0)

    # 반복 일정 하나를 다른 시간으로 옮김 → UID 는 그대로, '바뀜' 1
    moved = [e for e in mb.calendar if e["id"] == "R1"][0]
    moved.update(type="Exception", start="2026-12-23T08:00:00Z", end="2026-12-23T08:30:00Z")
    # 일정 하나가 취소·삭제됨
    mb.calendar = [e for e in mb.calendar if e["id"] != "E1"]
    res = schedule.run_calendar(client(url), base, weeks=4, now=NOW)
    assert (res.new, res.changed, res.removed) == (0, 1, 1)
    second = json.load(open(os.path.join(base, "상태", "일정목록.json"), encoding="utf-8"))["events"]
    assert set(second) == set(first) - {"UID-E1"}
    assert second["UID-WEEKLY-20261223T050000Z"]["start"] == "2026-12-23T08:00:00Z"


def test_past_events_are_kept_as_history(server, tmp_path):
    mb, url = server
    fill(mb)
    base = str(tmp_path)
    schedule.run_calendar(client(url), base, weeks=4, now=NOW)
    later = datetime(2026, 12, 28, 5, 0, tzinfo=timezone.utc)
    mb.calendar = [e for e in mb.calendar if e["id"] != "E1"]  # 지난 일정이 서버에서 지워져도
    res = schedule.run_calendar(client(url), base, weeks=4, now=later)
    _, ics = ics_events(base)
    assert "UID:UID-E1" in ics                                 # PC 기록에는 남는다
    assert res.removed == 0
    up = open(os.path.join(base, "일정", "다가오는일정.md"), encoding="utf-8").read()
    assert "보일러 점검 회의" not in up and "주간 회의" in up


def test_old_server_without_recurrence_id(server, tmp_path):
    mb, url = server
    fill(mb)
    mb.reject_fields = {"calendar:RecurrenceId"}
    res = schedule.run_calendar(client(url), str(tmp_path), weeks=4, now=NOW)
    assert res.in_range == 6 and res.failed == 0
    _, ics = ics_events(str(tmp_path))
    assert "UID:UID-WEEKLY-20261216T050000Z" in ics            # 시작 시각으로 대신 구분


def test_detail_failure_keeps_basic_info(server, tmp_path):
    mb, url = server
    fill(mb)
    [e for e in mb.calendar if e["id"] == "E1"][0]["error"] = "ErrorItemCorrupt"
    base = str(tmp_path)
    res = schedule.run_calendar(client(url), base, weeks=4, now=NOW)
    assert res.failed == 1 and res.in_range == 6
    month = open(os.path.join(base, "일정", "2026-12.md"), encoding="utf-8").read()
    assert "보일러 점검 회의" in month and "상세 내용을 받지 못함" in month


def test_log_has_no_event_content(server, tmp_path):
    mb, url = server
    fill(mb)
    base = str(tmp_path)
    schedule.run_calendar(client(url), base, weeks=4, now=NOW, logger=backup.setup_logging(base))
    text = "".join(open(f, encoding="utf-8").read() for f in glob.glob(os.path.join(base, "로그", "*.log")))
    assert "일정: 앞으로 4주 6개" in text
    for secret in ("보일러", "회의", "Élodie", "7400", "pw"):
        assert secret not in text


def test_runs_after_mail_backup_on_same_connection(server, tmp_path):
    mb, url = server
    mb.add("inbox", "I1", "메일", "a", "2026-12-10T08:00:00Z", "<1@x>")
    fill(mb)
    c = client(url)
    base = str(tmp_path)
    assert backup.run_backup(c, base).saved == 1
    assert schedule.run_calendar(c, base, weeks=2, now=NOW).in_range == 5
    assert set(mb.operations) <= set(ews.ALLOWED_OPERATIONS)
