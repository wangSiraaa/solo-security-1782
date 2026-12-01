"""生成告示工单的确定性输入（离线、仅标准库）。

从 inputs/notice_issuance.json 的原稿正文出发，按拍/分片切出“传输回放”事件，
并生成课室开放区间与案卷。所有帧载荷以 base64 承载，CRC 与摘要都由本生成器
按真实字节算出，保证与签发清单（notice_issue_ledger.json）的 SHA256 一致。

运行：python3 tools/make_notice_inputs.py
产物：
  inputs/notice_transmission.json   逐帧收包事件（传输回放经办人）
  inputs/notice_classrooms.json     课室与开放半开区间（开馆簿经办人）
  inputs/notice_cases.json          合同与案卷（合同经办人）
"""
import base64
import json
import os
import sys
import zlib
from math import ceil

ROOT = os.path.join(os.path.dirname(__file__), "..")
CHUNK = 24          # 每片字节数：足够小以产生多帧、暴露半张新页

TOPIC_ORDER = {"fire-alarm": 0, "lab-hazard": 1}


def crc32_hex(data: bytes) -> str:
    return f"{zlib.crc32(data) & 0xFFFFFFFF:08x}"


def split_frames(payload: str):
    """把一段正文切成分片，返回 [(seq, total, piece_bytes), ...]。"""
    blob = payload.encode("utf-8")
    total = max(1, ceil(len(blob) / CHUNK))
    pieces = [blob[i * CHUNK:(i + 1) * CHUNK] for i in range(total)]
    return [(i, total, pieces[i]) for i in range(total)]


def frame_events(classroom, topic, version, beat, piece, seq, total, crc_ok=True):
    payload_b64 = base64.b64encode(piece).decode("ascii")
    ev = {
        "classroom": classroom,
        "topic": topic,
        "version": version,
        "beat": beat,
        "seq": seq,
        "total": total,
        "payload_b64": payload_b64,
        "crc": crc32_hex(piece),
    }
    if not crc_ok:
        ev["crc_ok"] = False
    return ev


def load_payloads():
    with open(os.path.join(ROOT, "inputs", "notice_issuance.json")) as fh:
        raw = json.load(fh)
    payloads = {}
    for te in raw["topics"]:
        for n in te["notices"]:
            payloads[(te["topic"], n["version"])] = n["payload"]
    return payloads


def build_events(payloads):
    ev = []

    def emit(classroom, topic, version, beat, *, only_seqs=None, skip_last_at=None):
        for seq, total, piece in split_frames(payloads[(topic, version)]):
            if only_seqs is not None and seq not in only_seqs:
                continue
            if skip_last_at is not None and beat == skip_last_at and seq == total - 1:
                continue
            ev.append(frame_events(classroom, topic, version, beat, piece, seq, total))

    # ---- C-A：v1 课初在架（拍0全到）；v2 编于2、拍3全到；v1 旧版拍4补传（不刷新）----
    emit("C-A", "fire-alarm", 1, 0)
    emit("C-A", "fire-alarm", 2, 3)
    emit("C-A", "fire-alarm", 1, 4)          # 迟到旧版补传

    # ---- C-B：v1 拍0；v2 拍3 缺末帧（半张新页），拍5 补齐 -> 拍5 才可看 ----
    emit("C-B", "fire-alarm", 1, 0)
    emit("C-B", "fire-alarm", 2, 3, skip_last_at=3)   # 拍3 缺末帧
    # 拍5 仅补末帧（seq = total-1）
    last_seq, total, piece = split_frames(payloads[("fire-alarm", 2)])[-1]
    ev.append(frame_events("C-B", "fire-alarm", 2, 5, piece, last_seq, total))

    # ---- C-C：lab-hazard v1 拍2 到齐；开放仅 2..5；拍0/1 无凭但非开放 ----
    emit("C-C", "lab-hazard", 1, 2)

    # ---- C-D：lab-hazard v1 拍3 才到齐；开放 0..5 -> 拍0/1/2 无凭挂起 ----
    emit("C-D", "lab-hazard", 1, 3)

    return ev


def build_classrooms():
    return {
        "_provider": "开馆簿经办人",
        "_comment": "每间课室实际开放的半开区间 [start,end)；重复覆盖的拍只计一次。",
        "classrooms": [
            {"classroom_id": "C-A", "topics": ["fire-alarm"],
             "open_intervals": [{"start": 0, "end": 6}]},
            {"classroom_id": "C-B", "topics": ["fire-alarm"],
             "open_intervals": [{"start": 0, "end": 6}]},
            {"classroom_id": "C-C", "topics": ["lab-hazard"],
             "open_intervals": [{"start": 2, "end": 6}]},
            {"classroom_id": "C-D", "topics": ["lab-hazard"],
             "open_intervals": [{"start": 0, "end": 6}]},
        ],
    }


