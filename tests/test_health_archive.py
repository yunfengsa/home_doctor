from concurrent.futures import ThreadPoolExecutor
from datetime import date as calendar_date
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "health_archive.py"


class HealthArchiveTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.archive = Path(directory.name) / "private" / "health-records.md"

    def command(self, command):
        return [sys.executable, str(SCRIPT), "--archive", str(self.archive), command]

    def call(self, command, payload=None, *, succeeds=True):
        result = subprocess.run(
            self.command(command),
            input=json.dumps(payload, ensure_ascii=False) if payload is not None else None,
            capture_output=True,
            encoding="utf-8",
            timeout=10,
        )
        if succeeds:
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        else:
            self.assertNotEqual(result.returncode, 0)
        return json.loads(result.stdout)

    def remember(self, **fields):
        payload = {"member": "合成甲", "kind": "头痛", "source": "合成自述"}
        return self.call("remember", payload | fields)

    def query(self, **fields):
        payload = {"member": "合成甲", "kind": "头痛", "mode": "count"}
        return self.call("query", payload | fields)

    def test_two_distinct_episodes_and_a_next_day_follow_up_count_as_two(self):
        first = self.remember(kind="头疼", fact="上午头痛", date="2026-03-06")
        self.remember(fact="当晚另一次头痛", date="2026-03-06", distinct=True)
        self.remember(
            fact="上午开始的那次延续到次日", date="2026-03-07", event_id=first["event_id"]
        )

        self.assertEqual(self.query()["count"], 2)
        self.assertEqual(self.query(mode="latest")["same_date_count"], 2)

    def test_latest_uses_known_onset_and_reports_uncertain_same_day_candidates(self):
        evening = self.remember(fact="晚上发作", date="2026-03-06", time="22:00")
        self.remember(fact="补记早上另一次发作", date="2026-03-06", time="08:00", distinct=True)

        latest = self.query(mode="latest")
        self.assertEqual(latest["record"]["event_id"], evening["event_id"])
        self.assertEqual(latest["record"]["time"], "22:00")

        unspecified = self.remember(fact="当天另外一次发作", date="2026-03-06", distinct=True)
        latest = self.query(mode="latest")
        self.assertIsNone(latest["record"])
        self.assertEqual(latest["same_date_count"], 3)
        self.assertEqual(
            {event["event_id"] for event in latest["candidates"]},
            {evening["event_id"], unspecified["event_id"]},
        )

    def test_an_identical_write_is_reused_and_an_unclear_episode_stays_pending(self):
        event = self.remember(fact="午后头痛", date="2026-04-10")
        retry = self.remember(fact="午后头痛", date="2026-04-10")
        uncertain = self.remember(fact="晚饭前也疼，可能是同一次", date="2026-04-10")

        self.assertEqual(retry["event_id"], event["event_id"])
        self.assertTrue(uncertain["pending"])
        summary = self.query()
        self.assertEqual((summary["count"], summary["pending_count"]), (1, 1))

    def test_distinct_write_retries_are_idempotent_with_or_without_a_write_id(self):
        fields = {"fact": "明确的另一回合成发作", "date": "2026-04-10", "distinct": True}
        first = self.remember(**fields)
        self.assertEqual(self.remember(**fields)["event_id"], first["event_id"])

        separate = self.remember(**fields, write_id="synthetic-separate-episode")
        self.assertNotEqual(separate["event_id"], first["event_id"])
        self.remember(event_id=separate["event_id"], fact="更正后的合成描述", replace=True, time="12:30")
        retry = self.remember(**fields, write_id="synthetic-separate-episode")
        self.assertEqual((retry["event_id"], retry["action"]), (separate["event_id"], "unchanged"))
        self.assertEqual(self.remember(**fields)["event_id"], first["event_id"])
        self.assertEqual(self.query()["count"], 2)

        conflict = self.call("remember", fields | {
            "fact": "不同合成情况", "member": "合成甲", "kind": "头痛", "source": "合成自述",
            "write_id": "synthetic-separate-episode",
        }, succeeds=False)
        self.assertEqual(conflict["error"]["code"], "write_conflict")
        self.assertEqual(self.query()["count"], 2)

    def test_count_returns_an_inclusive_date_range_and_bounded_sources(self):
        for day in range(1, 8):
            self.remember(
                fact=f"第 {day} 条合成详情",
                source="报告来源" * 300,
                date=f"2026-05-0{day}",
            )
        self.remember(fact="日期不详的另一次合成发作", distinct=True)
        self.remember(fact="待核对详情", date="2026-05-03", pending=True)

        summary = self.query(kind="头疼", start="2026-05-02", end="2026-05-06", limit=100)

        self.assertEqual((summary["count"], summary["pending_count"], summary["undated_count"]), (5, 1, 1))
        self.assertEqual(summary["range"], {"start": "2026-05-02", "end": "2026-05-06"})
        self.assertEqual(summary["data_range"], {"start": "2026-05-02", "end": "2026-05-06"})
        self.assertEqual(len(summary["references"]), 3)
        self.assertEqual(len(summary["pending_references"]), 1)
        self.assertNotIn("合成详情", json.dumps(summary, ensure_ascii=False))
        self.assertLess(len(json.dumps(summary, ensure_ascii=False)), 1600)

    def test_latest_and_dated_lists_keep_dated_follow_up_in_its_episode(self):
        self.remember(fact="较早一次", date="2026-05-01")
        event = self.remember(fact="明确发作", date="2026-05-02")
        self.remember(
            fact="次日停止，合成备注", source="合成代述", date="2026-05-03", event_id=event["event_id"]
        )
        self.remember(fact="新近待核对", date="2026-05-04", pending=True)
        self.remember(fact="日期不详的另一回", distinct=True)

        latest = self.query(mode="latest")
        self.assertEqual(latest["record"]["event_id"], event["event_id"])
        self.assertEqual(latest["pending_count"], 1)
        result = self.query(mode="list", start="2026-05-02", end="2026-05-04", limit=2)
        self.assertTrue(result["records"][0]["pending"])
        self.assertEqual(result["records"][1]["date"], "2026-05-02")
        self.assertEqual(
            result["records"][1]["facts"][1],
            {"fact": "次日停止，合成备注", "source": "合成代述", "date": "2026-05-03"},
        )
        by_keyword = self.query(mode="list", keyword="合成备注", limit=1)
        self.assertEqual([record["event_id"] for record in by_keyword["records"]], [event["event_id"]])

    def test_explicit_correction_preserves_the_original_date_and_source_history(self):
        event = self.remember(fact="合成旧描述", date="2026-06-10", source="合成自述")
        correction = {
            "event_id": event["event_id"],
            "fact": "合成更正描述",
            "source": "合成复核报告",
            "replace": True,
        }
        self.remember(**correction)
        self.remember(**correction)

        current = self.query(mode="latest", include_history=True)["record"]
        self.assertEqual(current["event_id"], event["event_id"])
        self.assertEqual(current["date"], "2026-06-10")
        self.assertEqual(current["facts"], [{"fact": "合成更正描述", "source": "合成复核报告", "date": None}])
        self.assertEqual(
            current["history"],
            [{"fact": "合成旧描述", "source": "合成自述", "date": "2026-06-10"}],
        )
        self.assertEqual(self.query(keyword="旧描述")["count"], 0)

    def test_targeted_correction_keeps_unaffected_facts_and_requires_history_opt_in(self):
        saved = self.remember(fact="开始时的合成症状", source="合成报告", date="2026-06-10")
        event_id = saved["event_id"]
        self.remember(
            event_id=event_id, fact="次日仍有合成症状", source="合成代述", date="2026-06-11"
        )
        old, unchanged = self.query(mode="latest")["record"]["facts"]

        correction = {
            "event_id": event_id, "replace": True, "previous_fact": old,
            "fact": "核对后的合成症状", "source": "合成复核报告",
        }
        self.remember(**correction)
        self.assertEqual(self.remember(**correction)["action"], "unchanged")
        latest = self.query(mode="latest")["record"]
        self.assertNotIn("history", latest)
        self.assertEqual(latest["date"], "2026-06-10")
        self.assertEqual(latest["facts"], [
            {"fact": "核对后的合成症状", "source": "合成复核报告", "date": "2026-06-10"},
            unchanged,
        ])
        self.assertNotIn("history", self.query(mode="list")["records"][0])
        self.assertEqual(self.query(mode="list", include_history=True)["records"][0]["history"], [old])

    def test_confirmed_duplicate_merges_into_existing_episode_with_its_sources(self):
        saved = self.remember(fact="明确的合成发作", source="合成自述", date="2026-06-10")
        pending = self.remember(
            fact="待核对的合成描述", source="合成代述", date="2026-06-10", time="09:20", pending=True
        )
        self.remember(
            fact="合成补述", source="合成报告", date="2026-06-11", event_id=pending["event_id"]
        )
        summary = self.query()
        self.assertEqual((summary["count"], summary["pending_count"]), (1, 1))

        payload = {
            "member": "合成甲", "kind": "头疼",
            "event_id": saved["event_id"], "merge_event_id": pending["event_id"],
        }
        self.assertEqual(self.call("merge", payload)["action"], "merged")
        self.assertEqual(self.call("merge", payload)["action"], "unchanged")
        summary = self.query()
        self.assertEqual((summary["count"], summary["pending_count"]), (1, 0))
        current = self.query(mode="latest", include_history=True)["record"]
        self.assertEqual(current["event_id"], saved["event_id"])
        self.assertEqual(current["time"], "09:20")
        self.assertEqual(current["merged_event_ids"], [pending["event_id"]])
        self.assertEqual(current["facts"], [
            {"fact": "明确的合成发作", "source": "合成自述", "date": "2026-06-10"},
            {"fact": "待核对的合成描述", "source": "合成代述", "date": "2026-06-10"},
            {"fact": "合成补述", "source": "合成报告", "date": "2026-06-11"},
        ])
        retry = self.remember(
            fact="合成补述", source="合成报告", date="2026-06-11", event_id=pending["event_id"]
        )
        self.assertEqual((retry["event_id"], retry["action"]), (saved["event_id"], "unchanged"))

    def test_concurrent_sessions_keep_every_distinct_write(self):
        barrier = Barrier(16)

        def record(index):
            barrier.wait(timeout=10)
            member = "合成甲" if index % 2 == 0 else "合成乙"
            return self.remember(member=member, fact=f"合成情况 {index}", date="2026-06-01", distinct=True)

        with ThreadPoolExecutor(max_workers=16) as sessions:
            saved = list(sessions.map(record, range(16)))

        self.assertEqual(len({event["event_id"] for event in saved}), 16)
        self.assertEqual(self.query(member="合成甲")["count"], 8)
        self.assertEqual(self.query(member="合成乙")["count"], 8)

    def test_member_directory_and_queries_keep_event_identifiers_isolated(self):
        first = self.remember(member="合成甲Ａ", fact="合成甲的发作", date="2026-06-01")
        self.remember(member="合成乙", fact="合成乙的发作", date="2026-06-01")
        self.remember(member="合成甲a", fact="合成甲的补述", event_id=first["event_id"])

        error = self.call("remember", {
            "member": "合成乙", "kind": "头痛", "fact": "不能写入的补述", "source": "合成代述",
            "event_id": first["event_id"],
        }, succeeds=False)
        self.assertEqual(error["error"]["code"], "event_not_found")
        self.assertEqual(self.call("members")["members"], ["合成甲Ａ", "合成乙"])
        events = self.query(member="合成乙", mode="list")["records"]
        self.assertEqual([fact["fact"] for fact in events[0]["facts"]], ["合成乙的发作"])

    def test_unicode_kind_can_be_read_after_write_and_in_the_legacy_form(self):
        original_kind = "\u0399\u0344"
        saved = self.remember(kind=original_kind, fact="合成类型的事实", date="2026-06-01")
        self.assertEqual(self.query(kind=original_kind, mode="latest")["record"]["event_id"], saved["event_id"])

        content = self.archive.read_text(encoding="utf-8")
        legacy = content.replace(f'"kind": "{saved["kind"]}"', '"kind": "\u03ca\u0301"')
        self.archive.write_text(legacy, encoding="utf-8")
        self.assertEqual(self.query(kind=original_kind)["count"], 1)

    def test_keyword_lookup_discovers_records_without_a_known_kind(self):
        pollen = self.remember(kind="过敏情况", fact="接触花粉后出现合成红疹", date="2026-03-04")
        lab = self.remember(kind="花粉检查", fact="合成结果", date="2026-04-04")
        self.remember(member="合成乙", kind="过敏情况", fact="其他成员的花粉记录", date="2026-05-04")
        self.remember(kind="用药变化", fact="无关合成用药变化", date="2026-06-04")

        result = self.call("query", {"member": "合成甲", "mode": "list", "keyword": "花粉", "limit": 1})
        self.assertEqual(result["count"], 2)
        self.assertEqual(
            [(record["event_id"], record["kind"]) for record in result["records"]],
            [(lab["event_id"], "花粉检查")],
        )
        result = self.call(
            "query", {"member": "合成甲", "mode": "list", "keyword": "花粉", "end": "2026-04-01"}
        )
        self.assertEqual([record["event_id"] for record in result["records"]], [pollen["event_id"]])

        error = self.call("query", {"member": "合成甲", "mode": "list"}, succeeds=False)
        self.assertEqual(error["error"]["code"], "invalid_input")

    def test_remember_always_records_recorded_date_and_remains_legacy_compatible(self):
        today = calendar_date.today().isoformat()
        undated = self.remember(kind="肠鸣", fact="近期反复饭后肠鸣")
        self.assertIsNone(undated["date"])
        self.assertEqual(undated["recorded_date"], today)

        listed = self.query(kind="肠鸣", mode="list")["records"][0]
        self.assertEqual(listed["recorded_date"], today)
        counted = self.query(kind="肠鸣", mode="count")
        self.assertEqual(counted["references"][0]["recorded_date"], today)

        # 旧档案缺少 recorded_date 字段时仍可正常读取，后续更新自动补齐记录日期
        content = self.archive.read_text(encoding="utf-8")
        legacy = content.replace(f'      "recorded_date": "{today}",\n', "")
        self.archive.write_text(legacy, encoding="utf-8")
        legacy_record = self.query(kind="肠鸣", mode="list")["records"][0]
        self.assertIsNone(legacy_record["recorded_date"])
        updated = self.remember(kind="肠鸣", fact="补充：饭后半小时明显", event_id=undated["event_id"])
        self.assertEqual(updated["recorded_date"], today)

    def test_invalid_payloads_fail_without_adding_records(self):
        self.remember(fact="已有合成记录", date="2026-06-01")
        base = {"member": "合成甲", "kind": "头痛", "fact": "无效合成记录", "source": "合成自述"}
        for fields in (
            {"member": ["合成甲", "合成乙"]},
            {"date": "2026-02-30"},
            {"pending": "false"},
            {"replace": True},
        ):
            with self.subTest(fields=fields):
                error = self.call("remember", base | fields, succeeds=False)
                self.assertEqual(error["error"]["code"], "invalid_input")
        error = self.call("query", {
            "member": "合成甲", "kind": "头痛", "mode": "count",
            "start": "2026-06-02", "end": "2026-06-01",
        }, succeeds=False)
        self.assertEqual(error["error"]["code"], "invalid_input")
        self.assertEqual(self.query()["count"], 1)

    def test_an_unrecognized_archive_is_not_overwritten(self):
        self.archive.parent.mkdir()
        original = "# 待整理的合成材料\n\n已有合成文本。\n".encode()
        self.archive.write_bytes(original)

        for command, payload in (
            ("members", None),
            ("remember", {"member": "合成甲", "kind": "头痛", "fact": "合成新事实", "source": "合成自述"}),
        ):
            with self.subTest(command=command):
                error = self.call(command, payload, succeeds=False)
                self.assertEqual(error["error"]["code"], "invalid_archive")
        self.assertEqual(self.archive.read_bytes(), original)

    def test_duplicate_event_identifiers_in_the_archive_are_rejected(self):
        first = self.remember(fact="合成甲的记录")
        second = self.remember(member="合成乙", fact="合成乙的记录")
        original = self.archive.read_text(encoding="utf-8")
        damaged = original.replace(second["event_id"], first["event_id"])
        self.archive.write_text(damaged, encoding="utf-8")

        error = self.call("query", {"member": "合成甲", "kind": "头痛", "mode": "list"}, succeeds=False)

        self.assertEqual(error["error"]["code"], "invalid_archive")
        self.assertEqual(self.archive.read_text(encoding="utf-8"), damaged)


if __name__ == "__main__":
    unittest.main()
