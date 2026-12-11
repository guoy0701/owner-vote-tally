# -*- coding: utf-8 -*-
"""业主共同决定计票器（业主投票双门槛计算）。

用法：
  python owner_vote_tally.py template --out 目录
  python owner_vote_tally.py tally 台账.csv 选票.csv [--matter general|special]
      [--unreturned none|abstain|majority] [--parking exclude|include]
      [--scope 列=值 …] [--json]
  python owner_vote_tally.py compare 台账.csv 选票.csv [同上选项，除 --unreturned]
  python owner_vote_tally.py rules

法律依据见 rules 子命令输出。仅用标准库，Python 3.8+。
"""
import argparse
import csv
import json
import math
import os
import sys
from fractions import Fraction

VALID_OPINIONS = {"同意", "反对", "弃权", "无效", "空"}
EXPRESSED = ("同意", "反对", "弃权")  # 参与“多数”计算的已表态意见

MATTER_LABEL = {
    "general": "一般事项（面积、人数均须过半数）",
    "special": "特别事项（面积、人数均须四分之三以上）",
}
UNRETURNED_LABEL = {
    "none": "未回票不计入",
    "abstain": "有效送达未表态视为弃权",
    "majority": "有效送达未表态视为随多数",
}
PARKING_LABEL = {
    "exclude": "车位不计入",
    "include": "车位计入",
}

RULES_TEXT = """《民法典》第二百七十八条：业主共同决定事项，应当由专有部分面积占比三分之二以上的业主且人数占比三分之二以上的业主参与表决。决定筹集维修资金、改建重建、改变共有部分用途或者利用共有部分从事经营活动（第一款第六至八项），应当经参与表决专有部分面积四分之三以上的业主且参与表决人数四分之三以上的业主同意；决定其他事项（含使用维修资金、选聘解聘物业、选举业委会、制定修改议事规则和管理规约），应当经参与表决专有部分面积过半数的业主且参与表决人数过半数的业主同意。
《民法典》第一千二百五十九条：所称的“以上”“以下”“以内”“届满”，包括本数；所称的“不满”“超过”“以外”，不包括本数。
最高人民法院建筑物区分所有权解释（2020 修正）第八条：专有部分面积可以按照不动产登记簿记载的面积计算；尚未进行物权登记的，暂按测绘机构的实测面积计算；尚未进行实测的，暂按房屋买卖合同记载的面积计算。
同解释第九条：业主人数可以按照专有部分的数量计算，一个专有部分按一人计算。但建设单位尚未出售和虽已出售但尚未交付的部分，以及同一买受人拥有一个以上专有部分的，按一人计算。
没回票怎么算，各地不一样：
- 东莞市物业管理条例（2024-06-01 施行）第十七条：未投票表决的业主投票权数不得计入已参与表决票。→ --unreturned none
- 上海市房屋管理局 沪房物业〔2026〕85号《业主大会议事规则示范文本》第十三条：由各小区在议事规则里二选一——有效送达未表态的视为参与表决（再选：视为同意已表示意见的多数票意见 / 视为弃权），或视为未参与表决。→ --unreturned majority / abstain / none
- 地下车位是否计入人数和面积，上海示范文本第十一条由议事规则勾选（示范勾选“不计入”）。→ --parking exclude / include"""


# ---------------------------------------------------------------- 数据加载

def load_units(path):
    """读台账 CSV，返回 list[dict]，面积转 float。"""
    units = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            u = {}
            for k, v in row.items():
                if k is None:
                    continue
                k = k.strip()
                if isinstance(v, str):
                    v = v.strip()
                u[k] = v
            try:
                u["面积"] = float(u.get("面积") or 0)
            except (TypeError, ValueError):
                u["面积"] = 0.0
            units.append(u)
    return units


