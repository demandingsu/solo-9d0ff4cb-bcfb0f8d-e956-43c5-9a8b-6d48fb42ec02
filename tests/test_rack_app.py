"""周转架端到端测试：移架、层重核对、同层满载转倒、更正重放、并发与老库迁移。"""

import os
import sqlite3
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

_TMP = tempfile.mkdtemp(prefix="printshop-rack-")
os.environ["DB_PATH"] = os.path.join(_TMP, "test.db")

import app as app_module  # noqa: E402


class RackAppTest(unittest.TestCase):
    def setUp(self):
        db = os.environ["DB_PATH"]
        for suffix in ("", "-wal", "-shm"):
            p = db + suffix
            if os.path.exists(p):
                os.remove(p)
        app_module.init_db()
        self.client = app_module.app.test_client()

    def post(self, path, data):
        r = self.client.post(path, data=data, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)

    def get(self):
        return self.client.get("/").get_data(as_text=True)

    def _add_bucket(self, name, capacity):
        page = self.post("/buckets", {"name": name, "capacity": str(capacity)})
        self.assertIn(f"已添加桶「{name}」", page)

    def test_first_rack_requires_tare_and_lists_layers(self):
        self._add_bucket("A桶", 10000)
        page = self.post("/ops/move", {"bucket_id": "1", "rack": "upper"})
        self.assertIn("首次上架必须填写空桶重量", page)
        page = self.post("/ops/move", {"bucket_id": "1", "rack": "upper",
                                       "tare": "0"})
        self.assertIn("空桶重量必须是大于 0", page)
        page = self.post("/ops/move", {"bucket_id": "1", "rack": "upper",
                                       "tare": "500.5"})
        self.assertIn("首次上架登记空桶重 500.5 克", page)
        self.assertIn("上层", page)
        self.assertIn("500.50", page)                       # 层重显示
        page = self.get()
        self.assertIn("总重 500.50 / 10000 克", page)
        self.assertIn("地面桶（不参与层重核对）", page)

    def test_duplicate_tare_rejected_but_re_rack_uses_registered_tare(self):
        self._add_bucket("A桶", 10000)
        self.post("/ops/move", {"bucket_id": "1", "rack": "upper",
                                "tare": "600"})
        page = self.post("/ops/move", {"bucket_id": "1", "rack": "lower",
                                       "tare": "700"})
        self.assertIn("不能重复填写", page)
        # 不带 tare 直接移下层：沿用 600 克
        page = self.post("/ops/move", {"bucket_id": "1", "rack": "lower"})
        self.assertIn("移至下层（空桶重沿用已登记的 600 克）", page)
        page = self.get()
        self.assertIn("总重 600.00 / 20000 克", page)
        # 移回地面
        page = self.post("/ops/move", {"bucket_id": "1", "rack": "ground"})
        self.assertIn("移回地面", page)

    def test_move_over_limit_rejected_and_state_unchanged(self):
        self._add_bucket("A桶", 50000)
        page = self.post("/ops/move", {"bucket_id": "1", "rack": "upper",
                                       "tare": "10500"})
        self.assertIn("移架被拒绝", page)
        self.assertIn("上层总重将为 10500.00 克", page)
        self.assertIn("超过该层限重 10000 克（超出 500.00 克）", page)
        self.assertIn("架位、称量和撤下标记照旧", page)
        page = self.get()
        self.assertIn("总重 0.00 / 10000 克", page)             # 上层仍空
        self.assertIn("A桶", page.split("地面桶")[1])           # 桶仍在地面

    def test_add_on_rack_over_limit_rejected(self):
        self._add_bucket("A桶", 50000)
        self.post("/ops/move", {"bucket_id": "1", "rack": "upper",
                                "tare": "9000"})
        page = self.post("/ops/add", {"bucket_id": "1", "color": "白",
                                      "grams": "1001"})
        self.assertIn("登记被拒绝", page)
        self.assertIn("上层", page)
        self.assertIn("超出 1.00 克", page)
        self.assertIn("架位、称量和撤下标记照旧", page)
        page = self.get()
        self.assertIn("总重 9000.00 / 10000 克", page)
        # 恰好 1000 克：总重 10000，允许
        page = self.post("/ops/add", {"bucket_id": "1", "color": "白",
                                      "grams": "1000"})
        self.assertIn("已登记", page)
        self.assertIn("总重 10000.00 / 10000 克", page)

    def test_full_same_layer_transfer_allowed_then_cross_layer_rejected(self):
        # 上层满载：A 毛重 9000（tare 5000 + 墨 4000），B 毛重 1000（tare 1000）
        self._add_bucket("A桶", 10000)
        self._add_bucket("B桶", 10000)
        self.post("/ops/move", {"bucket_id": "1", "rack": "upper",
                                "tare": "5000"})
        self.post("/ops/add", {"bucket_id": "1", "color": "白", "grams": "4000"})
        self.post("/ops/move", {"bucket_id": "2", "rack": "upper",
                                "tare": "1000"})
        page = self.get()
        self.assertIn("总重 10000.00 / 10000 克", page)
        # 同层满载转倒 500 克：允许，层重不变
        page = self.post("/ops/transfer", {"src_id": "1", "dst_id": "2",
                                           "grams": "500"})
        self.assertIn("已登记", page)
        self.assertIn("总重 10000.00 / 10000 克", page)
        # 第三只桶放地面，向上层 B 转 1 克即超限
        self._add_bucket("C桶", 10000)
        self.post("/ops/add", {"bucket_id": "3", "color": "白", "grams": "100"})
        page = self.post("/ops/transfer", {"src_id": "3", "dst_id": "2",
                                           "grams": "1"})
        self.assertIn("登记被拒绝", page)
        self.assertIn("上层总重将为 10001.00 克", page)
        self.assertIn("超出 1.00 克", page)

    def test_move_record_has_no_correction(self):
        self._add_bucket("A桶", 10000)
        self.post("/ops/move", {"bucket_id": "1", "rack": "upper",
                                "tare": "500"})
        page = self.get()
        self.assertIn("移架记录，无称量克数", page)
        move_id = self._last_op_id()
        page = self.post(f"/ops/{move_id}/correct", {"grams": "10"})
        self.assertIn("移架记录没有称量克数", page)

    def _last_op_id(self):
        db = sqlite3.connect(os.environ["DB_PATH"])
        row = db.execute("SELECT MAX(id) FROM ops").fetchone()
        db.close()
        return row[0]

    def test_correction_replay_includes_rack_limits(self):
        # A 在上层：tare 9000，加白 900 克 → 毛重 9900
        self._add_bucket("A桶", 50000)
        self.post("/ops/move", {"bucket_id": "1", "rack": "upper",
                                "tare": "9000"})
        self.post("/ops/add", {"bucket_id": "1", "color": "白", "grams": "900"})
        add_id = self._last_op_id()
        # 把 900 更正成 1100：毛重 10100，超重，整笔退回
        page = self.post(f"/ops/{add_id}/correct", {"grams": "1100"})
        self.assertIn("更正未保存", page)
        self.assertIn("上层", page)
        self.assertIn("超出 100.00 克", page)
        self.assertIn("原记录和配方判断照旧", page)
        page = self.get()
        self.assertIn("总重 9900.00 / 10000 克", page)

    def test_same_position_move_rejected(self):
        self._add_bucket("A桶", 10000)
        self.post("/ops/move", {"bucket_id": "1", "rack": "upper",
                                "tare": "500"})
        page = self.post("/ops/move", {"bucket_id": "1", "rack": "upper"})
        self.assertIn("已经在上层", page)
        page = self.post("/ops/move", {"bucket_id": "1", "rack": "ground"})
        self.assertIn("移回地面", page)
        page = self.post("/ops/move", {"bucket_id": "1", "rack": "ground"})
        self.assertIn("已经在地面", page)

    def test_concurrent_adds_never_break_limit(self):
        # 两台终端同时向上层一只桶加料，每笔单独看都不超，合计会超。
        # 关键安全属性：无论怎么并发，数据库里最终层重绝不超限
        # （BEGIN IMMEDIATE 串行写 + 事务内按最新状态核验，超限位整笔回滚）。
        self._add_bucket("A桶", 100000)
        self.post("/ops/move", {"bucket_id": "1", "rack": "upper",
                                "tare": "9000"})

        def worker(grams):
            client = app_module.app.test_client()
            client.post("/ops/add",
                        data={"bucket_id": "1", "color": "白",
                              "grams": str(grams)},
                        follow_redirects=True)

        threads = [threading.Thread(target=worker, args=(600,)) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 硬保证：数据库实际只落库一笔（9000 起最多容纳 1000 克），层重不超限
        import logic as _logic
        conn = sqlite3.connect(os.environ["DB_PATH"])
        conn.row_factory = sqlite3.Row
        buckets = {r["id"]: dict(r)
                   for r in conn.execute("SELECT * FROM buckets ORDER BY id")}
        ops = [dict(r) for r in conn.execute("SELECT * FROM ops ORDER BY id")]
        add_rows = [o for o in ops if o["type"] == "add"]
        conn.close()
        self.assertEqual(len(add_rows), 1)
        state = _logic.simulate_all(buckets, ops)
        self.assertLessEqual(state["weights"][_logic.UPPER],
                             _logic.RACK_LIMITS[_logic.UPPER] + _logic.EPS)
        self.assertAlmostEqual(state["weights"][_logic.UPPER], 9600.0)

    def test_over_limit_rejection_message_names_layer_and_excess(self):
        # 单线程下完整校验拒绝消息：指出哪层、超多少、整笔退回
        self._add_bucket("A桶", 50000)
        self.post("/ops/move", {"bucket_id": "1", "rack": "upper",
                                "tare": "9800"})
        page = self.post("/ops/add", {"bucket_id": "1", "color": "白",
                                      "grams": "201"})
        self.assertIn("登记被拒绝", page)
        self.assertIn("上层总重将为 10001.00 克", page)
        self.assertIn("超过该层限重 10000 克（超出 1.00 克）", page)
        self.assertIn("架位、称量和撤下标记照旧", page)

    def test_legacy_schema_migrates_and_move_works(self):
        # 造一个旧版数据库：旧 CHECK 约束、无 tare/rack 列
        db_path = os.environ["DB_PATH"]
        os.remove(db_path)
        conn = sqlite3.connect(db_path)
        conn.executescript("""
        CREATE TABLE buckets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            capacity REAL NOT NULL,
            must_pull INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE recipe (color TEXT PRIMARY KEY, percent REAL NOT NULL);
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE ops (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT NOT NULL CHECK (type IN ('add', 'transfer')),
            bucket_id INTEGER,
            color TEXT,
            src_id INTEGER,
            dst_id INTEGER,
            grams REAL NOT NULL
        );
        INSERT INTO buckets (name, capacity) VALUES ('旧桶', 5000);
        INSERT INTO ops (type, bucket_id, color, grams)
            VALUES ('add', 1, '白', 100);
        """)
        conn.commit()
        conn.close()
        app_module.init_db()
        # 旧数据可读、可继续推演
        page = self.get()
        self.assertIn("旧桶", page)
        self.assertIn("100.00 克", page)
        # 迁移后 move 可以入账（旧 CHECK 会阻止 'move'）
        page = self.post("/ops/move", {"bucket_id": "1", "rack": "lower",
                                       "tare": "800"})
        self.assertIn("首次上架登记空桶重 800 克", page)
        page = self.get()
        self.assertIn("总重 900.00 / 20000 克", page)
        # 旧记录仍在
        conn = sqlite3.connect(db_path)
        rows = conn.execute("SELECT type, grams, rack FROM ops ORDER BY id").fetchall()
        conn.close()
        self.assertEqual(rows[0], ("add", 100.0, None))
        self.assertEqual(rows[1], ("move", 0.0, "lower"))


if __name__ == "__main__":
    unittest.main()
