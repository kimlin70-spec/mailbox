import glob
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from mailbackup import backup, ews, schedule, textcopy
from tests import fake_ews

NOW = datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc)  # 마다가스카르 시간 08:00 (월)


@pytest.fixture(autouse=True)
def madagascar_time(monkeypatch):
    monkeypatch.setattr(schedule, "LOCAL_TZ", timezone(timedelta(hours=3)))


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
                 location="7400 회의실", required=[("Élodie Dupont", "elodie@ambatovy.mg"), ("김민수", "kim@ambatovy.mg")],
                 optional=[("John", "john@ambatovy.mg")], body="안건:\n1. 점검 일정\n2. 인원; 장비, 기타")
    for i, day in enumerate(("2026-12-16", "2026-12-23", "2026-12-30")):
        mb.add_event("R%d" % i, "주간 회의", day + "T05:00:00Z", day + "T05:30:00Z", uid="UID-WEEKLY",
                     item_type="Occurrence", rid=day + "T05:00:00Z", response="Accept",
                     required=[("7400 Team", "team7400@ambatovy.mg")])    # 그룹 주소로만 초대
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
    # 취소된 일정은 빼고 5개: 내 일정 2 (참석자에 내 주소, 내가 만든 일정), 참고 3 (그룹 초대 반복 일정)
    assert (res.in_range, res.mine, res.reference, res.new, res.changed, res.removed, res.failed) == \
        (5, 2, 3, 5, 0, 0, 0)

    # 읽기 요청만 보냈다
    assert set(mb.operations) <= set(ews.ALLOWED_OPERATIONS)

    raw, ics = ics_events(base)
    assert raw.startswith("BEGIN:VCALENDAR\r\n") and raw.endswith("END:VCALENDAR\r\n")
    assert all(len(line.encode("utf-8")) <= 75 for line in raw.split("\r\n"))
    assert "METHOD:PUBLISH" in ics
    assert ics.count("BEGIN:VEVENT") == 2                          # [내 일정]만
    assert "UID:UID-E1\r\n" in ics
    assert "UID-WEEKLY" not in ics and "취소된 교육" not in ics
    assert "DTSTART:20261215T060000Z" in ics
    assert "DTSTART;VALUE=DATE:20261225\r\nDTEND;VALUE=DATE:20261226" in ics  # 종일 일정은 현지 날짜
    assert "SUMMARY:보일러 점검 회의" in ics and "LOCATION:7400 회의실" in ics
    for absent in ("ORGANIZER", "ATTENDEE", "DESCRIPTION", "Élodie", "점검 일정", "TRANSP", "STATUS"):
        assert absent not in ics                                   # 제목·시간·장소만
    assert "먼 일정" not in ics and "지난 일정" not in ics

    up = open(os.path.join(base, "일정", "다가오는일정.md"), encoding="utf-8").read()
    assert "## 2026-12-15 (화)" in up and "- [내 일정] 09:00~10:00 보일러 점검 회의 — 7400 회의실" in up
    assert "- [참고] 08:00~08:30 주간 회의" in up
    assert "## 2026-12-25 (금)" in up and "[내 일정] 종일 Fête nationale" in up
    assert "일정 수: 5 (내 일정 2 · 참고 3)" in up
    assert "취소된 교육" not in up
    assert up.index("보일러 점검 회의") < up.index("주간 회의") < up.index("Fête nationale")

    month = open(os.path.join(base, "일정", "2026-12.md"), encoding="utf-8").read()
    assert "### [내 일정] 09:00~10:00 보일러 점검 회의" in month
    assert "### [참고] 08:00~08:30 주간 회의" in month
    assert "- 필수 참석자: Élodie Dupont <elodie@ambatovy.mg>; 김민수 <kim@ambatovy.mg>" in month
    assert "- 선택 참석자: John <john@ambatovy.mg>" in month
    assert "1. 점검 일정" in month
    assert "- 상태: 내 응답: 수락 · 반복 일정" in month
    assert "취소된 교육" not in month


