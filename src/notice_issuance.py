"""警示告示签发（原稿经办人）。

一份告示由发行人签出四要素：专题、版号、在本演练公共格钟上的编发拍、
以及载荷摘要。约束：
  - 同专题的版号**严格递增**（不得回退到旧版号）；
  - 编发拍沿公共格钟**不倒走**（后签的告示不得早于前一份的编发拍）。

本模块只负责“原稿”这一路事实：签发清单与签名摘要。课堂端只拿摘要，
不读原稿正文 —— 两路由不同经办人提供。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Dict, List


class ManuscriptError(ValueError):
    """原稿违反签发约束（版号回退 / 编发拍倒走）时抛出。"""


def payload_digest(payload: str) -> str:
    """载荷摘要：对告示正文取 SHA256（与分帧重组的核验口径一致）。"""
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SignedNotice:
    topic: str
    version: int
    issue_beat: int
    digest: str
    payload: str            # 原稿正文，仅签发端持有；课堂端只拿 digest

    def public_view(self) -> dict:
        return {
            "topic": self.topic,
            "version": self.version,
            "issue_beat": self.issue_beat,
            "digest": self.digest,
        }


@dataclass
class IssueLedger:
    provider: str
    notices: Dict[str, List[SignedNotice]]

    def notices_for(self, topic: str) -> List[SignedNotice]:
        return self.notices.get(topic, [])

    def topics(self) -> List[str]:
        return list(self.notices)

    def digests(self, topic: str) -> Dict[int, str]:
        """课堂端持有的那部分：专题/版号/编发拍/摘要（不含正文）。"""
        return {n.version: n.digest for n in self.notices_for(topic)}

    def signed(self) -> dict:
        """面向课堂/审计的可签署清单（不含原稿正文）。"""
        return {
            "provider": self.provider,
            "topics": [
                {
                    "topic": topic,
                    "notices": [n.public_view() for n in self.notices_for(topic)],
                }
                for topic in self.topics()
            ],
        }


def sign_manuscript(raw: dict) -> IssueLedger:
    """校验并签发一份原稿。违反版号严格递增 / 编发拍不倒走即拒绝签发。"""
    provider = raw.get("_provider", "")
    notices: Dict[str, List[SignedNotice]] = {}
    for entry in raw["topics"]:
        topic = entry["topic"]
        prev_version = None
        prev_beat = None
        signed: List[SignedNotice] = []
        for n in entry["notices"]:
            version = int(n["version"])
            issue_beat = int(n["issue_beat"])
            if prev_version is not None and version <= prev_version:
                raise ManuscriptError(
                    f"{topic}: 版号须严格递增，{version} 不大于前一份 {prev_version}"
                )
            if prev_beat is not None and issue_beat < prev_beat:
                raise ManuscriptError(
                    f"{topic}: 编发拍不倒走，{issue_beat} 早于前一份 {prev_beat}"
                )
            payload = n["payload"]
            signed.append(
                SignedNotice(topic, version, issue_beat, payload_digest(payload), payload)
            )
            prev_version, prev_beat = version, issue_beat
        notices[topic] = signed
    return IssueLedger(provider, notices)


if __name__ == "__main__":
    import json
    import os
    import sys

    sys.path.insert(0, os.path.dirname(__file__))
    ROOT = os.path.join(os.path.dirname(__file__), "..")
    with open(os.path.join(ROOT, "inputs", "notice_issuance.json")) as fh:
        ledger = sign_manuscript(json.load(fh))
    out = ledger.signed()
    os.makedirs(os.path.join(ROOT, "outputs"), exist_ok=True)
    with open(os.path.join(ROOT, "outputs", "notice_issue_ledger.json"), "w") as fh:
        json.dump(out, fh, indent=2, ensure_ascii=False)
    print("签发清单已落盘 → outputs/notice_issue_ledger.json")
    for topic in ledger.topics():
        for n in ledger.notices_for(topic):
            print(f"  {topic} v{n.version} 编发拍={n.issue_beat} 摘要={n.digest[:12]}…")
