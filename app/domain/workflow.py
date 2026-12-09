from .optics import Filter, grid_number


def apply(command, payload, records, policy, context):
    current = next((row for row in records if row["id"] == payload.get("filter")), None)
    if not current:
        raise ValueError("滤片不存在")
    revision = grid_number(payload.get("revision"), "复核版号", 1, 10000000)
    if revision != current["revision"]:
        raise ValueError("过时的滤片版号")
    ticket = payload.get("ticket")
    if not isinstance(ticket, str) or not ticket.startswith("OP-") or ticket == current.get("ticket"):
        raise ValueError("须关联新的光密度试条")
    updated = {**current, "revision": revision + 1, "ticket": ticket}
    if command == "retire_filter":
        if current["inspection_hold"]:
            raise ValueError("该滤片已经下架")
        updated["inspection_hold"] = True
    elif command == "requalify_filter":
        updated["expires"] = grid_number(payload.get("expires"), "复测到期", current["expires"] + 1, 3650)
        updated["drift"] = grid_number(payload.get("drift"), "重复度", 0, policy["next_drift_ceiling"])
        updated["inspection_hold"] = False
    else:
        raise ValueError("未知滤片流转")
    parsed = Filter.from_row(updated)
    return {"changes": [updated], "response": {"id": parsed.key, "revision": updated["revision"],
            "until": parsed.expires, "held": updated["inspection_hold"]}}