def test_my_name_from_sent_mail_and_ics_scrubbing(server, tmp_path):
    mb, url = server
    base = str(tmp_path)
    # 보낸편지함 메일로 내 주소·이름을 안다 (로그인 아이디와 주소가 달라도)
    mb.add("sentitems", "S1", "보냄", "Kim Minsu <minsu.kim@ambatovy.mg>", "2026-12-10T08:00:00Z", "<s1@x>")
    c = client(url)                       # 아이디 kim ≠ 주소 minsu.kim
    backup.run_backup(c, base)
    textcopy.run_textcopy(base)
    mb.add_event("M1", "Revue https://x.example/a", "2026-12-15T06:00:00Z", "2026-12-15T07:00:00Z",
                 location="Microsoft Teams https://teams.microsoft.com/l/meetup-join/abc; +261 34 12 345 67",
                 required=[("Kim Minsu", "minsu.kim@ambatovy.mg")], body="Tel 034 12 345 67")
    mb.add_event("M2", "이름만 있는 초대", "2026-12-16T06:00:00Z", "2026-12-16T07:00:00Z",
                 required=[("Kim Minsu", "/o=ExchangeLabs/ou=x/cn=kim")])   # 내부 주소 → 이름으로 판단
    mb.add_event("G1", "전체 안전교육", "2026-12-17T06:00:00Z", "2026-12-17T07:00:00Z",
                 required=[("All Staff", "allstaff@ambatovy.mg")])
    res = schedule.run_calendar(c, base, weeks=4, now=NOW)
    assert (res.mine, res.reference, res.me_known) == (2, 1, True)
    _, ics = ics_events(base)
    assert "SUMMARY:Revue\r\n" in ics and "LOCATION:Microsoft Teams\r\n" in ics
    assert "teams.microsoft.com" not in ics and "345" not in ics and "x.example" not in ics
    assert "이름만 있는 초대" in ics and "전체 안전교육" not in ics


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
    assert res.in_range == 5 and res.failed == 0
    saved = json.load(open(os.path.join(str(tmp_path), "상태", "일정목록.json"), encoding="utf-8"))["events"]
    assert "UID-WEEKLY-20261216T050000Z" in saved              # 시작 시각으로 대신 구분


def test_detail_failure_keeps_basic_info(server, tmp_path):
    mb, url = server
    fill(mb)
    [e for e in mb.calendar if e["id"] == "E1"][0]["error"] = "ErrorItemCorrupt"
    base = str(tmp_path)
    res = schedule.run_calendar(client(url), base, weeks=4, now=NOW)
    assert res.failed == 1 and res.in_range == 5
    month = open(os.path.join(base, "일정", "2026-12.md"), encoding="utf-8").read()
    assert "보일러 점검 회의" in month and "상세 내용을 받지 못함" in month


def test_log_has_no_event_content(server, tmp_path):
    mb, url = server
    fill(mb)
    base = str(tmp_path)
    schedule.run_calendar(client(url), base, weeks=4, now=NOW, logger=backup.setup_logging(base))
    text = "".join(open(f, encoding="utf-8").read() for f in glob.glob(os.path.join(base, "로그", "*.log")))
    assert "일정: 앞으로 4주 5개" in text
    for secret in ("보일러", "회의", "Élodie", "7400", "pw"):
        assert secret not in text


def test_runs_after_mail_backup_on_same_connection(server, tmp_path):
    mb, url = server
    mb.add("inbox", "I1", "메일", "a", "2026-12-10T08:00:00Z", "<1@x>")
    fill(mb)
    c = client(url)
    base = str(tmp_path)
    assert backup.run_backup(c, base).saved == 1
    assert schedule.run_calendar(c, base, weeks=2, now=NOW).in_range == 4
    assert set(mb.operations) <= set(ews.ALLOWED_OPERATIONS)


def test_widget_json(server, tmp_path):
    mb, url = server
    fill(mb)
    mb.add_event("T1", "Teams 회의 https://teams.microsoft.com/l/x", "2026-12-18T06:00:00Z",
                 "2026-12-18T07:00:00Z", location="Salle B, tel +261 34 12 345 67",
                 required=[("김민수", "kim@ambatovy.mg")], body="비밀 본문")
    base = str(tmp_path)
    schedule.run_calendar(client(url), base, weeks=4, now=NOW)
    path = os.path.join(base, "일정", "위젯일정.json")
    assert not os.path.exists(path + ".part")
    data = json.load(open(path, encoding="utf-8"))
    assert data["generated_at"] == "2026-12-14T08:00:00+03:00"
    assert (data["range_start"], data["range_end"]) == ("2026-12-14", "2027-01-10")
    ev = {e["uid"]: e for e in data["events"]}
    assert len(ev) == 6 and "UID-C1" not in ev                   # 취소 제외, 참고 포함
    assert set(ev["UID-E1"]) == {"uid", "title", "start", "end", "all_day", "location", "mine"}
    assert ev["UID-E1"] == {"uid": "UID-E1", "title": "보일러 점검 회의", "start": "2026-12-15T09:00:00+03:00",
                            "end": "2026-12-15T10:00:00+03:00", "all_day": False, "location": "7400 회의실",
                            "mine": True}
    assert ev["UID-WEEKLY-20261216T050000Z"]["mine"] is False
    assert ev["UID-A1"]["all_day"] is True
    assert (ev["UID-A1"]["start"], ev["UID-A1"]["end"]) == ("2026-12-25T00:00:00+03:00", "2026-12-26T00:00:00+03:00")
    assert ev["UID-T1"]["title"] == "Teams 회의" and ev["UID-T1"]["location"] == "Salle B, tel"
    raw = open(path, encoding="utf-8").read()
    for absent in ("teams.microsoft.com", "345", "비밀 본문", "Élodie", "kim@", "점검 일정"):
        assert absent not in raw