def load_ballots(path):
    """读选票 CSV，返回 dict[房号] = {"意见": str, "送达": bool}，送达空按“是”。"""
    ballots = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            room = (row.get("房号") or "").strip()
            if not room:
                continue
            op = (row.get("意见") or "").strip()
            dl = (row.get("送达") or "").strip()
            delivered = True if dl == "" else (dl == "是")
            ballots[room] = {"意见": op, "送达": delivered}
    return ballots


# ---------------------------------------------------------------- 核心计算

def _person_key(u):
    if u.get("状态") in ("未售", "未交付"):
        return "建设单位"
    name = (u.get("业主") or "").strip()
    # 业主列空着的，不能把所有空白合成一个人，按房号各算一人
    return name if name else "房号" + _room(u)


def _fa(u):
    """面积转精确分数：89.37 就是 8937/100，避免浮点在正好三分之二时误判。"""
    return Fraction(str(u["面积"]))


def _room(u):
    r = u.get("房号")
    return "" if r is None else str(r).strip()


def _pick_max(counter, tie_value="弃权"):
    """取计数最大的键；全为 0 或并列最大 → tie_value。"""
    if not counter:
        return tie_value
    top = max(counter.values())
    winners = [k for k, v in counter.items() if v == top]
    if len(winners) != 1:
        return tie_value
    return winners[0]


