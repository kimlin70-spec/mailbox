"""회사 일정(Outlook 캘린더) 내려받기. 서버에서는 읽기만 한다.

  일정\\회사일정.ics        모든 일정 (일정마다 고정된 UID)
  일정\\다가오는일정.md      오늘부터 앞으로 N주 일정 한눈에 보기
  일정\\YYYY-MM.md          달마다 일정 상세 (AI가 읽기 좋은 텍스트)
  상태\\일정목록.json        받아 둔 일정 기록

- 반복 일정은 서버가 날짜별로 펼쳐 준 것을 하나씩 저장한다.
- 지난 일정은 기록으로 남기고, 오늘 이후 일정은 실행할 때마다 서버 내용으로 새로 맞춘다.
  (서버에서 지워진 앞으로의 일정은 PC 기록에서도 지운다.)
- 로그에는 건수만 남기고 일정 제목·내용은 남기지 않는다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from . import cleaner, ews, textcopy
from .ews import Stopped

STATE_FILE = "일정목록.json"
OUT_DIR = "일정"
ICS_FILE = "회사일정.ics"
UPCOMING_FILE = "다가오는일정.md"
WIDGET_FILE = "위젯일정.json"   # 바탕화면 위젯(VerseDesk)이 읽는 파일
BATCH = 10
MAX_WEEKS = 26
_WEEKDAYS = "월화수목금토일"
_MONTH_FILE = re.compile(r"^\d{4}-\d{2}\.md$")


@dataclass
class CalendarResult:
    weeks: int = 0
    in_range: int = 0   # 이번에 받은 범위의 일정 수
    new: int = 0
    changed: int = 0
    removed: int = 0    # 앞으로의 일정 중 이번에 취소되거나 서버에서 사라진 것
    mine: int = 0       # 받은 범위 중 [내 일정]
    reference: int = 0  # 받은 범위 중 [참고]
    me_known: bool = True  # 내 주소·이름을 알아냈는지
    failed: int = 0     # 상세를 읽지 못한 일정 (목록 정보만 저장)
    total: int = 0      # PC에 기록된 전체 일정 수


# 이 PC 의 시간대. None 이면 Windows 설정을 따른다 (시험에서만 바꾼다).
LOCAL_TZ = None


def _to_local(dt: datetime) -> datetime:
    return dt.astimezone(LOCAL_TZ)


def _iso(dt: datetime | None) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else ""


def _from_iso(text: str) -> datetime | None:
    if not text:
        return None
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def event_key(uid: str, item_id: str, item_type: str, recurrence_id: datetime | None,
              start: datetime | None) -> str:
    """일정의 고정 UID.

    - 한 번뿐인 일정: 서버의 UID 그대로
    - 반복 일정의 각 날짜: 서버 UID + 원래 예정 시각 (시간을 옮겨도 같은 값 유지)
    """
    base = uid or "mailbackup-" + hashlib.sha1(item_id.encode("utf-8")).hexdigest()[:32]
    if item_type in ("Occurrence", "Exception"):
        when = recurrence_id or start
        if when is not None:
            return "%s-%s" % (base, when.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    return base


def _event_from(ref: ews.CalendarRef, det: ews.CalendarDetail | None) -> dict:
    ok = det is not None and not det.error
    start = det.start if ok and det.start else ref.start
    end = det.end if ok and det.end else ref.end
    item_type = (det.item_type if ok and det.item_type else ref.item_type) or "Single"
    return {
        "uid": event_key(det.uid if ok else "", ref.item_id, item_type,
                         det.recurrence_id if ok else None, start),
        "subject": (det.subject if ok and det.subject else ref.subject) or "",
        "start": _iso(start),
        "end": _iso(end),
        "all_day": bool(ok and det.all_day),
        "location": det.location.strip() if ok else "",
        "organizer": det.organizer if ok else "",
        "required": det.required if ok else [],
        "optional": det.optional if ok else [],
        "cancelled": bool(ok and det.cancelled),
        "my_response": det.my_response if ok else "",
        "busy": det.busy if ok else "",
        "private": bool(ok and det.sensitivity in ("Private", "Confidential")),
        "recurring": item_type in ("Occurrence", "Exception"),
        "body": cleaner.tidy(det.body) if ok and det.body else "",
        "detail_missing": not ok,
    }


# ---------------------------------------------------------------- 내 일정 / 참고

MINE, REFERENCE = "내 일정", "참고"


@dataclass
class Me:
    addresses: set
    names: set
    account: str = ""   # 'TOAMASINA\\아이디' 의 아이디

    @property
    def known(self) -> bool:
        return bool(self.addresses or self.names or self.account)


def _split_person(person: str) -> tuple[str, str]:
    m = re.match(r"^\s*(.*?)\s*<([^<>]+)>\s*$", person or "")
    if m:
        return m.group(1).strip().strip('"').lower(), m.group(2).strip().lower()
    text = (person or "").strip().lower()
    return ("", text) if "@" in text else (text.strip('"'), "")


def find_me(base_dir: str, username: str) -> Me:
    """내 주소·이름: 로그인 아이디 + 보낸편지함 메일의 보낸사람."""
    me = Me(set(), set())
    user = (username or "").strip().lower()
    if "@" in user:
        me.addresses.add(user)
    elif "\\" in user:
        me.account = user.rsplit("\\", 1)[1]
    for line in textcopy.my_sender_lines(base_dir):
        name, addr = _split_person(line)
        if addr and "@" in addr:
            me.addresses.add(addr)
            if name and name != addr:
                me.names.add(name)
    return me


def _is_me(person: str, me: Me) -> bool:
    name, addr = _split_person(person)
    if addr and (addr in me.addresses or (me.account and addr.split("@")[0] == me.account)):
        return True
    return bool(name) and name in me.names


def classify(ev: dict, me: Me) -> str:
    """[내 일정]: 내가 만들었거나 참석자에 내 이름·주소가 직접 있음. 그 밖(그룹 주소로만 초대 등)은 [참고]."""
    if ev.get("my_response") == "Organizer":
        return MINE
    attendees = list(ev.get("required") or []) + list(ev.get("optional") or [])
    if not attendees and not ev.get("organizer") and not ev.get("detail_missing"):
        return MINE  # 참석자 없는 개인 일정
    if any(_is_me(p, me) for p in attendees) or _is_me(ev.get("organizer") or "", me):
        return MINE
    return REFERENCE


# ---------------------------------------------------------------- 표시용

def _local(iso: str) -> datetime | None:
    dt = _from_iso(iso)
    return _to_local(dt) if dt else None


def _all_day_dates(ev: dict) -> tuple[date, date]:
    """종일 일정의 (첫날, 다음 날 = 끝 날짜 미포함)."""
    s = _local(ev["start"])
    e = _local(ev["end"])
    first = s.date()
    last = e.date() if e else first + timedelta(days=1)
    if last <= first:
        last = first + timedelta(days=1)
    return first, last


def _day_label(d: date) -> str:
    return "%s (%s)" % (d.strftime("%Y-%m-%d"), _WEEKDAYS[d.weekday()])


def _time_label(ev: dict) -> str:
    if ev["all_day"]:
        first, last = _all_day_dates(ev)
        days = (last - first).days
        return "종일" if days == 1 else "종일 (%d일간, ~%s)" % (days, (last - timedelta(days=1)).strftime("%m-%d"))
    s, e = _local(ev["start"]), _local(ev["end"])
    if not s:
        return "시간 모름"
    if not e:
        return s.strftime("%H:%M")
    if e.date() != s.date():
        return "%s ~ %s" % (s.strftime("%H:%M"), e.strftime("%m-%d %H:%M"))
    return "%s~%s" % (s.strftime("%H:%M"), e.strftime("%H:%M"))


_RESPONSE = {"Organizer": "내가 주최", "Accept": "수락", "Tentative": "미정", "Decline": "거절",
             "NoResponseReceived": "응답 안 함", "Unknown": ""}
_BUSY = {"Free": "한가함", "Tentative": "미정", "Busy": "바쁨", "OOF": "부재중", "WorkingElsewhere": "다른 곳에서 근무"}


def _status(ev: dict) -> str:
    parts = []
    resp = _RESPONSE.get(ev["my_response"], ev["my_response"])
    if resp:
        parts.append("내 응답: " + resp)
    if ev["busy"] and ev["busy"] != "Busy":
        parts.append("표시: " + _BUSY.get(ev["busy"], ev["busy"]))
    if ev["recurring"]:
        parts.append("반복 일정")
    if ev["private"]:
        parts.append("비공개")
    return " · ".join(parts)


def _title(ev: dict) -> str:
    return ev["subject"].strip() or "(제목 없음)"


def _tag(ev: dict) -> str:
    return "[%s]" % ev.get("_class", REFERENCE)


def _sort_key(ev: dict):
    return (ev["start"] or "9999", 0 if ev["all_day"] else 1, ev["subject"], ev["uid"])


def _event_day(ev: dict) -> date | None:
    if ev["all_day"]:
        return _all_day_dates(ev)[0]
    s = _local(ev["start"])
    return s.date() if s else None


def render_month(month: str, events: list[dict]) -> str:
    out = ["# %s 일정" % month, ""]
    day = None
    for ev in sorted(events, key=_sort_key):
        d = _event_day(ev)
        if d != day:
            day = d
            out += ["## %s" % (_day_label(d) if d else "날짜 모름"), ""]
        out += ["### %s %s %s" % (_tag(ev), _time_label(ev), _title(ev)), ""]
        if ev["location"]:
            out.append("- 장소: " + ev["location"])
        if ev["organizer"]:
            out.append("- 주최자: " + ev["organizer"])
        if ev["required"]:
            out.append("- 필수 참석자: " + "; ".join(ev["required"]))
        if ev["optional"]:
            out.append("- 선택 참석자: " + "; ".join(ev["optional"]))
        status = _status(ev)
        if status:
            out.append("- 상태: " + status)
        if ev["detail_missing"]:
            out.append("- (상세 내용을 받지 못함. 다음 실행 때 다시 시도)")
        out.append("- 일정 ID: " + ev["uid"])
        out += ["", ev["body"] or "(내용 없음)", ""]
    return "\n".join(out).rstrip() + "\n"


def render_upcoming(events: list[dict], window_start: datetime, window_end: datetime,
                    fetched_at: datetime) -> str:
    out = ["# 다가오는 일정", "",
           "- 기간: %s ~ %s" % (_day_label(_to_local(window_start).date()),
                               _day_label(_to_local(window_end - timedelta(seconds=1)).date())),
           "- 받은 시각: %s" % _to_local(fetched_at).strftime("%Y-%m-%d %H:%M"),
           "- 일정 수: %d (내 일정 %d · 참고 %d)" % (
               len(events), sum(1 for ev in events if ev.get("_class") == MINE),
               sum(1 for ev in events if ev.get("_class") != MINE)),
           "- [내 일정]: 내가 만들었거나 참석자에 내 이름이 직접 있는 일정. "
           "[참고]: 그룹 주소로만 초대된 일정 등. 회사에서 취소된 일정은 뺐습니다.",
           "- 상세 내용(본문·참석자)은 같은 폴더의 YYYY-MM.md 파일에 있습니다.", ""]
    day = None
    for ev in sorted(events, key=_sort_key):
        d = _event_day(ev)
        if d != day:
            day = d
            out += ["", "## %s" % (_day_label(d) if d else "날짜 모름")]
        line = "- %s %s %s" % (_tag(ev), _time_label(ev), _title(ev))
        extra = []
        if ev["location"]:
            extra.append(ev["location"])
        if ev["organizer"]:
            extra.append("주최: " + ev["organizer"].split(" <")[0])
        resp = _RESPONSE.get(ev["my_response"], ev["my_response"])
        if resp:
            extra.append(resp)
        if extra:
            line += " — " + " · ".join(extra)
        out.append(line)
    if not events:
        out.append("(이 기간에 일정이 없습니다)")
    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------- .ics

def _ics_text(value: str) -> str:
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    return (value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\n", "\\n"))


def _fold(line: str) -> list[str]:
    """한 줄 75바이트 제한 (UTF-8 글자를 중간에 자르지 않는다)."""
    out, cur, size, limit = [], "", 0, 75
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > limit:
            out.append(cur)
            cur, size, limit = " ", 1, 75
        cur += ch
        size += n
    out.append(cur)
    return out


_URL = re.compile(r"\b(?:https?|tel|sips?|mailto|callto|msteams):\S+|\bwww\.\S+", re.I)
_PHONE = re.compile(r"\+?\(?\d[\d\s().\-/]{6,}\d")


def _scrub(text: str) -> str:
    """링크(Teams 등)와 전화번호를 지운다."""
    text = _URL.sub(" ", text or "")
    text = _PHONE.sub(lambda m: m.group(0) if sum(c.isdigit() for c in m.group(0)) < 7
                      or re.fullmatch(r"\d{4}-\d{2}-\d{2}", m.group(0).strip()) else " ", text)
    text = re.sub(r"\s+", " ", text).strip(" ;,-/|")
    return text


def render_ics(events: list[dict], stamp: datetime) -> str:
    """구글 캘린더 등에 가져갈 일정 파일: [내 일정]만, 제목·시간·장소만.

    참석자·본문·전화번호·Teams 링크는 넣지 않는다 (초대 메일로 오인되지도 않는다).
    """
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//MailBackup//Calendar Export//KO",
             "CALSCALE:GREGORIAN", "METHOD:PUBLISH", "X-WR-CALNAME:" + _ics_text("회사 일정")]
    dtstamp = stamp.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for ev in sorted(events, key=_sort_key):
        if not ev["start"] or ev["cancelled"] or ev.get("_class") != MINE:
            continue
        lines += ["BEGIN:VEVENT", "UID:" + _ics_text(ev["uid"]), "DTSTAMP:" + dtstamp]
        if ev["all_day"]:
            first, last = _all_day_dates(ev)
            lines += ["DTSTART;VALUE=DATE:" + first.strftime("%Y%m%d"),
                      "DTEND;VALUE=DATE:" + last.strftime("%Y%m%d")]
        else:
            lines.append("DTSTART:" + _from_iso(ev["start"]).strftime("%Y%m%dT%H%M%SZ"))
            if ev["end"]:
                lines.append("DTEND:" + _from_iso(ev["end"]).strftime("%Y%m%dT%H%M%SZ"))
        lines.append("SUMMARY:" + _ics_text(_scrub(ev["subject"]) or "(제목 없음)"))
        location = _scrub(ev["location"])
        if location:
            lines.append("LOCATION:" + _ics_text(location))
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    folded = []
    for line in lines:
        folded += _fold(line)
    return "\r\n".join(folded) + "\r\n"


# ---------------------------------------------------------------- 위젯용 JSON

def render_widget(events: list[dict], window_start: datetime, window_end: datetime,
                  generated_at: datetime) -> str:
    """바탕화면 위젯용: 앞으로의 일정 (취소 제외), 제목·시간·장소·내 일정 여부만.

    종일 일정의 start/end 는 현지 0시 (end 는 끝난 다음 날 0시). range_end 는 마지막 날 (포함).
    """
    def stamp(dt: datetime) -> str:
        return _to_local(dt).isoformat(timespec="seconds")

    items = []
    for ev in sorted(events, key=_sort_key):
        if not ev["start"] or ev["cancelled"]:
            continue
        if ev["all_day"]:
            first, last = _all_day_dates(ev)
            tz = _to_local(window_start).tzinfo
            start = datetime(first.year, first.month, first.day, tzinfo=tz)
            end = datetime(last.year, last.month, last.day, tzinfo=tz)
        else:
            start = _from_iso(ev["start"])
            end = _from_iso(ev["end"]) if ev["end"] else start
        items.append({
            "uid": ev["uid"],
            "title": _scrub(ev["subject"]) or "(제목 없음)",
            "start": stamp(start),
            "end": stamp(end),
            "all_day": bool(ev["all_day"]),
            "location": _scrub(ev["location"]),
            "mine": ev.get("_class") == MINE,
        })
    data = {
        "generated_at": stamp(generated_at),
        "range_start": _to_local(window_start).date().isoformat(),
        "range_end": _to_local(window_end - timedelta(seconds=1)).date().isoformat(),
        "events": items,
    }
    return json.dumps(data, ensure_ascii=False, indent=1) + "\n"


# ---------------------------------------------------------------- 실행

def _write(path: str, text: str, newline: str = "") -> None:
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8", newline=newline) as fh:
        fh.write(text)
    os.replace(tmp, path)


def _load_state(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        events = data.get("events", {}) if isinstance(data, dict) else {}
        return events if isinstance(events, dict) else {}
    except (OSError, ValueError):
        return {}


def window(weeks: int, now: datetime | None = None) -> tuple[datetime, datetime]:
    """(오늘 0시, 오늘 0시 + N주) — 이 PC의 현지 시간 기준."""
    now = _to_local(now or datetime.now(timezone.utc))
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(weeks=weeks)


def run_calendar(client: ews.EwsClient, base_dir: str, weeks: int, on_progress=None,
                 stop_event=None, logger: logging.Logger | None = None,
                 now: datetime | None = None) -> CalendarResult:
    log = logger or logging.getLogger("mailbackup")
    weeks = max(1, min(MAX_WEEKS, int(weeks)))
    res = CalendarResult(weeks=weeks)
    now = now or datetime.now(timezone.utc)
    win_start, win_end = window(weeks, now)

    def report(stage: str):
        if on_progress:
            on_progress(stage)

    def check_stop():
        if stop_event is not None and stop_event.is_set():
            raise Stopped()

    if not client.auth_scheme:
        report("서버에 연결하는 중…")
        client.connect()

    report("일정 목록을 확인하는 중…")
    refs = client.calendar_view(win_start, win_end)

    details: dict[str, ews.CalendarDetail] = {}
    for i in range(0, len(refs), BATCH):
        check_stop()
        report("일정 내용을 받는 중… (%d / %d)" % (min(i + BATCH, len(refs)), len(refs)))
        for det in client.get_calendar_items([r.item_id for r in refs[i:i + BATCH]]):
            details[det.item_id] = det

    fetched: dict[str, dict] = {}
    for ref in refs:
        det = details.get(ref.item_id)
        ev = _event_from(ref, det)
        if ev["detail_missing"]:
            res.failed += 1
        fetched[ev["uid"]] = ev

    # 지난 일정은 남기고, 오늘 이후 일정은 서버 내용으로 바꾼다.
    state_dir = os.path.join(base_dir, "상태")
    os.makedirs(state_dir, exist_ok=True)
    state_path = os.path.join(state_dir, STATE_FILE)
    old = _load_state(state_path)
    win_start_iso = _iso(win_start)
    merged = {}
    for key, ev in old.items():
        if not isinstance(ev, dict) or "start" not in ev:
            continue
        if key in fetched:
            continue
        if (ev.get("start") or "") >= win_start_iso:
            if not ev.get("cancelled"):
                res.removed += 1  # 오늘 이후인데 서버에 없음 → 삭제된 일정
            continue
        merged[key] = ev
    for key, ev in fetched.items():
        prev = old.get(key)
        if prev is None:
            if not ev["cancelled"]:
                res.new += 1
        elif ev["cancelled"] and not prev.get("cancelled"):
            res.removed += 1  # 이번에 취소됨
        elif prev != ev:
            # 상세를 이번에 못 받았으면 지난번에 받은 상세를 그대로 둔다
            if ev["detail_missing"] and isinstance(prev, dict) and not prev.get("detail_missing"):
                ev = dict(prev, start=ev["start"], end=ev["end"], subject=ev["subject"] or prev["subject"])
            if prev != ev:
                res.changed += 1
        merged[key] = ev
    res.total = len(merged)

    # 쓰기
    out_dir = os.path.join(base_dir, OUT_DIR)
    os.makedirs(out_dir, exist_ok=True)
    me = find_me(base_dir, getattr(client, "_username", ""))
    res.me_known = me.known
    events = []  # 회사에서 취소된 일정은 결과 파일에서 뺀다 (기록에는 남김)
    for ev in merged.values():
        if not ev.get("cancelled"):
            events.append(dict(ev, _class=classify(ev, me)))
    for key, ev in fetched.items():
        if not ev["cancelled"]:
            res.in_range += 1
            if classify(merged[key], me) == MINE:
                res.mine += 1
    res.reference = res.in_range - res.mine
    _write(os.path.join(out_dir, ICS_FILE), render_ics(events, now))
    upcoming = [ev for ev in events if (ev["end"] or ev["start"]) > win_start_iso and ev["start"] < _iso(win_end)]
    _write(os.path.join(out_dir, UPCOMING_FILE), render_upcoming(upcoming, win_start, win_end, now))
    _write(os.path.join(out_dir, WIDGET_FILE), render_widget(upcoming, win_start, win_end, now), newline="\n")
    months: dict[str, list[dict]] = {}
    for ev in events:
        d = _event_day(ev)
        months.setdefault(d.strftime("%Y-%m") if d else "날짜없음", []).append(ev)
    for month, evs in months.items():
        _write(os.path.join(out_dir, month + ".md"), render_month(month, evs))
    for name in os.listdir(out_dir):  # 일정이 모두 사라진 달의 파일 정리 (이 프로그램이 만든 이름만)
        if _MONTH_FILE.match(name) and name[:-3] not in months:
            try:
                os.remove(os.path.join(out_dir, name))
            except OSError:
                pass
    _write(state_path, json.dumps({"version": 1, "events": merged}, ensure_ascii=False))

    log.info("일정: 앞으로 %d주 %d개 (내 일정 %d, 참고 %d / 새로 %d, 바뀜 %d, 취소·삭제 %d, 상세 실패 %d), "
             "전체 기록 %d개%s", weeks, res.in_range, res.mine, res.reference, res.new, res.changed,
             res.removed, res.failed, res.total, "" if me.known else ", 내 주소 모름")
    return res
