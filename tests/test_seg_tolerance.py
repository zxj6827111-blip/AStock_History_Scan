"""100%段容错口径：4 次里错 1 次（失败位置不限），3 次/5 次仍严格。

直接运行：python3 -m unittest tests/test_seg_tolerance.py
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
S04 = ROOT / "slot88_full_market_v1/scripts/s04_market_n3.py"


def load_s04():
    spec = importlib.util.spec_from_file_location("s04_market_n3", S04)
    if spec is None or spec.loader is None:
        raise unittest.SkipTest("找不到 s04_market_n3.py")
    try:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except Exception as exc:  # noqa: BLE001
        raise unittest.SkipTest(f"无法加载建库模块：{exc}")
    return mod


def seg_index(mod, s: int, e: int) -> int:
    return int(np.where((mod.S_ARR == s) & (mod.E_ARR == e))[0][0])


def census(mod, month_rets: list[float]):
    """把 (s=0,e=0) 这一格设成给定的各月收益，其余格为 0。"""
    n = len(month_rets)
    lg = np.zeros((n, 88), dtype=float)
    vd = np.ones((n, 88), dtype=bool)
    for i, r in enumerate(month_rets):
        lg[i, 0] = np.log1p(r)
    j = seg_index(mod, 0, 0)
    out = mod.census_group(lg, vd, np.full(n, 88, dtype=int), np.ones(n, dtype=bool))
    up_flags, down_flags, upn, dwn = out[0], out[1], out[2], out[3]
    return up_flags[j], down_flags[j], int(upn[j]), int(dwn[j])


class ToleranceRuleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_s04()

    def test_n4_one_fail_any_position_up(self):
        for pos in range(4):
            rets = [0.01, 0.01, 0.01, 0.01]
            rets[pos] = -0.01
            up, down, upn, dwn = census(self.mod, rets)
            self.assertTrue(up, f"失败在第 {pos} 位也必须入 up 容错")
            self.assertFalse(down)
            self.assertEqual(upn, 3)
            self.assertEqual(dwn, 1)

    def test_n4_one_fail_any_position_down(self):
        for pos in range(4):
            rets = [-0.01, -0.01, -0.01, -0.01]
            rets[pos] = 0.01
            up, down, upn, dwn = census(self.mod, rets)
            self.assertTrue(down, f"失败在第 {pos} 位也必须入 down 容错")
            self.assertFalse(up)
            self.assertEqual(dwn, 3)

    def test_n4_two_fails_rejected(self):
        up, down, upn, _ = census(self.mod, [0.01, 0.01, -0.01, -0.01])
        self.assertFalse(up)
        self.assertFalse(down)

    def test_n3_two_of_three_rejected(self):
        up, down, _, _ = census(self.mod, [0.01, 0.01, -0.01])
        self.assertFalse(up, "3 次里 2 次同向本期不放宽")
        self.assertFalse(down)

    def test_n3_exact_kept(self):
        up, _, upn, _ = census(self.mod, [0.01, 0.01, 0.01])
        self.assertTrue(up)
        self.assertEqual(upn, 3)

    def test_n5_one_fail_rejected_in_phase1(self):
        up, down, upn, _ = census(self.mod, [0.01, 0.01, 0.01, 0.01, -0.01])
        self.assertFalse(up, "5 次里 4 次同向本期仍要求全对")
        self.assertFalse(down)

    def test_flat_counts_as_miss(self):
        up, _, upn, _ = census(self.mod, [0.01, 0.01, 0.01, 0.0])
        self.assertTrue(up)
        self.assertEqual(upn, 3)


if __name__ == "__main__":
    unittest.main()