def tally(units, ballots, matter="general", unreturned="none",
          parking="exclude", scope=None):
    """按民法典 278 条计算业主共同决定的两项门槛。详见模块 docstring。"""
    warnings = []

    # 1. 纳入范围
    inc = [u for u in units
           if not (parking == "exclude" and u.get("类型") == "车位")]
    if scope:
        for col, val in scope.items():
            inc = [u for u in inc if str(u.get(col, "")).strip() == str(val)]

    # 2. 总面积
    total_area = sum((_fa(u) for u in inc), Fraction(0))
    for u in inc:
        if not (u.get("业主") or "").strip() and u.get("状态") not in ("未售", "未交付"):
            warnings.append("%s 业主列为空，人数按这一套单独算一人" % _room(u))

    # 3. 总人数（人键去重）
    person_keys = {_person_key(u) for u in inc}
    total_persons = len(person_keys)

    # 4. 每个单元的票
    voted = []  # (unit, opinion) opinion ∈ VALID_OPINIONS
    inc_rooms = {_room(u) for u in inc}
    all_rooms = {_room(u) for u in units}
    for u in inc:
        room = _room(u)
        b = ballots.get(room)
        if b is None:
            warnings.append("%s 台账有、选票表没有" % room)
            op, delivered = "空", False
        else:
            op = b.get("意见", "")
            delivered = b.get("送达", True)
            if op == "":
                op = "空"  # 空字符串按没回票处理
            if op not in VALID_OPINIONS:
                warnings.append("%s 意见“%s”无法识别，按无效计" % (room, op))
                op = "无效"
        voted.append((u, op, delivered))
    for room, b in ballots.items():
        if room not in inc_rooms and room not in all_rooms:
            warnings.append("选票表房号 %s 在台账中不存在" % room)

    # 5. 参与与意见
    entries = []   # (unit, 最终意见)，不含随多数
    follow = []    # 随多数的单元
    for u, op, delivered in voted:
        if op in ("同意", "反对", "弃权", "无效"):
            entries.append([u, op, False])
        elif op == "空":
            if not delivered:
                continue
            if unreturned == "abstain":
                entries.append([u, "弃权", False])
            elif unreturned == "majority":
                follow.append(u)

    # 7. 随多数的多数意见（只看得分三种意见的已表态单元；人数先合并成人）
    majority_area = majority_persons = None
    if unreturned == "majority" and follow:
        area_cnt = {o: 0 for o in EXPRESSED}
        for u, op, _f in entries:
            if op in EXPRESSED:
                area_cnt[op] += _fa(u)
        majority_area = _pick_max(area_cnt)

        per_person = {}
        for u, op, _f in entries:
            if op in EXPRESSED:
                per_person.setdefault(_person_key(u), []).append(op)
        person_cnt = {o: 0 for o in EXPRESSED}
        for ops in per_person.values():
            if len(set(ops)) == 1:
                person_cnt[ops[0]] += 1
        majority_persons = _pick_max(person_cnt)

    for u in follow:
        # 面积统计取面积多数，人数统计取人数多数（标记 is_follow）
        entries.append([u, majority_area, True])

    # 6. 面积口径
    part_area = sum((_fa(u) for u, _op, _f in entries), Fraction(0))
    agree_area = sum((_fa(u) for u, op, _ in entries if op == "同意"), Fraction(0))
    oppose_area = sum((_fa(u) for u, op, _ in entries if op == "反对"), Fraction(0))

    # 8. 人数口径：按人键合并（随多数的单元换成人数的多数结果）
    groups = {}
    for u, op, is_follow in entries:
        groups.setdefault(_person_key(u), []).append(
            majority_persons if is_follow else op)
    participants = set()
    agree_persons = 0
    oppose_persons = 0
    for pk, ops in groups.items():
        participants.add(pk)
        uniq = set(ops)
        if len(uniq) == 1:
            op = next(iter(uniq))
            if op == "同意":
                agree_persons += 1
            elif op == "反对":
                oppose_persons += 1
        else:
            warnings.append("%s 名下多套选票意见不一致：%s，按参与但不算同意计"
                            % (pk, "、".join(sorted(uniq))))
    part_persons = len(participants)

    # 9. 门槛（Fraction 精确比较；“以上”含本数，“过半数”严格大于一半）
    F_ag_area, F_ag_per = Fraction(agree_area), Fraction(agree_persons)
    FP, FTP = Fraction(part_persons), Fraction(total_persons)
    part_ok = (Fraction(part_area) >= Fraction(2, 3) * Fraction(total_area)
               and FP >= Fraction(2, 3) * FTP)
    if part_area == 0 or part_persons == 0:
        agree_ok = False
    elif matter == "special":
        # “以上”含本数：同意 >= 3/4 * 参与
        agree_ok = ((F_ag_area >= Fraction(3, 4) * part_area)
                    and (F_ag_per >= Fraction(3, 4) * part_persons))
    else:  # general：严格过半数：同意 > 1/2 * 参与
        agree_ok = ((F_ag_area > Fraction(part_area) / 2)
                    and (F_ag_per > FP / 2))
    pass_ok = part_ok and agree_ok

    # 10. 差额
    persons_gap = max(0, math.ceil(Fraction(2, 3) * total_persons) - part_persons)
    area_gap = float(max(Fraction(0), Fraction(2, 3) * total_area - part_area))
    if part_persons == 0:
        agree_persons_gap = 0
    elif matter == "special":
        agree_persons_gap = max(
            0,
            math.ceil(Fraction(3, 4) * part_persons - agree_persons))
    else:
        # 最小非负整数 k 使 agree_persons + k > part_persons / 2
        agree_persons_gap = max(
            0, math.floor(Fraction(part_persons, 2) - agree_persons) + 1)
    if matter == "special":
        agree_area_gap = float(max(Fraction(0), Fraction(3, 4) * part_area - agree_area))
    else:
        agree_area_gap = float(max(Fraction(0), part_area / 2 - agree_area))

    return {
        "total_area": float(total_area),
        "total_persons": int(total_persons),
        "part_area": float(part_area),
        "part_persons": int(part_persons),
        "agree_area": float(agree_area),
        "agree_persons": int(agree_persons),
        "oppose_area": float(oppose_area),
        "oppose_persons": int(oppose_persons),
        "part_ok": bool(part_ok),
        "agree_ok": bool(agree_ok),
        "pass_ok": bool(pass_ok),
        "persons_gap": int(persons_gap),
        "area_gap": float(area_gap),
        "agree_persons_gap": int(agree_persons_gap),
        "agree_area_gap": float(agree_area_gap),
        "participants": sorted(participants),
        "warnings": warnings,
        "matter": matter,
        "unreturned": unreturned,
        "parking": parking,
        "scope": scope,
        "majority_area": majority_area,
        "majority_persons": majority_persons,
    }


