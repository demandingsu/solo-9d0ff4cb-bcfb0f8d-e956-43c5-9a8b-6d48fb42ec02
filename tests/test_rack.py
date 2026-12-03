"""周转架单元测试：架位移动、空桶重、层重限重与同层满载转倒。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import logic  # noqa: E402


def make_buckets():
    return {
        1: {"name": "A桶", "capacity": 10000.0, "tare": None},
        2: {"name": "B桶", "capacity": 10000.0, "tare": None},
        3: {"name": "C桶", "capacity": 20000.0, "tare": None},
    }


def add(bid, color, grams):
    return {"type": "add", "bucket_id": bid, "color": color,
            "grams": float(grams)}


def transfer(src, dst, grams):
    return {"type": "transfer", "src_id": src, "dst_id": dst,
            "grams": float(grams)}


def move(bid, rack, tare=None):
    return {"type": "move", "bucket_id": bid, "rack": rack,
            "tare": float(tare) if tare is not None else None, "grams": 0.0}


class RackMoveTest(unittest.TestCase):
    def test_first_rack_requires_tare(self):
        with self.assertRaises(logic.Conflict) as cm:
            logic.simulate_all(make_buckets(), [move(1, logic.UPPER)])
        self.assertEqual(cm.exception.seq, 1)
        self.assertIn("未登记空桶重量", cm.exception.message)

    def test_move_to_upper_records_position_and_weight(self):
        state = logic.simulate_all(
            make_buckets(), [move(1, logic.UPPER, tare=500)])
        self.assertEqual(state["positions"][1], logic.UPPER)
        self.assertEqual(state["tares"][1], 500.0)
        self.assertAlmostEqual(state["weights"][logic.UPPER], 500.0)

    def test_empty_bucket_over_limit_rejected(self):
        # 空桶重 10500 克，放上层（限 10000）直接超限
        with self.assertRaises(logic.Conflict) as cm:
            logic.simulate_all(make_buckets(),
                               [move(1, logic.UPPER, tare=10500)])
        self.assertIn("上层", cm.exception.message)
        self.assertIn("超过该层限重", cm.exception.message)
        self.assertIn("500.00", cm.exception.message)  # 超出 500 克

    def test_back_to_ground_needs_no_tare_and_skips_limit(self):
        ops = [move(1, logic.UPPER, tare=500), move(1, logic.GROUND)]
        state = logic.simulate_all(make_buckets(), ops)
        self.assertEqual(state["positions"][1], logic.GROUND)
        self.assertAlmostEqual(state["weights"][logic.UPPER], 0.0)

    def test_lower_limit_is_20kg(self):
        with self.assertRaises(logic.Conflict) as cm:
            logic.simulate_all(make_buckets(),
                               [move(1, logic.LOWER, tare=20500)])
        self.assertIn("下层", cm.exception.message)
        self.assertIn("20000", cm.exception.message)


class RackWeightCheckTest(unittest.TestCase):
    def test_add_on_rack_checked_against_limit(self):
        # 空桶重 9000，加 1001 克后毛重 10001，超上层 10000
        ops = [move(1, logic.UPPER, tare=9000), add(1, "白", 1001)]
        with self.assertRaises(logic.Conflict) as cm:
            logic.simulate_all(make_buckets(), ops)
        self.assertEqual(cm.exception.seq, 2)
        self.assertIn("上层", cm.exception.message)
        self.assertIn("1.00", cm.exception.message)  # 超出 1 克

    def test_add_exactly_at_limit_allowed(self):
        # 9000 + 1000 = 10000，恰好等于限重，允许
        ops = [move(1, logic.UPPER, tare=9000), add(1, "白", 1000)]
        state = logic.simulate_all(make_buckets(), ops)
        self.assertAlmostEqual(state["weights"][logic.UPPER], 10000.0)

    def test_transfer_between_layers_dst_checked(self):
        # 上层 A 桶（tare 9000 + 墨 900）；下层 B 桶（tare 500）。
        # A→B 转 150 克后，B 毛重 650；A 毛重 9750 仍在上层。
        # 把 B 放上层（tare 9500），转 501 克后上层总重 9000+399 + 9500+501 = 19400，
        # 上层限 10000：这里构造上层双桶超限场景。
        ops = [
            move(1, logic.UPPER, tare=9000), add(1, "白", 900),
            move(2, logic.UPPER, tare=900),  # 上层 9000+900+900 = 10800 超限
        ]
        with self.assertRaises(logic.Conflict) as cm:
            logic.simulate_all(make_buckets(), ops)
        self.assertEqual(cm.exception.seq, 3)
        self.assertIn("上层", cm.exception.message)
        self.assertIn("800.00", cm.exception.message)

    def test_same_layer_full_transfer_keeps_weight_and_allowed(self):
        # 上层满载 10000：A(tare 5000 + 墨 4000)，B(tare 1000)。
        # B 上同层后 5000+4000+1000 = 10000 恰好满载。
        ops = [
            move(1, logic.UPPER, tare=5000), add(1, "白", 4000),
            move(2, logic.UPPER, tare=1000),
        ]
        state = logic.simulate_all(make_buckets(), ops)
        self.assertAlmostEqual(state["weights"][logic.UPPER], 10000.0)
        # 同层满载下 A→B 转 500 克：层内总毛重不变，仍为 10000，允许
        ops.append(transfer(1, 2, 500))
        state = logic.simulate_all(make_buckets(), ops)
        self.assertAlmostEqual(state["weights"][logic.UPPER], 10000.0)
        self.assertAlmostEqual(logic.total(state["contents"][1]), 3500.0)
        self.assertAlmostEqual(logic.total(state["contents"][2]), 500.0)

    def test_same_layer_transfer_over_dst_capacity_still_rejected(self):
        # 同层满载转倒层重不超，但目标桶容量不足仍应拒绝
        buckets = make_buckets()
        buckets[2]["capacity"] = 200.0
        ops = [
            move(1, logic.UPPER, tare=5000), add(1, "白", 4000),
            move(2, logic.UPPER, tare=1000), transfer(1, 2, 300),
        ]
        with self.assertRaises(logic.Conflict) as cm:
            logic.simulate_all(buckets, ops)
        self.assertIn("超过桶容量", cm.exception.message)

    def test_cross_layer_transfer_over_limit_rejected(self):
        # 上层 B 桶 tare 9800；A 在上层之外（地面）有墨 1000。
        # A 先放下层加料，再把 B 放上层（9800），A→B 转 201 克：
        # 上层将为 9800 + 201 = 10001，超限 1 克。
        ops = [
            add(1, "白", 1000),
            move(2, logic.UPPER, tare=9800),
            transfer(1, 2, 201),
        ]
        with self.assertRaises(logic.Conflict) as cm:
            logic.simulate_all(make_buckets(), ops)
        self.assertEqual(cm.exception.seq, 3)
        self.assertIn("上层", cm.exception.message)

    def test_move_down_frees_upper_weight(self):
        # 上层 A 9000+900=9900；A 移下层后上层腾空，B(tare 9500) 可放上层
        ops = [
            move(1, logic.UPPER, tare=9000), add(1, "白", 900),
            move(1, logic.LOWER, tare=9000),
            move(2, logic.UPPER, tare=9500),
        ]
        state = logic.simulate_all(make_buckets(), ops)
        self.assertAlmostEqual(state["weights"][logic.UPPER], 9500.0)
        self.assertAlmostEqual(state["weights"][logic.LOWER], 9900.0)

    def test_tare_reused_from_bucket_when_move_op_without_tare(self):
        # 首次上架带 tare，之后移回地面再上架不带 tare，沿用已登记空桶重
        buckets = make_buckets()
        buckets[1]["tare"] = 700.0
        ops = [move(1, logic.UPPER), move(1, logic.GROUND),
               move(1, logic.LOWER)]
        state = logic.simulate_all(buckets, ops)
        self.assertEqual(state["positions"][1], logic.LOWER)
        self.assertAlmostEqual(state["weights"][logic.LOWER], 700.0)


class RackReplayTest(unittest.TestCase):
    def test_full_replay_tracks_historical_positions(self):
        # 加料时桶在地面（不核对），上架后层重按当前墨量算
        ops = [
            add(1, "白", 3000),
            move(1, logic.UPPER, tare=6000),   # 毛重 9000，允许
            add(1, "蓝", 900),                 # 9900，允许
            add(1, "黄", 200),                 # 10100，超限被拒
        ]
        with self.assertRaises(logic.Conflict) as cm:
            logic.simulate_all(make_buckets(), ops)
        self.assertEqual(cm.exception.seq, 4)

    def test_simulate_compat_returns_contents_only(self):
        ops = [move(1, logic.UPPER, tare=500), add(1, "白", 100)]
        contents = logic.simulate(make_buckets(), ops)
        self.assertEqual(contents[1], {"白": 100.0})

    def test_describe_move(self):
        buckets = make_buckets()
        self.assertIn("移至上层",
                      logic.describe(move(1, logic.UPPER, tare=500), buckets))
        self.assertIn("空桶重 500 克",
                      logic.describe(move(1, logic.UPPER, tare=500), buckets))
        self.assertIn("移回地面",
                      logic.describe(move(1, logic.GROUND), buckets))


if __name__ == "__main__":
    unittest.main()
