"""警示告示时效保约的离线回归（纯标准库）。

运行：python3 tests/test_notice_guarantee.py

覆盖题面关键性质：
  1. 签发约束：同专题版号严格递增、编发拍不倒走；
  2. 逐拍年龄：场景 A = 0,1,2,1,2,3（和 9）；场景 B 第3拍缺末帧、第5拍补齐 = 13；
  3. 迟到旧版补传不顶替已见新稿；
  4. 开放拍去重、额度/返点/封顶、凭单重投幂等、挂起与重开、非开放无凭不拖款；
  5. 在途新页为何没减轻赔付（当拍证据可查）；
  6. 门禁隔离：课堂端只拿摘要、不读原稿正文。
"""
import json
import os
import subprocess
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))

from notice_issuance import (  # noqa: E402
    ManuscriptError,
    payload_digest,
    sign_manuscript,
)
from notice_reception import (  # noqa: E402
    Viewability,
    build_replays,
    viewabilities_by_classroom_topic,
)
from notice_audit import audit_all, explain_beat  # noqa: E402
from notice_settlement import (  # noqa: E402
    SettlementBook,
    case_from_dict,
    union_beats,
)


def _run(script_path: str) -> None:
    r = subprocess.run([sys.executable, script_path], cwd=ROOT,
                       capture_output=True, text=True)
    assert r.returncode == 0, f"{script_path} 失败:\n{r.stderr}"


def _prep():
    _run(os.path.join(ROOT, "tools", "make_notice_inputs.py"))
    _run(os.path.join(ROOT, "src", "notice_guarantee.py"))
    ledger = json.load(open(os.path.join(ROOT, "outputs", "notice_issue_ledger.json")))
    report = json.load(open(os.path.join(ROOT, "outputs", "notice_guarantee_report.json")))
    return ledger, report


def test_signing_constraints() -> None:
    raw = {
        "topics": [{"topic": "t", "notices": [
            {"version": 1, "issue_beat": 0, "payload": "a"},
            {"version": 1, "issue_beat": 2, "payload": "b"},   # 同版号重复
        ]}]
    }
    try:
        sign_manuscript(raw)
        raise AssertionError("重复版号应被拒绝签发")
    except ManuscriptError:
        pass
    raw2 = {
        "topics": [{"topic": "t", "notices": [
            {"version": 1, "issue_beat": 2, "payload": "a"},
            {"version": 2, "issue_beat": 1, "payload": "b"},   # 编发拍倒走
        ]}]
    }
    try:
        sign_manuscript(raw2)
        raise AssertionError("编发拍倒走应被拒绝签发")
    except ManuscriptError:
        pass
    ok = sign_manuscript({"topics": [{"topic": "t", "notices": [
        {"version": 1, "issue_beat": 0, "payload": "a"},
        {"version": 2, "issue_beat": 2, "payload": "b"},
    ]}]})
    assert ok.digests("t")[1] == payload_digest("a")
    print("签发约束（版号严格递增 / 编发拍不倒走）测试通过")


def test_replay_viewability() -> None:
    ledger, _ = _prep()
    transmission = json.load(open(os.path.join(ROOT, "inputs", "notice_transmission.json")))
    coverage = {c["classroom_id"]: c["topics"]
                for c in json.load(open(os.path.join(ROOT, "inputs", "notice_classrooms.json")))["classrooms"]}
    views = viewabilities_by_classroom_topic(build_replays(ledger, transmission, coverage))

    # 场景 A：v2 在拍3 全到即首次可看
    assert views[("C-A", "fire-alarm")][2].first_viewable_beat == 3
    # 场景 B：拍3 缺末帧 -> 首次可看到拍5
    assert views[("C-B", "fire-alarm")][2].first_viewable_beat == 5
    assert views[("C-B", "fire-alarm")][2].beat_notes.get(3) == "partial"
    print("收包→重组→摘要：首次可看拍（整版拍3 / 半张新页拍5）测试通过")


def test_audit_ages() -> None:
    ledger, report = _prep()
    # 场景 A：0,1,2,1,2,3 = 9
    a = report["audits"]["C-A/fire-alarm"]
    assert [b["age"] for b in a["beats"]] == [0, 1, 2, 1, 2, 3]
    assert a["total_age_backed"] == 9
    assert a["unbacked_beats"] == []
    # 场景 B：0,1,2,3,4,3 = 13（第5拍补齐后回落到3）
    b = report["audits"]["C-B/fire-alarm"]
    assert [bb["age"] for bb in b["beats"]] == [0, 1, 2, 3, 4, 3]
    assert b["total_age_backed"] == 13

    # 迟到旧版（C-A 拍4 补传 v1）不顶替已见 v2：拍4 年龄仍基于 v2=2
    assert a["beats"][4]["latest_version"] == 2 and a["beats"][4]["age"] == 2
    print("逐拍年龄（9 / 13、迟到旧版不顶替）测试通过")


def test_settlement_and_cases() -> None:
    _, report = _prep()
    cs = report["case_settlements"]

    # 额度9：A 累加9->退0；B 累加13->退4
    assert cs["CASE-A"]["first_settlement"]["topics"][0]["refund_paid"] == 0
    assert cs["CASE-B"]["first_settlement"]["topics"][0]["refund_paid"] == 4
    # 原传输换额度8 -> 退1
    assert cs["CASE-A-Q8"]["first_settlement"]["topics"][0]["refund_paid"] == 1
    # 凭单重投不得再退
    for cid, info in cs.items():
        assert info["replay_settlement_already_settled"] is True, cid
    # 保证金封顶：应退4、保证金3 -> 实退3
    cap = cs["CASE-CAP"]["first_settlement"]["topics"][0]
    assert cap["refund_uncapped"] == 4 and cap["refund_paid"] == 3
    print("结算额度/返点/封顶/重投幂等测试通过")