# ---------------------------------------------------------------- 报告打印

def _pct(part, whole):
    return (part * 100.0 / whole) if whole else 0.0


def _caliber_line(matter, unreturned, parking, scope):
    s = ("口径：%s｜%s｜%s" % (
        MATTER_LABEL[matter], UNRETURNED_LABEL[unreturned], PARKING_LABEL[parking]))
    if scope:
        s += "｜范围：" + "，".join("%s=%s" % (k, v) for k, v in scope.items())
    else:
        s += "｜范围：全体"
    return s


def _print_report(r):
    thr = "四分之三" if r["matter"] == "special" else "过半数"
    print(_caliber_line(r["matter"], r["unreturned"], r["parking"], r["scope"]))
    print("总面积 %.2f ㎡，总人数 %d 人" % (r["total_area"], r["total_persons"]))
    print("参与表决：面积 %.2f ㎡（占 %.2f%%），人数 %d 人（占 %.2f%%）→ %s 三分之二"
          % (r["part_area"], _pct(r["part_area"], r["total_area"]),
             r["part_persons"], _pct(r["part_persons"], r["total_persons"]),
             "达到" if r["part_ok"] else "未达到"))
    print("同意：面积 %.2f ㎡（占参与面积 %.2f%%），人数 %d 人（占参与人数 %.2f%%）→ %s %s"
          % (r["agree_area"], _pct(r["agree_area"], r["part_area"]),
             r["agree_persons"], _pct(r["agree_persons"], r["part_persons"]),
             "达到" if r["agree_ok"] else "未达到", thr))
    if r["unreturned"] == "majority" and r["majority_area"]:
        print("随多数口径下的多数意见：面积多数=%s，人数多数=%s"
              % (r["majority_area"], r["majority_persons"]))
    print("结论：%s" % ("通过" if r["pass_ok"] else "未通过"))
    if not r["pass_ok"]:
        if not r["part_ok"]:
            print("参与表决未达标：还差 %d 人，还差 %.2f ㎡"
                  % (r["persons_gap"], r["area_gap"]))
        if not r["agree_ok"] and r["part_area"] > 0 and r["part_persons"] > 0:
            extra = "（同意面积还须多于 %.2f ㎡）" % (r["part_area"] / 2.0) \
                if r["matter"] == "general" else ""
            print("同意未达标：还差 %d 人，还差 %.2f ㎡%s"
                  % (r["agree_persons_gap"], r["agree_area_gap"], extra))
    if r["warnings"]:
        print("警告 %d 条：" % len(r["warnings"]))
        for w in r["warnings"]:
            print("- " + w)
    else:
        print("警告：无")


def _print_compare(rows, matter, parking, scope):
    print(_caliber_line(matter, "none", parking, scope))
    print("%-10s %12s %12s %12s %12s %8s"
          % ("未回票口径", "参与面积%", "参与人数%", "同意面积%", "同意人数%", "结论"))
    for unret, r in rows:
        print("%-16s %12.2f %12.2f %12.2f %12.2f %8s"
              % ({"none": "未回票不计入", "abstain": "未表态视为弃权",
                  "majority": "未表态随多数"}[unret],
                 _pct(r["part_area"], r["total_area"]),
                 _pct(r["part_persons"], r["total_persons"]),
                 _pct(r["agree_area"], r["part_area"]),
                 _pct(r["agree_persons"], r["part_persons"]),
                 "通过" if r["pass_ok"] else "未通过"))


# ---------------------------------------------------------------- 命令行

