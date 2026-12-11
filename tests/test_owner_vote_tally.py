# -*- coding: utf-8 -*-
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import owner_vote_tally as T  # noqa: E402


def U(room, owner, area, typ="住宅", status="已交付", bld=""):
    return {"房号": room, "业主": owner, "面积": float(area), "类型": typ, "状态": status, "楼栋": bld}


UNITS = [
    U("A101", "张一", 100, bld="1栋"),
    U("A102", "张一", 100, bld="1栋"),
    U("A103", "李二", 80, bld="1栋"),
    U("A104", "王三", 80, bld="1栋"),
    U("B101", "赵四", 120, bld="2栋"),
    U("B102", "钱五", 120, bld="2栋"),
    U("B103", "某置业公司", 90, status="未售", bld="2栋"),
    U("B104", "某买受人", 90, status="未交付", bld="2栋"),
    U("C001", "孙六", 30, typ="车位", bld="车库"),
    U("S01", "周七", 200, typ="商铺", bld="底商"),
]


def B(**kw):
    base = {
        "A101": ("同意", True), "A102": ("同意", True), "A103": ("反对", True),
        "A104": ("", True), "B101": ("同意", True), "B102": ("弃权", True),
        "B103": ("", False), "B104": ("", False), "S01": ("同意", True),
    }
    base.update(kw)
    return {k: {"意见": v[0], "送达": v[1]} for k, v in base.items()}


class TestTally(unittest.TestCase):
    def test_totals_parking_excluded_and_person_rules(self):
        r = T.tally(UNITS, B())
        self.assertAlmostEqual(r["total_area"], 980)
        # 张一两套算一人；未售+未交付合并算建设单位一人；车位不计
        self.assertEqual(r["total_persons"], 7)

    def test_none_policy_general_pass_special_fail(self):
        r = T.tally(UNITS, B(), matter="general", unreturned="none")
        self.assertAlmostEqual(r["part_area"], 720)
        self.assertEqual(r["part_persons"], 5)
        self.assertAlmostEqual(r["agree_area"], 520)
        self.assertEqual(r["agree_persons"], 3)
        self.assertTrue(r["part_ok"])
        self.assertTrue(r["agree_ok"])
        self.assertTrue(r["pass_ok"])
        s = T.tally(UNITS, B(), matter="special", unreturned="none")
        self.assertFalse(s["agree_ok"])  # 520/720 < 3/4
        self.assertFalse(s["pass_ok"])

    def test_abstain_policy_headcount_exactly_half_fails(self):
        r = T.tally(UNITS, B(), unreturned="abstain")
        self.assertAlmostEqual(r["part_area"], 800)
        self.assertEqual(r["part_persons"], 6)
        self.assertEqual(r["agree_persons"], 3)
        self.assertFalse(r["agree_ok"])  # 3/6 不是过半数
        self.assertFalse(r["pass_ok"])

    def test_majority_policy(self):
        r = T.tally(UNITS, B(), unreturned="majority")
        self.assertAlmostEqual(r["agree_area"], 600)
        self.assertEqual(r["agree_persons"], 4)
        self.assertTrue(r["pass_ok"])
        s = T.tally(UNITS, B(), matter="special", unreturned="majority")
        # 面积 600/800 = 3/4，“以上”含本数；人数 4/6 < 3/4
        self.assertTrue(s["agree_area"] / s["part_area"] >= 0.75)
        self.assertFalse(s["agree_ok"])

    def test_not_delivered_never_participates(self):
        for pol in ("none", "abstain", "majority"):
            r = T.tally(UNITS, B(), unreturned=pol)
            self.assertNotIn("某置业公司", r["participants"])

    def test_same_owner_conflicting_ballots(self):
        r = T.tally(UNITS, B(A102=("反对", True)))
        self.assertEqual(r["agree_persons"], 2)
        self.assertFalse(r["agree_ok"])
        self.assertTrue(any("张一" in w for w in r["warnings"]))

    def test_parking_included_gap(self):
        r = T.tally(UNITS, B(), parking="include")
        self.assertAlmostEqual(r["total_area"], 1010)
        self.assertEqual(r["total_persons"], 8)
        self.assertFalse(r["part_ok"])  # 5/8 < 2/3
        self.assertEqual(r["persons_gap"], 1)
        self.assertTrue(any("C001" in w for w in r["warnings"]))  # 台账有、选票表没有

    def test_scope_exact_two_thirds(self):
        r = T.tally(UNITS, B(), scope={"楼栋": "1栋"})
        self.assertAlmostEqual(r["total_area"], 360)
        self.assertEqual(r["total_persons"], 3)
        self.assertEqual(r["part_persons"], 2)
        self.assertTrue(r["part_ok"])  # 2/3 恰好，“以上”含本数
        self.assertFalse(r["agree_ok"])  # 1/2 不是过半数
        self.assertEqual(r["persons_gap"], 0)

    def test_unknown_room_and_bad_opinion_warn(self):
        b = B()
        b["Z999"] = {"意见": "同意", "送达": True}
        b["A103"] = {"意见": "随便", "送达": True}
        r = T.tally(UNITS, b)
        self.assertTrue(any("Z999" in w for w in r["warnings"]))
        self.assertTrue(any("A103" in w for w in r["warnings"]))

    def test_decimal_area_exact_two_thirds(self):
        # 0.1+0.2 这类小数在浮点里会差一点点；正好三分之二必须判达到
        units = [U("1", "甲", 0.1), U("2", "乙", 0.2), U("3", "丙", 0.15)]
        ballots = {"1": {"意见": "同意", "送达": True}, "2": {"意见": "同意", "送达": True},
                   "3": {"意见": "", "送达": True}}
        r = T.tally(units, ballots)
        self.assertTrue(r["part_ok"])  # 面积 0.3/0.45 = 2/3，人数 2/3

    def test_blank_owner_not_merged(self):
        units = [U("1", "", 50), U("2", "", 50), U("3", "丙", 50)]
        ballots = {k: {"意见": "同意", "送达": True} for k in ("1", "2", "3")}
        r = T.tally(units, ballots)
        self.assertEqual(r["total_persons"], 3)
        self.assertTrue(any("业主列为空" in w for w in r["warnings"]))

    def test_cli_template_and_tally(self):
        d = tempfile.mkdtemp()
        py = [sys.executable, os.path.join(ROOT, "owner_vote_tally.py")]
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        subprocess.run(py + ["template", "--out", d], check=True, env=env, capture_output=True)
        units = os.path.join(d, "台账.csv")
        votes = os.path.join(d, "选票.csv")
        self.assertTrue(os.path.exists(units) and os.path.exists(votes))
        out = subprocess.run(py + ["tally", units, votes, "--matter", "general", "--unreturned", "none"],
                             check=True, env=env, capture_output=True).stdout.decode("utf-8")
        self.assertIn("参与表决", out)
        js = subprocess.run(py + ["tally", units, votes, "--json"], check=True, env=env,
                            capture_output=True).stdout.decode("utf-8")
        self.assertIn("pass_ok", js)
        rules = subprocess.run(py + ["rules"], check=True, env=env, capture_output=True).stdout.decode("utf-8")
        self.assertIn("第二百七十八条", rules)


if __name__ == "__main__":
    unittest.main()
