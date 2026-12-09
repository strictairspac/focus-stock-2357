from dataclasses import dataclass
from itertools import combinations


def grid_number(value, label, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label}无效")
    return value


@dataclass(frozen=True)
class Filter:
    key: str
    tray: int
    maker: str
    contrast: int
    expires: int
    drift: int

    @classmethod
    def from_row(cls, row):
        maker = row["maker"]
        if not isinstance(maker, str) or not maker.strip():
            raise ValueError("厂家资料缺失")
        return cls(row["id"], grid_number(row["tray"], "盘径", 20, 200), maker,
                   grid_number(row["contrast"], "反差", 0, 50), grid_number(row["expires"], "检验期", 0, 3650),
                   grid_number(row["drift"], "漂移", 0, 50))


def choose(candidates, size, low, high, today, policy):
    def score(items):
        levels = {item.contrast for item in items}
        brands = {item.maker for item in items}
        covered = sum(1 for point in range(low, high + 1) if any(abs(point - level) <= 1 for level in levels))
        useful = sum(item.expires - today <= policy["freshness_window"] for item in items)
        return (-(covered * 10 + len(brands) * policy["maker_gain"]), -useful, sum(item.drift for item in items),
                tuple(item.key for item in items))
    pool = sorted(candidates, key=lambda item: (item.drift, item.expires, item.key))[:policy["pool"]]
    options = (items for n in range(1, min(size, len(pool)) + 1) for items in combinations(pool, n)
               if len({item.contrast for item in items}) == len(items))
    return min(options, key=score, default=())
