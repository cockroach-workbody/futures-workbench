"""三类买卖点判定 + 区间套定位。

缠师原文定义（三类买卖点）：

  第一类买点：某级别下跌趋势中，一个次级别走势类型向下跌破最后一个
                走势中枢后形成的背驰点。（一卖对称）
                位置特征 —— 只出现在（下跌确立后的）中枢下方。
  第二类买点：第一类买点后，次级别走势类型结束于一个不跌破第一类买点
                低点的次级别低点。（二卖对称）
                位置特征 —— 可在任何位置，力度不同后续演化差别很大。
  第三类买点：一个次级别走势类型向上离开走势中枢，然后以一个次级别走势
                类型回抽，其低点不跌入中枢区间（ZG 之上）。
                （三卖对称：回抽高点不升破 ZD）
                位置特征 —— 唯一的只在中枢上方形成。

  缠中说禅背驰-买卖点定理：任一背驰都必然制造某级别的买卖点，
    任一级别的买卖点都必然源自某级别走势的背驰。
"""

from dataclasses import dataclass, field
from typing import List, Optional, Sequence

from chan_core import Segment
from chan_center import Center, Divergence


@dataclass
class TradePoint:
    """买卖点。kind ∈ {'1','2','3'}，side=1 买点 / -1 卖点。"""
    kind: str
    side: int
    idx: int                # 触发 K 线索引
    price: float
    center_index: Optional[int] = None
    segment_index: Optional[int] = None
    reason: str = ""
    strength: float = 0.0   # 力度：背驰比值或突破幅度，0~1 越大越强

    @property
    def label(self) -> str:
        side = "买" if self.side > 0 else "卖"
        return f"{self.kind}{side}"

    def to_dict(self):
        return {
            "kind": self.kind,
            "label": self.label,
            "side": self.side,
            "idx": self.idx,
            "price": round(self.price, 4),
            "center": self.center_index,
            "segment": self.segment_index,
            "reason": self.reason,
            "strength": round(self.strength, 4),
        }


def find_trade_points(segments: Sequence[Segment],
                      centers: Sequence[Center],
                      divergences: Sequence[Divergence]) -> List[TradePoint]:
    """汇总三类买卖点。

    实现按原文的"中枢锚定"逻辑：
      一买 —— 由下跌趋势背驰点（Divergence.direction=-1, kind='trend'）给出。
      二买 —— 一买之后向上笔的最高点，再向后找不跌破一买低点的次级别低点。
      三买 —— 向上离开中枢的回抽，其低点高于中枢 ZG。
    """
    points: List[TradePoint] = []

    first_buys = [d for d in divergences if d.direction < 0]
    first_sells = [d for d in divergences if d.direction > 0]

    for d in first_buys:
        points.append(TradePoint(
            kind="1", side=1, idx=d.idx_b, price=d.price_b,
            segment_index=d.seg_b,
            reason=("下跌趋势背驰，一买" if d.kind == "trend" else "盘整背驰买点（级别较低，非严格一买）"),
            strength=max(0.0, 1.0 - d.ratio),
        ))

    for d in first_sells:
        points.append(TradePoint(
            kind="1", side=-1, idx=d.idx_b, price=d.price_b,
            segment_index=d.seg_b,
            reason=("上涨趋势背驰，一卖" if d.kind == "trend" else "盘整背驰卖点（级别较低，非严格一卖）"),
            strength=max(0.0, 1.0 - d.ratio),
        ))

    points.extend(_second_points(segments, first_buys, side=1))
    points.extend(_second_points(segments, first_sells, side=-1))
    points.extend(_third_points(segments, centers, side=1))
    points.extend(_third_points(segments, centers, side=-1))

    points.sort(key=lambda p: (p.idx, p.kind))
    return points


def _second_points(segments: Sequence[Segment],
                   firsts: Sequence[Divergence], side: int) -> List[TradePoint]:
    """二买/二卖：一买之后次级别回抽不破一买极值。"""
    out: List[TradePoint] = []
    for d in firsts:
        b = d.seg_b
        if b + 2 >= len(segments):
            continue
        rebound = segments[b + 1]      # 一买后的反向段
        pullback = segments[b + 2]    # 次级别回抽
        if rebound.direction != -side:
            continue
        if side > 0:
            # 一买后应先向上，反抽低点不破一买低点
            if pullback.direction >= 0:
                continue
            if pullback.end_price <= d.price_b:
                continue
            strength = min(1.0, (pullback.end_price - d.price_b) /
                           max(abs(d.price_b) * 0.01, 1e-9) / 5.0)
            out.append(TradePoint(
                kind="2", side=1, idx=pullback.end_idx, price=pullback.end_price,
                segment_index=b + 2,
                reason="一买后次级别回抽未破一买低点，二买",
                strength=max(0.2, strength),
            ))
        else:
            if pullback.direction <= 0:
                continue
            if pullback.end_price >= d.price_b:
                continue
            strength = min(1.0, (d.price_b - pullback.end_price) /
                           max(abs(d.price_b) * 0.01, 1e-9) / 5.0)
            out.append(TradePoint(
                kind="2", side=-1, idx=pullback.end_idx, price=pullback.end_price,
                segment_index=b + 2,
                reason="一卖后次级别反抽未破一卖高点，二卖",
                strength=max(0.2, strength),
            ))
    return out


def _third_points(segments: Sequence[Segment],
                  centers: Sequence[Center], side: int) -> List[TradePoint]:
    """三买/三卖：离开中枢后的回抽不回中枢区间。"""
    out: List[TradePoint] = []
    for c in centers:
        k = c.seg_end + 1
        if k + 1 >= len(segments):
            continue
        leave = segments[k]
        pull = segments[k + 1]
        if leave.direction != side:
            continue
        if pull.direction == side:
            continue
        if side > 0:
            if pull.end_price <= c.zg:
                continue
            margin = pull.end_price - c.zg
            out.append(TradePoint(
                kind="3", side=1, idx=pull.end_idx, price=pull.end_price,
                center_index=c.index, segment_index=k + 1,
                reason=f"向上离开中枢后回抽未破 ZG({c.zg:.2f})，三买",
                strength=max(0.2, min(1.0, margin / max(c.height, 1e-9))),
            ))
        else:
            if pull.end_price >= c.zd:
                continue
            margin = c.zd - pull.end_price
            out.append(TradePoint(
                kind="3", side=-1, idx=pull.end_idx, price=pull.end_price,
                center_index=c.index, segment_index=k + 1,
                reason=f"向下离开中枢后反抽未破 ZD({c.zd:.2f})，三卖",
                strength=max(0.2, min(1.0, margin / max(c.height, 1e-9))),
            ))
    return out


def interval_nest(idx: int, seg_span: int,
                  refine_ratio: float = 0.618) -> dict:
    """区间套：把转折点定位到更小级别的分型上。

    缠师实战手法：大级别定方向 → 次级别找背驰 → 小级别定精确点位。
    这里给出的是一个"下钻指引"：在大级别转折点 idx 处，
    建议继续在 [idx - seg_span, idx + seg_span] 的窗口内，
    用比 refine_ratio 更小的次级别重新分解，直到窗口内只剩 1-3 根 K 线。
    """
    half = max(1, int(seg_span / 2))
    return {
        "anchor_idx": idx,
        "window": [max(0, idx - half), idx + half],
        "advice": (f"在窗口内以更小级别重新分解，目标是把窗口收敛到 1-3 根 K 线；"
                   f"refine_ratio={refine_ratio}"),
    }
