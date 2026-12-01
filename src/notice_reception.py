"""告示收包、重组与摘要核验（传输回放经办人）。

课堂从“传输回放”里得到的是一串**带拍号的收包事件**，而非直接的真值：
  - 一个告示版本可能分多帧到达，一帧一帧在某个拍落袋；
  - 迟到帧可能在更晚的拍补齐（第 3 拍的 seq0 与第 5 拍补齐的末帧可合并重组）；
  - 可能半张新页（缺帧）、可能整版没到（订过却未到）、可能验件（CRC/摘要）失败。

本模块把每间课室、每份（专题, 版号）的收包事件重放成“哪一拍它**第一次真正可看**”。
可看的判据（缺一不可）：
  1. 全帧到齐（seq 覆盖 [0, total-1]）；
  2. 全部帧 CRC 通过；
  3. 重组体 SHA256 与签发清单摘要一致。

若某版始终凑不齐或验件失败，则不产出可看拍（first_viewable_beat=None），
课堂不得据此刷新。不同课室的到达时点各自独立。
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(__file__))

import base64  # noqa: E402

from framing import crc32_hex, sha256_hex  # noqa: E402


@dataclass
class Packet:
    beat: int
    seq: int
    total: int
    payload: bytes
    crc: str
    crc_ok: bool = True


@dataclass
class VersionReplay:
    classroom: str
    topic: str
    version: int
    issue_beat: int
    expected_digest: str
    packets: List[Packet] = field(default_factory=list)


@dataclass
class Viewability:
    classroom: str
    topic: str
    version: int
    issue_beat: int
    first_viewable_beat: Optional[int]
    status: str              # viewable / partial / not_arrived / digest_failed
    # 每个拍（在可看之前）该版“当时”的状态，用于回答“为何在途新页不刷新”
    beat_notes: Dict[int, str] = field(default_factory=dict)

    def note_at(self, beat: int) -> Optional[str]:
        return self.beat_notes.get(beat)

    def as_public(self) -> dict:
        return {
            "classroom": self.classroom,
            "topic": self.topic,
            "version": self.version,
            "issue_beat": self.issue_beat,
            "first_viewable_beat": self.first_viewable_beat,
            "status": self.status,
            "beat_notes": {str(k): v for k, v in self.beat_notes.items()},
        }


def replay_version(vr: VersionReplay) -> Viewability:
    """重放单版收包：累积分片，取最早的可重组-且验件通过的拍为可看拍。"""
    if not vr.packets:
        return Viewability(vr.classroom, vr.topic, vr.version, vr.issue_beat, None,
                           "not_arrived")

    by_beat: Dict[int, List[Packet]] = {}
    for pk in vr.packets:
        by_beat.setdefault(pk.beat, []).append(pk)

    chunks: Dict[int, bytes] = {}
    total: Optional[int] = None
    had_crc_failure = False
    ever_complete = False
    beat_notes: Dict[int, str] = {}
    last_beat = max(by_beat)
    for beat in sorted(by_beat):
        crc_broken_this_beat = False
        # 当拍先办理已到帧（并入缓冲），再在本拍末判定是否完整可看
        for pk in by_beat[beat]:
            total = pk.total
            if not pk.crc_ok or crc32_hex(pk.payload) != pk.crc:
                had_crc_failure = True
                crc_broken_this_beat = True
                continue
            chunks[pk.seq] = pk.payload
        complete = total is not None and all(i in chunks for i in range(total))
        if complete:
            ever_complete = True
            blob = b"".join(chunks[i] for i in range(total))
            if sha256_hex(blob) == vr.expected_digest:
                return Viewability(vr.classroom, vr.topic, vr.version,
                                   vr.issue_beat, beat, "viewable", beat_notes)
            beat_notes[beat] = "digest_failed"
        else:
            beat_notes[beat] = "partial" if not crc_broken_this_beat else "digest_failed"

    status = "digest_failed" if (ever_complete or had_crc_failure) else "partial"
    return Viewability(vr.classroom, vr.topic, vr.version, vr.issue_beat, None,
                       status, beat_notes)


def build_replays(
    issuance: dict,
    transmission: dict,
    coverage: Dict[str, List[str]],
) -> Dict[str, Dict[str, List[VersionReplay]]]:
    """构造逐课室、逐专题的逐版重放输入。

    coverage: {classroom_id: [topic, ...]} —— 每间课室关心（订过）的专题。
    签发清单里该专题的每一份告示都先登记（即使没有任何收包事件，
    也作为“订过却未到”的 not_arrived 进入重放），再叠加收包事件。
    """
    # 签发索引：(topic, version) -> (issue_beat, digest, payload)
    index: Dict[Tuple[str, int], Tuple[int, str]] = {}
    for te in issuance["topics"]:
        for n in te["notices"]:
            index[(te["topic"], n["version"])] = (n["issue_beat"], n["digest"])

    replays: Dict[str, Dict[str, List[VersionReplay]]] = {}
    for classroom, topics in coverage.items():
        per_topic: Dict[str, List[VersionReplay]] = {}
        for topic in topics:
            vr_list: List[VersionReplay] = []
            for (tp, ver), (ib, digest) in index.items():
                if tp == topic:
                    vr_list.append(VersionReplay(classroom, topic, ver, ib, digest))
            vr_list.sort(key=lambda r: r.version)
            per_topic[topic] = vr_list
        replays[classroom] = per_topic

    for ev in transmission["events"]:
        classroom = ev["classroom"]
        topic = ev["topic"]
        version = int(ev["version"])
        if (topic, version) not in index:
            continue
        vr_list = replays.setdefault(classroom, {}).setdefault(topic, [])
        target = next((r for r in vr_list if r.version == version), None)
        if target is None:
            ib, digest = index[(topic, version)]
            target = VersionReplay(classroom, topic, version, ib, digest)
            vr_list.append(target)
            vr_list.sort(key=lambda r: r.version)
        payload = (
            base64.b64decode(ev["payload_b64"])
            if "payload_b64" in ev
            else ev["payload"].encode("utf-8")
        )
        crc = ev.get("crc") or crc32_hex(payload)
        target.packets.append(
            Packet(
                beat=int(ev["beat"]),
                seq=int(ev["seq"]),
                total=int(ev["total"]),
                payload=payload,
                crc=crc,
                crc_ok=ev.get("crc_ok", True),
            )
        )
    return replays


def viewabilities_by_classroom_topic(
    replays: Dict[str, Dict[str, List[VersionReplay]]]
) -> Dict[Tuple[str, str], Dict[int, Viewability]]:
    out: Dict[Tuple[str, str], Dict[int, Viewability]] = {}
    for classroom, per_topic in replays.items():
        for topic, vr_list in per_topic.items():
            out[(classroom, topic)] = {
                vr.version: replay_version(vr) for vr in vr_list
            }
    return out


if __name__ == "__main__":
    import json

    ROOT = os.path.join(os.path.dirname(__file__), "..")
    issuance = json.load(open(os.path.join(ROOT, "outputs", "notice_issue_ledger.json")))
    transmission = json.load(open(os.path.join(ROOT, "inputs", "notice_transmission.json")))
    coverage = {c["classroom_id"]: c["topics"] for c in
                json.load(open(os.path.join(ROOT, "inputs", "notice_classrooms.json")))["classrooms"]}
    views = viewabilities_by_classroom_topic(build_replays(issuance, transmission, coverage))
    print("逐课室逐版首次可看拍：")
    for (classroom, topic), vs in views.items():
        for v in vs.values():
            print(f"  {classroom}/{topic} v{v.version} 编发拍={v.issue_beat} "
                  f"首次可看={v.first_viewable_beat} 状态={v.status}")
