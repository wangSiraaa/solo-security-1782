"""时效审计：逐拍可查的年龄证据（时效审计席）。

规则（对照题面）：
  - 当拍先办理已完整收齐的告示：某版在其“首次可看拍”当拍即可计入；
  - 年龄 = 当前拍号 − 所见**最新版**的编发拍；
  - “所见最新版”取当前拍下所有已可看版本里版号最大者：
      迟到旧版不顶替已看见的新稿（旧版版号小，max 不会选它）；
      同拍若全收两版取新（同为该拍可看时版号大者胜）；
      半张新页 / 订过未到 / 验件失败 —— 均非“可看”，不参与刷新。
  - 若某拍没有任何可看版本（例如课初没有可验的在架旧版），该拍年龄**无凭**，
    必须明列而不能默算。
另给出“为何一张在路上的新页没有减少当期赔付”的查询证据：对某拍，列出
已签发但尚未可看（在途/半张/未到/验件失败）的更新版本，及其首次可看拍。
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional

sys.path.insert(0, os.path.dirname(__file__))

from notice_reception import Viewability  # noqa: E402


@dataclass
class BeatRecord:
    beat: int
    latest_version: Optional[int]
    issue_beat: Optional[int]
    age: Optional[int]           # None 表示当拍无凭
    backed: bool
    deferred_newer: List[dict] = field(default_factory=list)

    def as_public(self) -> dict:
        return {
            "beat": self.beat,
            "latest_version": self.latest_version,
            "issue_beat": self.issue_beat,
            "age": self.age,
            "backed": self.backed,
            "deferred_newer": self.deferred_newer,
        }


@dataclass
class TopicAudit:
    classroom: str
    topic: str
    beats: List[BeatRecord]

    def backed_ages(self) -> Dict[int, int]:
        return {r.beat: r.age for r in self.beats if r.backed}

    def unbacked_beats(self) -> List[int]:
        return [r.beat for r in self.beats if not r.backed]

    def total_age(self) -> int:
        return sum(r.age for r in self.beats if r.backed)

    def as_public(self) -> dict:
        return {
            "classroom": self.classroom,
            "topic": self.topic,
            "beats": [r.as_public() for r in self.beats],
            "unbacked_beats": self.unbacked_beats(),
            "total_age_backed": self.total_age(),
        }


def audit_topic(classroom: str, topic: str, viewabilities: Dict[int, Viewability],
                horizon: int) -> TopicAudit:
    """在拍号 0..horizon-1 上逐拍推出该课室该专题的年龄。"""
    viewable = [
        (v.version, v.issue_beat, v.first_viewable_beat)
        for v in viewabilities.values()
        if v.status == "viewable" and v.first_viewable_beat is not None
    ]

    records: List[BeatRecord] = []
    for beat in range(horizon):
        seen = [(ver, ib) for (ver, ib, fv) in viewable if fv <= beat]
        if not seen:
            rec = BeatRecord(beat, None, None, None, False)
        else:
            ver, ib = max(seen)
            rec = BeatRecord(beat, ver, ib, beat - ib, True)

        latest_seen_ver = rec.latest_version if rec.backed else -1
        deferred = []
        for v in viewabilities.values():
            if v.version <= latest_seen_ver or v.issue_beat > beat:
                continue
            if v.status == "viewable" and v.first_viewable_beat is not None:
                if v.first_viewable_beat > beat:
                    state = v.note_at(beat) or "in_transit"
                    deferred.append({
                        "version": v.version, "issue_beat": v.issue_beat,
                        "first_viewable_beat": v.first_viewable_beat,
                        "status": state,
                        "note": _state_note(state, beat),
                    })
            else:
                state = v.note_at(beat) or v.status
                deferred.append({
                    "version": v.version, "issue_beat": v.issue_beat,
                    "first_viewable_beat": v.first_viewable_beat,
                    "status": state,
                    "note": _state_note(state, beat),
                })
        rec.deferred_newer = deferred
        records.append(rec)
    return TopicAudit(classroom, topic, records)


def _state_note(state: str, beat: int) -> str:
    mapping = {
        "partial": "半张新页（缺帧），本拍不可看，不刷新年龄",
        "not_arrived": "订过却未到，本拍不可看，不刷新年龄",
        "digest_failed": "验件（CRC/摘要）失败，本拍不可看，不刷新年龄",
        "in_transit": "该版尚未到达可看拍，不刷新年龄",
    }
    return mapping.get(state, f"本拍状态 {state}，不可看，不刷新年龄")


def audit_all(viewabilities: Dict[tuple, Dict[int, Viewability]],
              horizon: int) -> Dict[tuple, TopicAudit]:
    """viewabilities 的键为 (classroom, topic)。"""
    return {
        (classroom, topic): audit_topic(classroom, topic, views, horizon)
        for (classroom, topic), views in viewabilities.items()
    }


def explain_beat(audits: Dict[tuple, TopicAudit], classroom: str, topic: str,
                 beat: int) -> dict:
    """课室查询：某专题某拍的年龄依据，以及在路上新页为何没减轻赔付。"""
    rec = next(r for r in audits[(classroom, topic)].beats if r.beat == beat)
    if rec.backed:
        explanation = (
            f"当拍所见最新可看版为 v{rec.latest_version}（编发拍 {rec.issue_beat}），"
            f"年龄 = {beat} − {rec.issue_beat} = {rec.age}。"
        )
    else:
        explanation = "当拍没有可验的在架旧版，年龄无凭，须明列。"
    reason = rec.deferred_newer or (
        "当拍无更新版在途：本拍年龄即由所见最新版决定。"
    )
    # 若此拍本可因更新版刷新，却因不可看而未能刷新，赔付就未减轻
    payout_note = None
    if rec.backed and rec.deferred_newer:
        newer = max(rec.deferred_newer, key=lambda d: d["version"])
        ideal_age = beat - newer["issue_beat"]        # 若新页可看本可达的年龄
        payout_note = (
            f"若 v{newer['version']}（编发拍 {newer['issue_beat']}）本拍已可看，"
            f"年龄本可降到 {ideal_age}；但它 {newer['status']}，故本拍仍按 v"
            f"{rec.latest_version} 记 {rec.age}，赔付未减轻。"
        )
    return {
        "classroom": classroom,
        "topic": topic,
        "beat": beat,
        "age": rec.age,
        "backed": rec.backed,
        "latest_version": rec.latest_version,
        "issue_beat": rec.issue_beat,
        "why_newer_not_counted": reason,
        "explanation": explanation,
        "payout_impact": payout_note or "本拍无可看更新版在途，赔付按当前所见最新版计。",
    }