def build_cases():
    return {
        "_provider": "合同经办人",
        "_comment": "各案卷各自签发凭单；重开须使用新 case_id。deposit 为初始保证金。",
        "cases": [
            {"case_id": "CASE-A", "covered_classrooms": ["C-A"],
             "covered_topics": ["fire-alarm"], "period": [0, 6], "initial_deposit": 100,
             "classrooms": build_classrooms()["classrooms"],
             "contracts": [{"topic": "fire-alarm", "quota": 9, "rate_per_unit": 1}],
             "voucher_id": "V-A"},
            {"case_id": "CASE-B", "covered_classrooms": ["C-B"],
             "covered_topics": ["fire-alarm"], "period": [0, 6], "initial_deposit": 100,
             "classrooms": build_classrooms()["classrooms"],
             "contracts": [{"topic": "fire-alarm", "quota": 9, "rate_per_unit": 1}],
             "voucher_id": "V-B"},
            {"case_id": "CASE-A-Q8", "covered_classrooms": ["C-A"],
             "covered_topics": ["fire-alarm"], "period": [0, 6], "initial_deposit": 100,
             "classrooms": build_classrooms()["classrooms"],
             "contracts": [{"topic": "fire-alarm", "quota": 8, "rate_per_unit": 1}],
             "voucher_id": "V-A-Q8", "_note": "原传输，仅换额度"},
            {"case_id": "CASE-C", "covered_classrooms": ["C-C"],
             "covered_topics": ["lab-hazard"], "period": [2, 6], "initial_deposit": 100,
             "classrooms": build_classrooms()["classrooms"],
             "contracts": [{"topic": "lab-hazard", "quota": 10, "rate_per_unit": 1}],
             "voucher_id": "V-C"},
            {"case_id": "CASE-D", "covered_classrooms": ["C-D"],
             "covered_topics": ["lab-hazard"], "period": [0, 6], "initial_deposit": 100,
             "classrooms": build_classrooms()["classrooms"],
             "contracts": [{"topic": "lab-hazard", "quota": 8, "rate_per_unit": 1}],
             "voucher_id": "V-D"},
            {"case_id": "CASE-D-REOPEN", "covered_classrooms": ["C-D"],
             "covered_topics": ["lab-hazard"], "period": [3, 6], "initial_deposit": 100,
             "classrooms": build_classrooms()["classrooms"],
             "contracts": [{"topic": "lab-hazard", "quota": 8, "rate_per_unit": 1}],
             "voucher_id": "V-D-REOPEN", "_note": "新案卷重开：仅承保已具证的后段"},
            {"case_id": "CASE-CAP", "covered_classrooms": ["C-B"],
             "covered_topics": ["fire-alarm"], "period": [0, 6], "initial_deposit": 3,
             "classrooms": build_classrooms()["classrooms"],
             "contracts": [{"topic": "fire-alarm", "quota": 9, "rate_per_unit": 1}],
             "voucher_id": "V-CAP", "_note": "应退4、保证金仅3 -> 实退3（封顶）"},
        ],
    }


def main():
    payloads = load_payloads()
    events = build_events(payloads)
    events.sort(key=lambda e: (e["beat"], TOPIC_ORDER.get(e["topic"], 9),
                               e["classroom"], e["version"], e["seq"]))
    transmission = {
        "_provider": "传输回放经办人",
        "_comment": "逐帧收包事件；payload_b64 为分片原始字节。crc_ok=false 表示到达帧损坏。",
        "events": events,
    }
    with open(os.path.join(ROOT, "inputs", "notice_transmission.json"), "w") as fh:
        json.dump(transmission, fh, indent=2, ensure_ascii=False)
    with open(os.path.join(ROOT, "inputs", "notice_classrooms.json"), "w") as fh:
        json.dump(build_classrooms(), fh, indent=2, ensure_ascii=False)
    with open(os.path.join(ROOT, "inputs", "notice_cases.json"), "w") as fh:
        json.dump(build_cases(), fh, indent=2, ensure_ascii=False)
    print("已生成 notice_transmission.json / notice_classrooms.json / notice_cases.json"
          f"（{len(events)} 个收包事件）")


if __name__ == "__main__":
    main()