def _cmd_template(args):
    out_dir = args.out
    os.makedirs(out_dir, exist_ok=True)
    units_path = os.path.join(out_dir, "台账.csv")
    ballots_path = os.path.join(out_dir, "选票.csv")
    unit_rows = [
        ("A101", "张一", 100, "住宅", "已交付", "1栋"),
        ("A102", "张一", 100, "住宅", "已交付", "1栋"),
        ("A103", "李二", 80, "住宅", "已交付", "1栋"),
        ("A104", "王三", 80, "住宅", "已交付", "1栋"),
        ("B101", "赵四", 120, "住宅", "已交付", "2栋"),
        ("B102", "钱五", 120, "住宅", "已交付", "2栋"),
        ("B103", "某置业公司", 90, "住宅", "未售", "2栋"),
        ("B104", "某买受人", 90, "住宅", "未交付", "2栋"),
        ("C001", "孙六", 30, "车位", "已交付", "车库"),
        ("S01", "周七", 200, "商铺", "已交付", "底商"),
    ]
    ballot_rows = [
        ("A101", "同意", "是"), ("A102", "同意", "是"), ("A103", "反对", "是"),
        ("A104", "空", "是"), ("B101", "同意", "是"), ("B102", "弃权", "是"),
        ("B103", "空", "否"), ("B104", "空", "否"), ("S01", "同意", "是"),
    ]
    with open(units_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["房号", "业主", "面积", "类型", "状态", "楼栋"])
        w.writerows(unit_rows)
    with open(ballots_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["房号", "意见", "送达"])
        w.writerows(ballot_rows)
    print("台账样例已写入：%s" % units_path)
    print("选票样例已写入：%s" % ballots_path)


def _parse_scope(items):
    scope = None
    for it in (items or []):
        if "=" not in it:
            raise SystemExit("--scope 参数格式应为 列=值：%s" % it)
        k, v = it.split("=", 1)
        scope = scope or {}
        scope[k.strip()] = v.strip()
    return scope


def _common(sub):
    sub.add_argument("--matter", choices=["general", "special"], default="general")
    sub.add_argument("--parking", choices=["exclude", "include"], default="exclude")
    sub.add_argument("--scope", action="append", metavar="列=值", default=None)


def main(argv=None):
    parser = argparse.ArgumentParser(description="业主共同决定计票器")
    sp = parser.add_subparsers(dest="cmd")

    p = sp.add_parser("template", help="生成台账/选票样例 CSV")
    p.add_argument("--out", required=True, help="输出目录")
    p.set_defaults(func=_cmd_template)

    p = sp.add_parser("tally", help="计算一项表决议题")
    p.add_argument("units"); p.add_argument("ballots")
    _common(p)
    p.add_argument("--unreturned", choices=["none", "abstain", "majority"],
                   default="none")
    p.add_argument("--json", action="store_true")

    def _do_tally(a):
        r = tally(load_units(a.units), load_ballots(a.ballots),
                  matter=a.matter, unreturned=a.unreturned,
                  parking=a.parking, scope=_parse_scope(a.scope))
        if a.json:
            out = dict(r)
            out["participants"] = sorted(out["participants"])
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            _print_report(r)

    p.set_defaults(func=_do_tally)

    p = sp.add_parser("compare", help="同一份票按三种未回票口径对照")
    p.add_argument("units"); p.add_argument("ballots")
    _common(p)

    def _do_compare(a):
        units = load_units(a.units)
        ballots = load_ballots(a.ballots)
        scope = _parse_scope(a.scope)
        rows = []
        for unret in ("none", "abstain", "majority"):
            r = tally(units, ballots, matter=a.matter, unreturned=unret,
                      parking=a.parking, scope=scope)
            rows.append((unret, r))
        _print_compare(rows, a.matter, a.parking, scope)

    p.set_defaults(func=_do_compare)

    p = sp.add_parser("rules", help="打印法律依据")

    def _do_rules(a):
        print(RULES_TEXT)

    p.set_defaults(func=_do_rules)

    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return
    args.func(args)


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    main()