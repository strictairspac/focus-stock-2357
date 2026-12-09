from collections import Counter

from .optics import Filter, choose, grid_number


def evaluate(query, records, policy, context):
    low = grid_number(query.get("low"), "反差下界", 0, 50)
    high = grid_number(query.get("high"), "反差上界", low, 50)
    tray = grid_number(query.get("tray"), "盘径", 20, 200)
    count = grid_number(query.get("limit", 3), "卡位数量", 1, 5)
    today = grid_number(query.get("print_day"), "冲印日", 0, 3650)
    max_drift = grid_number(query.get("max_drift", 12), "漂移警戒值", 0, 50)
    excluded = Counter()
    compatible = []
    for row in records:
        try:
            item = Filter.from_row(row)
            if type(row.get("inspection_hold")) is not bool:
                raise ValueError("缺少检验标记")
            if row["inspection_hold"]:
                excluded["hold"] += 1
            elif item.tray != tray:
                excluded["tray"] += 1
            elif item.expires < today or item.drift > max_drift:
                excluded["expired_or_drift"] += 1
            elif item.contrast < low - 1 or item.contrast > high + 1:
                excluded["contrast"] += 1
            else:
                compatible.append(item)
        except (ValueError, KeyError):
            excluded["bad_tag"] += 1
    selected = sorted(choose(compatible, count, low, high, today, policy), key=lambda item: (item.contrast, item.key))
    items = [{"id": row.key, "manufacturer": row.maker, "contrast": row.contrast, "until": row.expires,
              "drift": row.drift, "covers": [point for point in range(low, high + 1) if abs(point - row.contrast) <= 1]}
             for row in selected]
    achieved = {level for row in items for level in row["covers"]}
    return {"items": items, "uncovered": sorted(set(range(low, high + 1)) - achieved), "excluded": dict(excluded)}
