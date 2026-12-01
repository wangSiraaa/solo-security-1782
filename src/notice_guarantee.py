"""警示告示时效保约的总编排（接入台）。

串联四路不同经办人提供的事实：
  原稿经办人  → notice_issuance.json（签发清单 + 摘要）
  传输回放经办人 → notice_transmission.json（逐帧收包事件）→ notice_reception
  开馆簿经办人 → notice_classrooms.json（开放半开区间）
  合同经办人  → notice_cases.json（额度/返点/保证金/案卷）

产出 outputs/notice_guarantee_report.json，逐拍可查：
  - 各课室各专题逐拍年龄与“在途新页为何没减轻赔付”；
  - 各案卷结算（额度、累加、超额、返点、封顶、挂起、重投幂等、重开）。
并把关键查询（课室查年龄依据）打印出来。
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from notice_issuance import sign_manuscript  # noqa: E402
from notice_reception import (  # noqa: E402
    build_replays,
    viewabilities_by_classroom_topic,
)
from notice_audit import audit_all, explain_beat  # noqa: E402
from notice_settlement import (  # noqa: E402
    SettlementBook, case_from_dict,
)

ROOT = os.path.join(os.path.dirname(__file__), "..")
OUT = os.path.join(ROOT, "outputs")


def _load(path: str):
    with open(path) as fh:
        return json.load(fh)


def main() -> None:
    issuance_raw = _load(os.path.join(ROOT, "inputs", "notice_issuance.json"))
    ledger = sign_manuscript(issuance_raw)
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "notice_issue_ledger.json"), "w") as fh:
        json.dump(ledger.signed(), fh, indent=2, ensure_ascii=False)

    transmission = _load(os.path.join(ROOT, "inputs", "notice_transmission.json"))
    classrooms_doc = _load(os.path.join(ROOT, "inputs", "notice_classrooms.json"))
    cases_doc = _load(os.path.join(ROOT, "inputs", "notice_cases.json"))

    coverage = {c["classroom_id"]: c["topics"] for c in classrooms_doc["classrooms"]}
    replays = build_replays(ledger.signed(), transmission, coverage)
    views = viewabilities_by_classroom_topic(replays)

    horizon = max(
        iv["end"] for c in classrooms_doc["classrooms"] for iv in c["open_intervals"]
    )
    audits = audit_all(views, horizon)

    # ---- 逐案卷结算。每案卷各自持有初始保证金；
    #      凭单幂等跨案卷共享：同一凭单号在别处重投也不得再退 ----
    case_reports = {}
    books: dict = {}
    shared_vouchers: dict = {}     # voucher_id -> VoucherResult（跨案卷）
    for raw in cases_doc["cases"]:
        case = case_from_dict(raw)
        book = books.get(case.case_id)
        if book is None:
            book = SettlementBook(case.provider or "合同经办人", case.initial_deposit)
            book.processed = shared_vouchers     # 共享凭单簿
            books[case.case_id] = book
        # 重投幂等测试：同一凭单提交两次
        first = book.settle(case, raw["voucher_id"], audits)
        second = book.settle(case, raw["voucher_id"], audits)
        case_reports[raw["case_id"]] = {
            "first_settlement": first.as_public(),
            "replay_settlement_already_settled": second.as_public()["already_settled"],
            "note": raw.get("_note", ""),
        }

    # ---- 逐拍可查的审计证据 ----
    audit_reports = {
        f"{classroom}/{topic}": audit.as_public()
        for (classroom, topic), audit in audits.items()
    }

    # ---- 课室查询样例：C-B 在拍3/4（新页在途，年龄为何未减）与 C-D 无凭挂起 ----
    queries = {
        "C-B_beat3_new_not_arrived": explain_beat(audits, "C-B", "fire-alarm", 3),
        "C-B_beat4_new_not_arrived": explain_beat(audits, "C-B", "fire-alarm", 4),
    }
    if ("C-D", "lab-hazard") in audits:
        query = explain_beat(audits, "C-D", "lab-hazard", 0)
        queries["C-D_beat0_unbacked"] = query
    queries["C-C_beat0_unbacked_but_not_open"] = explain_beat(
        audits, "C-C", "lab-hazard", 0
    )

    report = {
        "issuance_provider": ledger.provider,
        "audits": audit_reports,
        "case_settlements": case_reports,
        "classroom_queries": queries,
    }
    with open(os.path.join(OUT, "notice_guarantee_report.json"), "w") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False, default=float)

    _print_summary(report)


def _print_summary(report: dict) -> None:
    print("== 逐拍年龄（成本专题） ==")
    for key, audit in report["audits"].items():
        if not key.startswith("C-A/") and not key.startswith("C-B/"):
            continue
        ages = [f"{b['age'] if b['backed'] else '∅'}" for b in audit["beats"]]
        print(f"  {key}: {ages}  合计(具证)={audit['total_age_backed']} "
              f"无凭拍={audit['unbacked_beats']}")

    print("\n== 案卷结算 ==")
    for cid, info in report["case_settlements"].items():
        first = info["first_settlement"]
        topic = first["topics"][0]
        print(f"  {cid}: 额度{topic['quota']} 累加{topic['accumulated_age']} "
              f"超额{topic['excess']} 应退{topic['refund_uncapped']} "
              f"实退{topic['refund_paid']} 挂起={topic['suspended']} "
              f"重投已结={info['replay_settlement_already_settled']}  {info['note']}")

    print("\n== 课室查询（在途新页为何没减轻赔付 / 无凭挂起） ==")
    for name, q in report["classroom_queries"].items():
        print(f"  {name}: {q['explanation']}")
        w = q["why_newer_not_counted"]
        if isinstance(w, list):
            for item in w:
                print(f"     - v{item['version']} 编发拍{item['issue_beat']} "
                      f"{item['status']}：{item['note']}")


if __name__ == "__main__":
    main()
