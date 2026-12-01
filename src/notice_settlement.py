"""保约结算（保约员 + 合同/开馆簿经办人）。

保约员管每间课室**实际开放**的半开区间 [start, end)。要点：
  - 重复覆盖的开放拍**只计一次**（区间并集去重）；
  - 各专题**独立结**：对要求承保的所有开放拍累加年龄；
  - 超出合同额度（quota）的部分每单位返点 rate，封顶于剩余保证金；
  - 同一结算凭单**重投一次不得再退**（凭单幂等，凭 id 去重）；
  - 开放期间若有拍**年龄无凭** → 挂起该专题本期赔付（suspend）；
  - **非开放时**的未知无凭**不应**拖住已具证的款（并集外的无凭拍忽略）。

跨课室：某专题在拍 b 若被多间承保课室开放，只要这些课室在该拍的年龄均
已具证且一致，则该拍计入一次；若有任一课室在 b 无凭或与他室不一致，则该拍
视为无凭（不臆造），挂起本期。

重开：用**新的案卷**（新 case_id）办理，凭单簿跨案卷去重，防止重投退两次。
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

sys.path.insert(0, os.path.dirname(__file__))

from notice_audit import TopicAudit  # noqa: E402


# ---------------- 开放区间（半开 [start, end)） ----------------
def union_beats(intervals: List[Tuple[int, int]]) -> Set[int]:
    beats: Set[int] = set()
    for start, end in intervals:
        beats.update(range(start, end))
    return beats


def classroom_open_beats(classroom: dict) -> Set[int]:
    return union_beats([(iv["start"], iv["end"]) for iv in classroom["open_intervals"]])


# ---------------- 合同 ----------------
@dataclass
class TopicContract:
    topic: str
    quota: int
    rate_per_unit: int


@dataclass
class CaseFile:
    case_id: str
    provider: str
    classrooms: List[dict]
    contracts: Dict[str, TopicContract]
    initial_deposit: int
    covered_topics: List[str]
    covered_classrooms: List[str]
    period: Tuple[int, int]          # 承保时段 [start, end)：只结算落在其中的开放拍

    def covered(self) -> List[dict]:
        wanted = set(self.covered_classrooms)
        return [c for c in self.classrooms if c["classroom_id"] in wanted]

    def topic_open_beats(self, topic: str) -> Set[int]:
        """该专题要求承保的开放拍：相关课室开放区间并集（去重）∩ 承保时段。"""
        beats: Set[int] = set()
        for c in self.covered():
            if topic in c.get("topics", []):
                beats |= classroom_open_beats(c)
        p_start, p_end = self.period
        return {b for b in beats if p_start <= b < p_end}


# ---------------- 结算结果 ----------------
@dataclass
class TopicSettlement:
    topic: str
    quota: int
    rate_per_unit: int
    open_beats: List[int]
    accumulated_age: int
    excess: int
    refund_uncapped: int
    refund_paid: int
    suspended: bool
    unbacked_open_beats: List[int]
    note: str

    def as_public(self) -> dict:
        return {
            "topic": self.topic,
            "quota": self.quota,
            "rate_per_unit": self.rate_per_unit,
            "open_beats": self.open_beats,
            "accumulated_age": self.accumulated_age,
            "excess": self.excess,
            "refund_uncapped": self.refund_uncapped,
            "refund_paid": self.refund_paid,
            "suspended": self.suspended,
            "unbacked_open_beats": self.unbacked_open_beats,
            "note": self.note,
        }


@dataclass
class VoucherResult:
    voucher_id: str
    case_id: str
    topics: List[TopicSettlement]
    deposit_before: int
    deposit_after: int
    total_refund: int
    already_settled: bool = False

    def as_public(self) -> dict:
        return {
            "voucher_id": self.voucher_id,
            "case_id": self.case_id,
            "already_settled": self.already_settled,
            "deposit_before": self.deposit_before,
            "deposit_after": self.deposit_after,
            "total_refund": self.total_refund,
            "topics": [t.as_public() for t in self.topics],
        }


def _age_at(beat: int, classrooms: List[str], topic: str,
            audits: Dict[Tuple[str, str], TopicAudit]) -> Optional[int]:
    """拍 beat 在若干课室下的年龄：全部具证且一致才返回，否则 None（无凭）。"""
    ages = set()
    for classroom in classrooms:
        audit = audits.get((classroom, topic))
        if audit is None:
            return None
        rec = next((r for r in audit.beats if r.beat == beat), None)
        if rec is None or not rec.backed:
            return None
        ages.add(rec.age)
    if len(ages) != 1:
        return None
    return ages.pop()


@dataclass
class SettlementBook:
    """跨案卷的凭单簿与保证金台账（重投幂等、剩余保证金递减）。"""
    provider: str
    deposit: int
    processed: Dict[str, VoucherResult] = field(default_factory=dict)

    def settle(self, case: CaseFile, voucher_id: str,
               audits: Dict[Tuple[str, str], TopicAudit]) -> VoucherResult:
        # 凭单幂等：同一凭单重投一次不得再退 —— 不回显旧账，不递减本台账
        if voucher_id in self.processed:
            prior = self.processed[voucher_id]
            return VoucherResult(
                prior.voucher_id, case.case_id, prior.topics,
                self.deposit, self.deposit, 0, already_settled=True,
            )

        deposit_before = self.deposit
        remaining = self.deposit
        topic_results: List[TopicSettlement] = []
        total_refund = 0

        for topic in case.covered_topics:
            contract = case.contracts[topic]
            open_beats = sorted(case.topic_open_beats(topic))
            # 哪些课室在该专题的开放拍上承担承保
            classrooms = [
                c["classroom_id"] for c in case.covered()
                if topic in c.get("topics", [])
            ]

            backed_ages: Dict[int, int] = {}
            unbacked: List[int] = []
            for beat in open_beats:
                age = _age_at(beat, classrooms, topic, audits)
                if age is None:
                    unbacked.append(beat)
                else:
                    backed_ages[beat] = age

            if unbacked:
                topic_results.append(
                    TopicSettlement(
                        topic, contract.quota, contract.rate_per_unit,
                        open_beats, sum(backed_ages.values()), 0, 0, 0,
                        True, unbacked,
                        f"开放拍 {unbacked} 年龄无凭，挂起本期赔付；"
                        f"已具证的开放拍暂不结付",
                    )
                )
                continue

            accumulated = sum(backed_ages[b] for b in open_beats)
            excess = max(0, accumulated - contract.quota)
            refund_uncapped = excess * contract.rate_per_unit
            refund_paid = min(refund_uncapped, remaining)
            remaining -= refund_paid
            total_refund += refund_paid
            note = "开放期内全部拍具证，正常结付"
            if refund_uncapped > refund_paid:
                note = f"超出剩余保证金：应退 {refund_uncapped}，实退 {refund_paid}"
            topic_results.append(
                TopicSettlement(
                    topic, contract.quota, contract.rate_per_unit,
                    open_beats, accumulated, excess, refund_uncapped,
                    refund_paid, False, [], note,
                )
            )

        result = VoucherResult(
            voucher_id, case.case_id, topic_results,
            deposit_before, remaining, total_refund,
        )
        self.deposit = remaining
        self.processed[voucher_id] = result
        return result


def case_from_dict(raw: dict) -> CaseFile:
    contracts = {
        t["topic"]: TopicContract(t["topic"], int(t["quota"]), int(t["rate_per_unit"]))
        for t in raw["contracts"]
    }
    return CaseFile(
        case_id=raw["case_id"],
        provider=raw.get("_provider", ""),
        classrooms=raw["classrooms"],
        contracts=contracts,
        initial_deposit=int(raw["initial_deposit"]),
        covered_topics=raw["covered_topics"],
        covered_classrooms=raw.get("covered_classrooms", []),
        period=(int(raw["period"][0]), int(raw["period"][1])),
    )
