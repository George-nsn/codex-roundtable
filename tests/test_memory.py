import tempfile
import unittest
from pathlib import Path

from memory import MemoryManager


def conversation():
    return {
        "id": "c-test",
        "topic": "高并发支付系统",
        "participant_ids": ["p-a", "p-b"],
        "messages": [
            {
                "id": "m1", "role": "user", "name": "你",
                "content": "必须兼容 MySQL 8，单机预算不能超过 8 核。",
                "created_at": "2026-11-25T10:00:00+08:00", "meta": {"status": "done"},
            },
            {
                "id": "m2", "role": "assistant", "persona_id": "p-a", "name": "架构师",
                "content": "我决定采用事件表加幂等键。我会负责补充数据库锁竞争分析。下一步需要验证峰值 3000 TPS。",
                "created_at": "2026-11-25T10:01:00+08:00", "meta": {"status": "done"},
            },
            {
                "id": "m3", "role": "assistant", "persona_id": "p-b", "name": "实现者",
                "content": "我会先实现幂等写入和重试队列。风险是重复扣款，需要确认事务边界。@架构师 请给出表结构。",
                "created_at": "2026-11-25T10:02:00+08:00", "meta": {"status": "done"},
            },
        ],
    }


PERSONAS = {
    "p-a": {"id": "p-a", "name": "架构师", "role": "系统设计"},
    "p-b": {"id": "p-b", "name": "实现者", "role": "工程实现"},
}


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = MemoryManager(Path(self.tmp.name))
        self.conv = conversation()

    def tearDown(self):
        self.tmp.cleanup()

    def test_rolling_summary_and_persona_cards(self):
        result = self.memory.observe(self.conv, PERSONAS, threshold=1)
        self.assertTrue(result["updated"])
        summary = self.memory.load_summary("c-test", self.conv)
        self.assertTrue(summary["summary"])
        self.assertTrue(any("幂等" in item["text"] for item in summary["decisions"]))
        self.assertTrue(any("MySQL" in item["text"] for item in summary["constraints"]))
        cards = {card["persona_id"]: card for card in self.memory.list_personas("c-test", self.conv, PERSONAS)}
        self.assertTrue(cards["p-a"]["commitments"])
        self.assertTrue(cards["p-b"]["known_facts"])
        self.assertEqual(cards["p-b"]["relationships"][0]["name"], "架构师")

    def test_hybrid_search_and_vectors(self):
        self.memory.sync_index(self.conv)
        rows = self.memory.search("c-test", "重复扣款", limit=5, conv=self.conv)
        self.assertTrue(rows)
        self.assertEqual(rows[0]["message_id"], "m3")
        self.assertIn(rows[0]["source"], {"hybrid", "vector", "fts"})
        stats = self.memory.index_stats("c-test")
        self.assertEqual(stats["docs"], 3)
        self.assertEqual(stats["vectors"], 3)

    def test_graph_and_timeline(self):
        self.memory.observe(self.conv, PERSONAS, threshold=1)
        graph = self.memory.build_graph(self.conv, PERSONAS)
        ids = {node["id"] for node in graph["nodes"]}
        self.assertIn("persona:p-a", ids)
        self.assertTrue(any(node_id.startswith("decision:") for node_id in ids))
        timeline = self.memory.timeline("c-test", self.conv)
        self.assertTrue(timeline)
        self.assertTrue(all("time" in item for item in timeline))

    def test_pin_and_injection(self):
        self.memory.observe(self.conv, PERSONAS, threshold=1)
        self.memory.pin_message(self.conv, "m2", "核心方案")
        context = self.memory.compose_context(self.conv, PERSONAS["p-b"], query="幂等")
        self.assertIn("核心方案", context["combined"])
        self.assertIn("角色长期记忆卡", context["combined"])
        self.assertIn("会议滚动摘要", context["combined"])
        self.assertGreater(context["stats"]["total_chars"], 0)
        self.memory.unpin_message("c-test", "m2")
        self.assertFalse(self.memory.is_pinned("c-test", "m2"))

    def test_purge_removes_sources(self):
        self.memory.observe(self.conv, PERSONAS, threshold=1)
        self.memory.pin_message(self.conv, "m2")
        self.memory.purge_message("c-test", "m2")
        self.conv["messages"] = [m for m in self.conv["messages"] if m["id"] != "m2"]
        summary = self.memory.load_summary("c-test", self.conv)
        self.assertFalse(any("事件表" in item["text"] for item in summary["decisions"]))
        self.assertFalse(self.memory.is_pinned("c-test", "m2"))
        rows = self.memory.search("c-test", "事件表", conv=self.conv)
        self.assertFalse(any(row["message_id"] == "m2" for row in rows))

    def test_rebuild_preserves_manual_notes(self):
        self.memory.observe(self.conv, PERSONAS, threshold=1)
        self.memory.patch_persona("c-test", "p-a", {"notes": "用户手工备注"}, PERSONAS)
        result = self.memory.rebuild(self.conv, PERSONAS)
        self.assertTrue(result["updated"])
        card = self.memory.load_persona("c-test", "p-a", PERSONAS)
        self.assertEqual(card["notes"], "用户手工备注")


if __name__ == "__main__":
    unittest.main()
