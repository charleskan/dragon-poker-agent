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
        if item["source"] == "rule":
            key, ref = row.get("source_key"), row.get("reference_id")
            if (item["target"] != "$difficulty" or not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key)
                    or type(ref) is not int or not 0 < ref < 2**63):
                continue
            item.update(source_key=key, reference_id=ref)
        out.append(item)
    return out
