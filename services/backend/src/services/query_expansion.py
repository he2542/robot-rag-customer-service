"""基于内置资料用词的本地术语桥接，不调用模型。"""

from dataclasses import dataclass
import unicodedata


MAX_EXPANSION_TERMS = 6
# 目标词来自故障排除、维护保养和选购指南；不推断故障原因。
BRIDGES = (
    (("回不去底座", "找不到底座", "回不了家", "找不着回去充电"), ("充电座", "回充传感器")),
    (("充不进去", "充不上电"), ("充电触点", "电源适配器")),
    (("转圈圈", "原地打转", "一直转圈"), ("驱动轮", "万向轮")),
    (("不出水", "水没有出来", "布一直是干的"), ("水箱", "出水管", "出水量")),
    (("吸不干净", "吸灰越来越没劲", "吸不动灰", "吸不起来"), ("尘盒", "滤网", "风道", "吸力")),
    (("连不上网", "配不上网", "联网失败"), ("WiFi", "2.4G", "路由器")),
    (("毛发缠住", "头发缠住", "头发绕住"), ("主刷", "边刷", "缠绕")),
    (("乱撞", "老是撞桌腿", "总撞家具"), ("避障摄像头", "防撞条")),
    (("声音很大", "太吵了", "响声很大"), ("噪音", "异响")),
    (("墙边扫不到", "墙边总有一圈灰"), ("边刷", "沿边传感器")),
    (("爬不过去", "过不了门槛"), ("越障能力", "驱动轮")),
    (("房间图变得乱七八糟", "地图乱了"), ("建图", "地图错乱")),
    (("养猫买哪种", "养狗买哪种", "长头发买哪种"), ("防缠绕", "主刷")),
    (("不想倒垃圾", "懒得倒垃圾"), ("自动集尘", "集尘袋")),
)


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


_STANDARD_TERMS = tuple({_normalize(term) for _, terms in BRIDGES for term in terms})


@dataclass(frozen=True)
class QueryExpansion:
    query: str
    terms: tuple[str, ...] = ()

    @property
    def expanded(self) -> bool:
        return bool(self.terms)

    @property
    def retrieval_query(self) -> str:
        return self.query + " " + " ".join(self.terms) if self.terms else self.query


def expand_query(query: str) -> QueryExpansion:
    normalized = _normalize(query)
    # 已有规范词时保留整句，保护标准问法，也保证重复扩展幂等。
    if any(term in normalized for term in _STANDARD_TERMS):
        return QueryExpansion(query)
    terms = []
    for expressions, targets in BRIDGES:
        if any(_normalize(expression) in normalized for expression in expressions):
            for term in targets:
                if term not in terms:
                    terms.append(term)
                if len(terms) == MAX_EXPANSION_TERMS:
                    return QueryExpansion(query, tuple(terms))
    return QueryExpansion(query, tuple(terms))
