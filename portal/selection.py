import re


def selections(records):
    if not isinstance(records, list):
        return []
    limits = dict(round=2, x=540, y=1200, frame=2**53, seq=2**53, count=2**31)
    out = []
    for row in records[:2]:
        if (not isinstance(row, dict) or row.get("target") not in ("$difficulty", "row_context")
                or row.get("source") not in ("model", "replay", "rule")
                or not all(type(row.get(k)) is int and 0 <= row[k] < n for k, n in limits.items())
                or row["round"] != 1 or row["count"] < 1 or row["seq"] < 1):
            continue
        item = dict(target=row["target"], source=row["source"], **{k: row[k] for k in limits})
        if item["source"] == "rule" or "source_key" in row and "reference_id" not in row:
            key = row.get("source_key")
            if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key):
                continue
            item["source_key"] = key
        if item["source"] == "rule":
            ref = row.get("reference_id")
            if item["target"] != "$difficulty" or type(ref) is not int or not 0 < ref < 2**63:
                continue
            item["reference_id"] = ref
        out.append(item)
    return out
