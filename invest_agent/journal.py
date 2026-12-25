"""决策日志：每次运行的结构化结果按天保存，供盘后复盘对照。"""
from __future__ import annotations

import json
from pathlib import Path


def record(root: Path, payload: dict) -> None:
    folder = root / "journal" / payload["date"]
    folder.mkdir(parents=True, exist_ok=True)
    stamp = payload["generated_at"][11:16].replace(":", "")  # 文件名不能用冒号：Windows 会挂
    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    (folder / f"{payload['job']}-{stamp}.json").write_text(text, encoding="utf-8")
    summary = {key: payload.get(key) for key in ("job", "date", "generated_at", "llm_used", "headline")}
    with (root / "journal" / "decisions.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(summary, ensure_ascii=False) + "\n")


def latest(root: Path, day: str, job_id: str) -> dict | None:
    """取某天某个流程最近一次的结果。"""
    folder = root / "journal" / day
    for path in sorted(folder.glob(f"{job_id}-*.json"), reverse=True):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return None