def test_suspension_reopen_and_nonopen_unknown() -> None:
    _, report = _prep()
    cs = report["case_settlements"]
    # C-D 开放 0..6 但 v1 拍3 才可看 -> 拍0/1/2 无凭，挂起
    d = cs["CASE-D"]["first_settlement"]["topics"][0]
    assert d["suspended"] is True
    assert d["unbacked_open_beats"] == [0, 1, 2]
    # 新案卷重开：仅承保已具证的后段 [3,6) -> 结付
    reopen = cs["CASE-D-REOPEN"]["first_settlement"]["topics"][0]
    assert reopen["suspended"] is False
    assert reopen["refund_paid"] == 4
    # C-C 开放 2..6，拍0/1 无凭但在开放区间外 -> 不拖住已具证的款
    c = cs["CASE-C"]["first_settlement"]["topics"][0]
    assert c["suspended"] is False
    assert c["open_beats"] == [2, 3, 4, 5]
    print("挂起 / 重开 / 非开放无凭不拖款 测试通过")


def test_open_interval_dedup() -> None:
    # 半开区间重叠的拍只计一次
    assert union_beats([(0, 3), (2, 5)]) == {0, 1, 2, 3, 4}
    assert union_beats([(0, 4), (0, 4)]) == {0, 1, 2, 3}
    print("开放区间去重（重复覆盖只计一次）测试通过")


def test_in_transit_explanation() -> None:
    _, report = _prep()
    q = report["classroom_queries"]["C-B_beat3_new_not_arrived"]
    assert q["age"] == 3 and q["latest_version"] == 1
    w = q["why_newer_not_counted"]
    assert any(item["version"] == 2 and item["status"] == "partial" for item in w), w
    assert "赔付未减轻" in q["payout_impact"]
    print("在途新页为何没减轻赔付（当拍证据）测试通过")


def test_classroom_does_not_read_manuscript() -> None:
    # 签发清单（课堂/审计可见）不含原稿正文 payload
    ledger, _ = _prep()
    blob = json.dumps(ledger, ensure_ascii=False)
    assert "payload" not in blob and "消防疏散警示" not in blob
    # 但仍保有摘要用于核验
    assert any(n["digest"] for te in ledger["topics"] for n in te["notices"])
    print("课堂端只拿摘要、不读原稿正文 测试通过")


def test_same_beat_two_versions_take_newer() -> None:
    from notice_audit import audit_topic

    # v1 课初在架（fv0）；v2 恰与某拍全收齐（fv2）。同拍若全收两版取新。
    views = {
        1: Viewability("K", "t", 1, 0, 0, "viewable"),
        2: Viewability("K", "t", 2, 1, 2, "viewable"),
    }
    audit = audit_topic("K", "t", views, 4)
    # 拍0: v1(编发0)->0；拍1: v1->1；拍2: 取 v2(编发1)->1；拍3: v2->2
    assert [b.age for b in audit.beats] == [0, 1, 1, 2]
    assert audit.beats[2].latest_version == 2
    print("同拍全收两版取新 测试通过")


def test_voucher_resubmission_across_case() -> None:
    from notice_audit import audit_topic

    views = {
        1: Viewability("K", "t", 1, 0, 0, "viewable"),
    }
    audits = {("K", "t"): audit_topic("K", "t", views, 5)}
    rooms = [{"classroom_id": "K", "topics": ["t"],
              "open_intervals": [{"start": 0, "end": 5}]}]
    contracts = [{"topic": "t", "quota": 2, "rate_per_unit": 1}]
    case1 = case_from_dict({"case_id": "K1", "covered_classrooms": ["K"],
                            "covered_topics": ["t"], "period": [0, 5],
                            "initial_deposit": 100, "classrooms": rooms,
                            "contracts": contracts})
    case2 = case_from_dict({"case_id": "K2", "covered_classrooms": ["K"],
                            "covered_topics": ["t"], "period": [0, 5],
                            "initial_deposit": 100, "classrooms": rooms,
                            "contracts": contracts})
    shared: dict = {}
    b1 = SettlementBook("合同经办人", 100)
    b1.processed = shared
    r1 = b1.settle(case1, "V-SAME", audits)     # 累加 0+1+2+3+4=10, 超额8, 退8
    b2 = SettlementBook("合同经办人", 100)
    b2.processed = shared
    r2 = b2.settle(case2, "V-SAME", audits)     # 同凭单号重投：不得再退
    assert r2.already_settled is True
    assert r2.deposit_after == b2.deposit        # 保证金未再减少
    assert b2.deposit == 100
    assert r1.total_refund == 8
    print("同一结算凭单跨案卷重投不得再退 测试通过")


if __name__ == "__main__":
    test_signing_constraints()
    test_open_interval_dedup()
    test_replay_viewability()
    test_audit_ages()
    test_settlement_and_cases()
    test_suspension_reopen_and_nonopen_unknown()
    test_in_transit_explanation()
    test_classroom_does_not_read_manuscript()
    test_same_beat_two_versions_take_newer()
    test_voucher_resubmission_across_case()
    print("全部告示时效保约测试通过")
