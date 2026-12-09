"""从 Codex 会话维护和查询仓库内的家庭健康档案。"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import date as calendar_date
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import unicodedata
from uuid import uuid4


DEFAULT_ARCHIVE = Path(__file__).resolve().parents[1] / "private" / "health-records.md"
ARCHIVE_HEADER = "# 家庭健康档案\n\n<!-- health-archive:v1 -->"
MEMBER_SECTION = "\n\n## "
DATA_HEADER = "\n\n```json\n"
DATA_FOOTER = "\n```"
MARKDOWN_ESCAPES = str.maketrans({char: f"&#{ord(char)};" for char in "\\`[]*_<>&#~"})
MAX_COUNT_REFERENCES = 3
MAX_LATEST_CANDIDATES = 10
MAX_KEYWORD_RESULTS = 10
MAX_REFERENCE_SOURCE_LENGTH = 120
DATE_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
TIME_PATTERN = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
EVENT_ID_PATTERN = re.compile(r"evt-[0-9a-f]{32}")
WRITE_ID_PATTERN = re.compile(r"[a-zA-Z0-9_-]{1,128}")
FINGERPRINT_PATTERN = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Fact:
    fact: str
    source: str
    date: str | None


@dataclass
class Event:
    event_id: str
    kind: str
    date: str | None
    pending: bool
    facts: list[Fact]
    history: list[Fact] = field(default_factory=list)
    time: str | None = None
    recorded_date: str | None = None
    merged_event_ids: list[str] = field(default_factory=list)
    distinct_writes: dict[str, str] = field(default_factory=dict)


Archive = dict[str, list[Event]]


class ArchiveError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip().casefold()


def normalized_kind(text: str) -> str:
    kind = unicodedata.normalize("NFKC", normalized(text))
    return {"头疼": "头痛"}.get(kind, kind)


def find_member(archive: Archive, name: str) -> str | None:
    key = normalized(name)
    return next((member for member in archive if normalized(member) == key), None)


def unique_json_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("JSON 对象内的字段不能重复。")
    return fields


def check_fields(value: object, required: set[str], optional: set[str] | frozenset[str] = frozenset()) -> dict:
    if not isinstance(value, dict) or not required <= value.keys() or value.keys() - required - optional:
        raise ValueError(f"需要 JSON 对象，必填字段为 {'、'.join(sorted(required))}，只接受已定义的字段。")
    return value


def text_field(value: object, name: str, *, single_line: bool = False) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"{name} 需要非空文本。")
    value = value.strip()
    if single_line and (len(value.splitlines()) != 1 or any(unicodedata.category(c) == "Cc" for c in value)):
        raise ValueError(f"{name} 需要单行文本。")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ValueError(f"{name} 需要有效的 Unicode 文本。") from None
    return value


def date_field(value: object, name: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and DATE_PATTERN.fullmatch(value):
        try:
            calendar_date.fromisoformat(value)
        except ValueError:
            pass
        else:
            return value
    raise ValueError(f"{name} 需要有效的 YYYY-MM-DD 日期或 null。")


def time_field(value: object) -> str | None:
    if value is None or (isinstance(value, str) and TIME_PATTERN.fullmatch(value)):
        return value
    raise ValueError("time 需要有效的 HH:MM 时刻或 null。")


def event_id_field(value: object) -> str:
    if not isinstance(value, str) or EVENT_ID_PATTERN.fullmatch(value) is None:
        raise ValueError("event_id 需要档案返回的完整事件编号。")
    return value


def bool_field(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} 需要 JSON 布尔值。")
    return value


def check_remember_fields(value: object) -> dict:
    payload = check_fields(
        value, {"member", "kind", "fact", "source"},
        {"date", "time", "event_id", "pending", "replace", "previous_fact", "distinct", "write_id"},
    )
    for name in ("fact", "source"):
        payload[name] = text_field(payload[name], name)
    if "date" in payload:
        payload["date"] = date_field(payload["date"], "date")
    if "time" in payload:
        payload["time"] = time_field(payload["time"])
    if payload.get("time") and "event_id" not in payload and not payload.get("date"):
        raise ValueError("记录开始时刻需要明确的发生日期。")
    if "event_id" in payload:
        payload["event_id"] = event_id_field(payload["event_id"])
    for name in ("pending", "replace", "distinct"):
        if name in payload:
            bool_field(payload[name], name)
    if payload.get("replace") and "event_id" not in payload:
        raise ValueError("更正记录需要指定 event_id。")
    if "previous_fact" in payload:
        if not payload.get("replace"):
            raise ValueError("previous_fact 用于 replace 更正。")
        payload["previous_fact"] = parse_fact(payload["previous_fact"])
    if payload.get("distinct") and ("event_id" in payload or payload.get("pending")):
        raise ValueError("distinct 用于新增已明确独立的事件。")
    if "write_id" in payload:
        write_id = payload["write_id"]
        if not payload.get("distinct") or not isinstance(write_id, str) or not WRITE_ID_PATTERN.fullmatch(write_id):
            raise ValueError("write_id 用于 distinct 写入，需要 1 至 128 位字母、数字、下划线或连字符。")
    return payload


def check_query_fields(value: object) -> dict:
    payload = check_fields(
        value, {"member", "mode"}, {"kind", "start", "end", "keyword", "limit", "include_history"}
    )
    if payload["mode"] not in ("count", "latest", "list"):
        raise ValueError("mode 需要为 count、latest 或 list。")
    start = date_field(payload.get("start"), "start")
    end = date_field(payload.get("end"), "end")
    if start is not None and end is not None and start > end:
        raise ValueError("start 必须早于或等于 end。")
    if "keyword" in payload:
        payload["keyword"] = text_field(payload["keyword"], "keyword")
    if "kind" not in payload and (payload["mode"] != "list" or "keyword" not in payload):
        raise ValueError("省略 kind 时需要使用 list 模式并提供 keyword。")
    if "include_history" in payload and bool_field(payload["include_history"], "include_history"):
        if payload["mode"] == "count" or "kind" not in payload:
            raise ValueError("查看更正历史需要指定 kind 并使用 list 或 latest 模式。")
    limit = payload.get("limit", 10)
    if type(limit) is not int or limit < 1:
        raise ValueError("limit 需要正整数。")
    return payload


def check_merge_fields(value: object) -> dict:
    payload = check_fields(value, {"member", "kind", "event_id", "merge_event_id"})
    for name in ("event_id", "merge_event_id"):
        payload[name] = event_id_field(payload[name])
    if payload["event_id"] == payload["merge_event_id"]:
        raise ValueError("合并需要两个不同的事件编号。")
    return payload


def read_payload(command: str) -> dict:
    try:
        value = json.load(sys.stdin.buffer, object_pairs_hook=unique_json_fields)
    except (ValueError, RecursionError):
        raise ArchiveError("invalid_input", "请输入有效且字段不重复的 JSON 对象。") from None
    try:
        validate = {"remember": check_remember_fields, "merge": check_merge_fields, "query": check_query_fields}
        payload = validate[command](value)
        for name in ("member", "kind"):
            if name in payload:
                payload[name] = text_field(payload[name], name, single_line=True)
        return payload
    except ValueError as error:
        raise ArchiveError("invalid_input", str(error)) from None


def parse_fact(value: object) -> Fact:
    data = check_fields(value, {"fact", "source", "date"})
    for name in ("fact", "source"):
        text_field(data[name], name)
    return Fact(data["fact"], data["source"], date_field(data["date"], "date"))


def parse_facts(values: object) -> list[Fact]:
    if not isinstance(values, list):
        raise ValueError("档案内的事实需要是列表。")
    return [parse_fact(value) for value in values]


def dates_match_facts(date: str | None, facts: list[Fact]) -> bool:
    return all(fact.date is None or (date is not None and date <= fact.date) for fact in facts)


def parse_event(value: object) -> Event:
    data = check_fields(
        value, {"event_id", "kind", "date", "pending", "facts", "history"},
        {"time", "recorded_date", "merged_event_ids", "distinct_writes"},
    )
    kind = text_field(data["kind"], "kind", single_line=True)
    facts = parse_facts(data["facts"])
    date = date_field(data["date"], "date")
    time = time_field(data.get("time"))
    recorded_date = date_field(data.get("recorded_date"), "recorded_date")
    if kind != data["kind"] or not facts:
        raise ValueError("档案内的事件需要有效类型和至少一条现行事实。")
    if not dates_match_facts(date, facts):
        raise ValueError("档案内的发生日期与现行事实的日期不一致。")
    if time is not None and date is None:
        raise ValueError("档案内的开始时刻需要对应的发生日期。")
    merged_event_ids = data.get("merged_event_ids", [])
    if not isinstance(merged_event_ids, list):
        raise ValueError("档案内已归并的事件编号需要是列表。")
    distinct_writes = data.get("distinct_writes", {})
    if not isinstance(distinct_writes, dict) or any(
        not isinstance(digest, str) or not FINGERPRINT_PATTERN.fullmatch(digest)
        or (not WRITE_ID_PATTERN.fullmatch(key) and key != f"implicit:{digest}")
        for key, digest in distinct_writes.items()
    ):
        raise ValueError("档案内的独立事件写入编号无效。")
    return Event(
        event_id_field(data["event_id"]), normalized_kind(kind), date, bool_field(data["pending"], "pending"),
        facts, parse_facts(data["history"]), time, recorded_date,
        [event_id_field(item) for item in merged_event_ids], distinct_writes,
    )


def parse_archive(content: str) -> Archive:
    header, *sections = content.rstrip("\n").split(MEMBER_SECTION)
    if header != ARCHIVE_HEADER:
        raise ValueError("无法识别档案标题或版本。")
    archive: Archive = {}
    member_keys: set[str] = set()
    event_ids: set[str] = set()
    write_ids: set[str] = set()
    for section in sections:
        heading, opening, data = section.partition(DATA_HEADER)
        if not opening or not data.endswith(DATA_FOOTER):
            raise ValueError("家庭成员分节的边界不完整。")
        block = check_fields(
            json.loads(data.removesuffix(DATA_FOOTER), object_pairs_hook=unique_json_fields),
            {"member", "events"},
        )
        member = text_field(block["member"], "member", single_line=True)
        key = normalized(member)
        if heading != member.translate(MARKDOWN_ESCAPES) or member != block["member"] or key in member_keys:
            raise ValueError("家庭成员分节重复或名称不一致。")
        member_keys.add(key)
        if not isinstance(block["events"], list):
            raise ValueError("家庭成员的事件需要是列表。")
        events = [parse_event(record) for record in block["events"]]
        for event in events:
            for event_id in [event.event_id, *event.merged_event_ids]:
                if event_id in event_ids:
                    raise ValueError("事件编号重复。")
                event_ids.add(event_id)
            if write_ids.intersection(event.distinct_writes):
                raise ValueError("独立事件的写入编号重复。")
            write_ids.update(event.distinct_writes)
        archive[member] = events
    return archive


def read_archive(path: Path) -> Archive:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    try:
        with os.fdopen(descriptor, encoding="utf-8") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError("档案路径需要指向常规文件。")
            return parse_archive(handle.read())
    except (ValueError, RecursionError) as error:
        if isinstance(error, (UnicodeError, json.JSONDecodeError, RecursionError)):
            raise ArchiveError("invalid_archive", "健康档案内容损坏或编码无法识别。") from None
        raise ArchiveError("invalid_archive", str(error)) from None


def write_archive(path: Path, archive: Archive) -> None:
    sections = [ARCHIVE_HEADER]
    for member, events in archive.items():
        data = {"member": member, "events": [asdict(event) for event in events]}
        sections.append(
            member.translate(MARKDOWN_ESCAPES)
            + DATA_HEADER
            + json.dumps(data, ensure_ascii=False, indent=2)
            + DATA_FOOTER
        )
    # 先在同一目录写好完整文件，再原子替换档案。
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
    ) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(MEMBER_SECTION.join(sections) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def update_event(event: Event, fact: Fact, payload: dict) -> str:
    action = "unchanged"
    if payload.get("replace", False):
        previous = payload.get("previous_fact")
        if previous is not None:
            if previous not in event.facts:
                if previous in event.history and (fact in event.facts or fact in event.history):
                    return "unchanged"
                raise ArchiveError("fact_not_found", "更正目标已变化，请重新核对现行事实。")
            if fact != previous:
                index = event.facts.index(previous)
                event.history.append(previous)
                event.facts[index:index + 1] = [] if fact in event.facts else [fact]
                action = "replaced"
        elif event.facts != [fact]:
            event.history.extend(event.facts)
            event.facts = [fact]
            action = "replaced"
        if "date" in payload and event.date != fact.date:
            event.date = fact.date
            if event.date is None:
                event.time = None
            action = "replaced"
    elif fact not in event.history:
        if fact not in event.facts:
            event.facts.append(fact)
            action = "updated"
        if fact.date is not None and (event.date is None or fact.date < event.date):
            event.date = fact.date
            event.time = None
            action = "updated"
    if "time" in payload:
        if payload["time"] is not None and (event.date is None or payload.get("date", event.date) != event.date):
            raise ArchiveError("invalid_input", "开始时刻需要对应事件的发生日期。")
        if event.time != payload["time"]:
            event.time = payload["time"]
            action = "replaced" if payload.get("replace") else "updated"
    if "pending" in payload and event.pending != payload["pending"]:
        event.pending = payload["pending"]
        if action == "unchanged":
            action = "updated"
    if not dates_match_facts(event.date, event.facts):
        raise ArchiveError("fact_date_conflict", "请核对更正的发生日期与保留事实的日期。")
    if event.recorded_date is None and action != "unchanged":
        event.recorded_date = calendar_date.today().isoformat()
    return action


def mutate(path: Path, command: str, payload: dict) -> dict:
    path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    lock_path = path.with_name(f".{path.name}.lock")
    # 锁单独保留，避免原子替换档案后锁仍指向旧文件。
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(lock_path, flags, 0o600), "rb") as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise ArchiveError("archive_io", "无法锁定健康档案。")
        fcntl.flock(lock, fcntl.LOCK_EX)
        archive = read_archive(path)
        member = find_member(archive, payload["member"]) or payload["member"]
        kind = normalized_kind(payload["kind"])
        if command == "merge":
            event, action = merge_events(archive.get(member, []), kind, payload)
        else:
            event, action = remember_event(archive, member, kind, payload)
        if action != "unchanged":
            write_archive(path, archive)
        return {
            "member": member,
            "kind": kind,
            "event_id": event.event_id,
            "date": event.date,
            "time": event.time,
            "recorded_date": event.recorded_date,
            "pending": event.pending,
            "action": action,
        }


def find_event(events: list[Event], event_id: str) -> Event:
    for event in events:
        if event_id == event.event_id or event_id in event.merged_event_ids:
            return event
    raise ArchiveError("event_not_found", "该成员和类型下找不到指定的事件编号。")


def remember_event(archive: Archive, member: str, kind: str, payload: dict) -> tuple[Event, str]:
    events = archive.setdefault(member, [])
    date = payload.get("date")
    previous = payload.get("previous_fact")
    fact = Fact(payload["fact"], payload["source"], payload.get("date", previous.date if previous else None))
    event_id = payload.get("event_id")
    related = [event for event in events if event.kind == kind]
    if event_id:
        event = find_event(related, event_id)
        return event, update_event(event, fact, payload)

    distinct = payload.get("distinct", False)
    time = payload.get("time")
    write_id = payload.get("write_id")
    receipt = {}
    if distinct:
        data = json.dumps([member, kind, fact.fact, fact.source, date, time], ensure_ascii=False)
        digest = sha256(data.encode("utf-8")).hexdigest()
        receipt_key = write_id or f"implicit:{digest}"
        for member_events in archive.values():
            for event in member_events:
                previous_digest = event.distinct_writes.get(receipt_key)
                if previous_digest is not None:
                    if previous_digest != digest:
                        raise ArchiveError("write_conflict", "该 write_id 已用于其他独立事件写入。")
                    return event, "unchanged"
        receipt[receipt_key] = digest

    matches = [] if write_id else [
        event for event in related
        if (fact in event.facts or fact in event.history) and (not distinct or event.time == time)
    ]
    if len(matches) > 1:
        raise ArchiveError("ambiguous_event", "有多条匹配事件，请核对完整事件编号。")
    if matches:
        return matches[0], "unchanged"

    uncertain = not distinct and any(
        date is None or existing.date is None or date == existing.date
        or any(item.date == date for item in existing.facts)
        for existing in related
    )
    event_id = f"evt-{uuid4().hex}"
    if any(
        event_id == item.event_id or event_id in item.merged_event_ids
        for member_events in archive.values()
        for item in member_events
    ):
        raise ArchiveError("event_id_conflict", "未能分配唯一事件编号，请重试。")
    event = Event(
        event_id, kind, date, payload.get("pending", False) or uncertain, [fact],
        time=time, recorded_date=calendar_date.today().isoformat(), distinct_writes=receipt,
    )
    events.append(event)
    return event, "created"


def merge_events(events: list[Event], kind: str, payload: dict) -> tuple[Event, str]:
    related = [event for event in events if event.kind == kind]
    target = find_event(related, payload["event_id"])
    duplicate = find_event(related, payload["merge_event_id"])
    if payload["merge_event_id"] in target.merged_event_ids:
        return target, "unchanged"
    if target is duplicate or target.pending or not duplicate.pending:
        raise ArchiveError("invalid_merge", "仅能将待核对事件归并至同一成员和类型下已确认的事件。")
    additions = [fact for fact in duplicate.facts if fact not in target.facts and fact not in target.history]
    if not dates_match_facts(target.date or duplicate.date, additions):
        raise ArchiveError("fact_date_conflict", "合并前请核对已确认的发生日期与待核对事实的日期。")
    if target.date is None:
        target.date = duplicate.date
    if target.date == duplicate.date and target.time is None:
        target.time = duplicate.time
    recorded_dates = [d for d in (target.recorded_date, duplicate.recorded_date) if d is not None]
    target.recorded_date = min(recorded_dates) if recorded_dates else calendar_date.today().isoformat()
    target.facts.extend(additions)
    target.history = list(dict.fromkeys([*target.history, *duplicate.history]))
    target.merged_event_ids.extend([duplicate.event_id, *duplicate.merged_event_ids])
    target.distinct_writes.update(duplicate.distinct_writes)
    events.remove(duplicate)
    return target, "merged"


def in_date_range(date: str | None, start: str | None, end: str | None) -> bool:
    if start is None and end is None:
        return True
    return date is not None and (start is None or date >= start) and (end is None or date <= end)


def reference(event: Event) -> dict:
    fact = event.facts[-1]
    return {
        "event_id": event.event_id,
        "date": event.date,
        "recorded_date": event.recorded_date,
        "source": fact.source[:MAX_REFERENCE_SOURCE_LENGTH],
        "source_date": fact.date,
        "source_truncated": len(fact.source) > MAX_REFERENCE_SOURCE_LENGTH,
    }


def record(event: Event, include_history: bool) -> dict:
    result = {
        "event_id": event.event_id,
        "kind": event.kind,
        "date": event.date,
        "time": event.time,
        "recorded_date": event.recorded_date,
        "pending": event.pending,
        "facts": [asdict(fact) for fact in event.facts],
    }
    if include_history:
        result["history"] = [asdict(fact) for fact in event.history]
        if event.merged_event_ids:
            result["merged_event_ids"] = event.merged_event_ids
    return result


def query(path: Path, payload: dict) -> dict:
    archive = read_archive(path)
    member = find_member(archive, payload["member"])
    if member is None:
        raise ArchiveError("member_not_found", "档案中找不到指定的家庭成员。")
    kind = normalized_kind(payload["kind"]) if "kind" in payload else None
    mode = payload["mode"]
    start = payload.get("start")
    end = payload.get("end")
    keyword = normalized(payload.get("keyword", ""))
    limit = payload.get("limit", 10)
    include_history = payload.get("include_history", False)
    related = [
        event
        for event in archive[member]
        if (kind is None or event.kind == kind)
        and (
            not keyword
            or (kind is None and normalized_kind(keyword) in event.kind)
            or any(
                keyword in normalized(fact.fact) or keyword in normalized(fact.source)
                for fact in event.facts
            )
        )
    ]
    matches = [event for event in related if in_date_range(event.date, start, end)]
    matches = sorted(reversed(matches), key=lambda event: (event.date or "", event.time or ""), reverse=True)
    confirmed = [event for event in matches if not event.pending]
    pending = [event for event in matches if event.pending]
    dated = [event.date for event in matches if event.date is not None]
    summary = {
        "member": member,
        "kind": kind,
        "mode": mode,
        "range": {"start": start, "end": end},
        "data_range": {"start": min(dated, default=None), "end": max(dated, default=None)},
        "count": len(confirmed),
        "pending_count": len(pending),
        "undated_count": sum(event.date is None for event in related),
    }
    if mode == "latest":
        latest_date = confirmed[0].date if confirmed else None
        same_date = [event for event in confirmed if latest_date is not None and event.date == latest_date]
        latest_time = same_date[0].time if same_date else None
        possible = [event for event in same_date if event.time is None or event.time == latest_time]
        summary["record"] = record(possible[0], include_history) if len(possible) == 1 else None
        summary["same_date_count"] = len(same_date)
        if len(possible) > 1:
            summary["candidate_count"] = len(possible)
            summary["candidates"] = [
                record(event, include_history) for event in possible[:min(limit, MAX_LATEST_CANDIDATES)]
            ]
    elif mode == "list":
        if kind is None:
            limit = min(limit, MAX_KEYWORD_RESULTS)
        summary["records"] = [record(event, include_history) for event in matches[:limit]]
    else:
        reference_limit = min(limit, MAX_COUNT_REFERENCES)
        summary["references"] = [reference(event) for event in confirmed[:reference_limit]]
        summary["pending_references"] = [reference(event) for event in pending[:reference_limit]]
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE, help="档案路径")
    parser.add_argument("command", choices=("members", "remember", "merge", "query"))
    arguments = parser.parse_args()
    archive_path = arguments.archive.expanduser()
    status = 0
    try:
        if arguments.command == "members":
            result = {"members": list(read_archive(archive_path))}
        else:
            payload = read_payload(arguments.command)
            if arguments.command == "query":
                result = query(archive_path, payload)
            else:
                result = mutate(archive_path, arguments.command, payload)
    except ArchiveError as error:
        result = {"error": {"code": error.code, "message": str(error)}}
        status = 2
    except OSError:
        result = {"error": {"code": "archive_io", "message": "无法访问健康档案。"}}
        status = 2
    sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
