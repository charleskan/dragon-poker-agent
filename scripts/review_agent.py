"""離線核對 Agent 紀錄，按畫面特徵和建議分組。無裝置連線或模型請求。"""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import median

from drapo.agent_trace import records, summarize


def cases(path):
    if path.is_dir():
        yield from (record for _, record in records(path))
        return
    # Browser exports have one case per line, each with the original events.
    # Never trust a top-level "verified" flag or exported coordinates.
    with path.open("rb") as src:
        while line := src.readline(1_100_001):
            if len(line) > 1_100_000:
                raise ValueError("紀錄過大")
            item = json.loads(line)
            case = summarize(item["events"])
            if case is None or case["id"] != item["id"]:
                raise ValueError("紀錄未通過核對")
            yield case


def review(paths):
    groups = defaultdict(list)
    seen = set()
    for path in paths:
        for case in cases(path):
            if case["id"] in seen:
                continue
            seen.add(case["id"])
            first = case["events"][0]
            key = (first["reason"], first["context"]["pattern"], case["choice"] or "-")
            groups[key].append(case)
    output = []
    for (reason, pattern, choice), group in groups.items():
        latencies = [row["latencyMs"] for row in group if row["latencyMs"] is not None]
        observed = [row for row in group if row["verified"]]
        output.append(
            dict(
                pattern=pattern,
                reason=reason,
                choice=choice,
                calls=len(group),
                ack=sum(row["acknowledged"] for row in group),
                verified=len(observed),
                medianMs=median(latencies) if latencies else None,
                outcomes=dict(Counter(row["outcome"] for row in group)),
                verifiedCases=[row["id"] for row in observed],
            )
        )
    return sorted(output, key=lambda g: (-g["verified"], -g["calls"], g["pattern"], g["choice"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "sources", nargs="+", type=Path, help="後台匯出的 JSONL 檔案或租戶的 recovery 目錄"
    )
    parser.add_argument("--verified", action="store_true", help="只列出至少有一次已核實操作的組別")
    args = parser.parse_args()
    try:
        groups = review(args.sources)
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        RecursionError,
        OverflowError,
    ):
        parser.error("未能讀取或核對紀錄，請檢查來源是否完整。")
    for group in groups:
        if not args.verified or group["verified"]:
            print(json.dumps(group, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
