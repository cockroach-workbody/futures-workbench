"""缠论中枢层：由线段序列构造走势中枢，并判定走势类型。

纯标准库实现。
"""

from dataclasses import dataclass, field
from typing import List, Optional, Sequence

from chan_core import Segment


# --------------------------------------------------------------------------
# 中枢数据结构
# --------------------------------------------------------------------------

@dataclass
class Center:
    """走势中枢。

    缠师原文定义：某级别走势类型中，被至少三个连续次级别走势类型所重叠的部分。
    区间记为 [ZD, ZG]；以中枢中所有波动的极值记 DD（最低）与 GG（最高）。

    state 描述中枢相对初始状态的三种演化：
      'extend'   —— 延伸：后续次级别走势反复回到 [ZD, ZG] 内。
      'expand'   —— 扩展：新生出的次级别波动区间与原中枢有重叠，原中枢升级。
      'reborn'   —— 新生：次级别走势离开中枢后不再回到中枢区间，形成新中枢。
    """
    index: int              # 第几个中枢
    seg_start: int          # 构成中枢的首个线段下标（闭区间）
    seg_end: int            # 构成中枢的末个线段下标（闭区间）
    zd: float               # 中枢下沿
    zg: float               # 中枢上沿
    dd: float               # 中枢期间最低点
    gg: float               # 中枢期间最高点
    direction: int          # 中枢震荡方向：1=向上，-1=向下
    start_idx: int          # 起始 K 线索引
    end_idx: int            # 结束 K 线索引（会随延伸更新）
    extend_count: int = 1   # 参与中枢的线段数（>=3）
    state: str = "extend"

    @property
    def height(self):
        return self.zg - self.zd

    def contains(self, price: float) -> bool:
        return self.zd <= price <= self.zg

    def overlaps(self, price: float) -> bool:
        return self.zd < price < self.zg

    def to_dict(self):
        return {
            "index": self.index,
            "seg_span": [self.seg_start, self.seg_end],
            "zd": round(self.zd, 4),
            "zg": round(self.zg, 4),
            "dd": round(self.dd, 4),
            "gg": round(self.gg, 4),
            "dir": self.direction,
            "start_idx": self.start_idx,
            "end_idx": self.end_idx,
            "segments": self.extend_count,
            "state": self.state,
        }


@dataclass
class Divergence:
    """背驰 / 盘整背驰记录。"""
    kind: str          # 'trend'（趋势背驰） | 'consolidation'（盘整背驰）
    direction: int     # 1=顶背驰（上涨衰竭）, -1=底背驰（下跌衰竭）
    seg_a: int         # 比较基准段（进入段）线段下标
    seg_b: int         # 当前段（离开段）线段下标
    idx_a: int
    idx_b: int
    price_a: float
    price_b: float
    power_a: float
    power_b: float
    ratio: float       # power_b / power_a
    metric: str        # 力度度量方式：'macd_area' | 'range' | 'macd_diff'

    def to_dict(self):
        return {
            "kind": self.kind,
            "dir": self.direction,
            "seg": [self.seg_a, self.seg_b],
            "idx": [self.idx_a, self.idx_b],
            "price": [round(self.price_a, 4), round(self.price_b, 4)],
            "power": [round(self.power_a, 4), round(self.power_b, 4)],
            "ratio": round(self.ratio, 4),
            "metric": self.metric,
        }


# --------------------------------------------------------------------------
# 中枢构造
# --------------------------------------------------------------------------

def build_centers(segments: Sequence[Segment], min_overlap: float = 0.0) -> List[Center]:
    """由线段序列逐段扫描构造中枢。

    算法（对应缠师原文"某级别走势类型中，被至少三个连续次级别走势类型所重叠的部分"）：
      1. 取连续三段 S[i], S[i+1], S[i+2] 求重叠区间：
         ZG = min(三段最高点)，ZD = max(三段最低点)。
         若 ZG - ZD <= min_overlap 则不成立，继续后移。
      2. 中枢方向由中间那一段 S[i+1] 决定 —— 它代表进入中枢的次级别走势方向。
      3. 延伸：后续段若与 [ZD, ZG] 有重叠则纳入中枢。
         中枢区间 [ZD, ZG] 由前三段确定后不再变动（缠师原文如此），
         但 DD/GG 随延伸更新，反映中枢期间的实际波动极值。
      4. 离开段：首个低点 < ZD（向上中枢）或高点 > ZG（向下中枢）的段，
         该段即离开段，中枢在此结束。

    扫描策略说明：
      中枢之间共享一个"离开段"，故下一中枢从 seg_end + 2 起算
      （seg_end+1 为离开段，不参与下一中枢的构成）。
      这保证中枢在时间轴上互不重叠，是缠论中枢不可嵌套于同级别的体现。
    """
    centers: List[Center] = []
    n = len(segments)
    i = 0

    while i + 2 < n:
        s1, s2, s3 = segments[i], segments[i + 1], segments[i + 2]
        zg = min(s1.high, s2.high, s3.high)
        zd = max(s1.low, s2.low, s3.low)
        if zg - zd <= min_overlap:
            i += 1
            continue

        direction = s2.direction
        dd = min(s1.low, s2.low, s3.low)
        gg = max(s1.high, s2.high, s3.high)

        # 延伸：与中枢区间有重叠的段纳入
        seg_end = i + 2
        cnt = 3
        k = i + 3
        while k < n:
            s = segments[k]
            if s.low <= zg and s.high >= zd:
                dd = min(dd, s.low)
                gg = max(gg, s.high)
                seg_end, cnt = k, cnt + 1
                k += 1
            else:
                break

        centers.append(Center(
            index=len(centers),
            seg_start=i,
            seg_end=seg_end,
            zd=zd, zg=zg, dd=dd, gg=gg,
            direction=direction,
            start_idx=segments[i].start_idx,
            end_idx=segments[seg_end].end_idx,
            extend_count=cnt,
        ))

        # 离开段 segments[seg_end+1] 若存在则保留给中枢间连接，
        # 下一中枢从 seg_end + 2 起算，避免同级别中枢嵌套。
        i = seg_end + 2 if seg_end + 1 < n else n

    return centers


def classify_trend(centers: Sequence[Center], segments: Sequence[Segment]) -> str:
    """判定整体走势类型。

    缠师原文：
      盘整 —— 某完成的走势类型只包含一个走势中枢。
      趋势 —— 至少包含两个依次同向的走势中枢。
    原文中心定理二：前后同级别两个中枢，后 GG < 前 DD 等价于下跌及其延续；
    后 DD > 前 GG 等价于上涨及其延续；区间有交叉则升级为更高级别中枢。
    """
    if not centers:
        return "undefined"
    if len(centers) == 1:
        return "consolidation"

    ups = downs = expands = 0
    for a, b in zip(centers, centers[1:]):
        if b.gg < a.dd:
            downs += 1
        elif b.dd > a.gg:
            ups += 1
        else:
            expands += 1

    if expands:
        return "expanded_consolidation"
    if downs >= 2:
        return "downtrend"
    if ups >= 2:
        return "uptrend"
    return "consolidation"


def center_state(center: Center, next_center: Optional[Center]) -> str:
    """判定中枢相对演化为延伸 / 扩展 / 新生。

    判别式（社区通用整理，与缠师原文一致）：
      后 GG < 前 DD 或 后 DD > 前 GG —— 区间不触碰 → 新生（趋势成立）
      区间有交集                       —— 扩展（原中枢升级为更高级别中枢）
      未产生第二个中枢，一直在原框内    —— 延伸
    """
    if next_center is None:
        return "extend"
    a, b = center, next_center
    if b.gg < a.dd or b.dd > a.gg:
        return "reborn"
    return "expand"


# --------------------------------------------------------------------------
# 背驰判定
# --------------------------------------------------------------------------

def find_divergences(segments: Sequence[Segment],
                     centers: Sequence[Center],
                     macd: Optional[dict] = None) -> List[Divergence]:
    """寻找趋势背驰与盘整背驰。

    力度度量优先级（缠师原文：力度是长度与速度的结合，通常可用长度代替；
    MACD 黄白线与红绿柱面积是常用代理）：
      1. macd_area —— MACD 柱在该段区间内的绝对值面积（最常用）
      2. macd_diff —— DIF 极值（黄白线不创新低/新高时的辅助判据）
      3. range     —— 价格振幅（MACD 不可用时的退化度量）

    背驰成立条件（缠师原文：背驰需在创新高/新低的前提下比较）：
      底背驰：离开段创新低，且力度弱于进入中枢的进入段。
      顶背驰：离开段创新高，且力度弱于进入中枢的进入段。

    趋势背驰 vs 盘整背驰（缠师原文区分）：
      趋势背驰 —— 存在第二个同向中枢，进入段与离开段分属两个中枢的连接段。
      盘整背驰 —— 只有当前这一个中枢，进入段与离开段都围绕同一中枢，
                   对应原文所说"线段类的盘整背驰"。
    """
    if not centers or len(segments) < 3:
        return []

    out: List[Divergence] = []

    for ci, c in enumerate(centers):
        b = c.seg_end + 1                      # 离开段
        if b >= len(segments):
            continue
        a = c.seg_start - 1                    # 进入段（中枢之前的连接段）
        if a < 0:
            continue

        seg_b, seg_a = segments[b], segments[a]

        # 趋势背驰需存在下一个同向中枢（两个依次同向中枢才构成趋势）
        next_c = centers[ci + 1] if ci + 1 < len(centers) else None
        is_trend = next_c is not None and next_c.direction == c.direction

        for direction in (1, -1):
            if seg_b.direction != direction:
                continue
            # 创新高/新低检验（缠师原文：背驰必须是创新高或新低）
            if direction > 0:
                if seg_b.high <= seg_a.high:
                    continue
                extreme = seg_b.high
            else:
                if seg_b.low >= seg_a.low:
                    continue
                extreme = seg_b.low

            pa, ma = _power(segments, a, direction, macd)
            pb, mb = _power(segments, b, direction, macd)
            if pa <= 0:
                continue
            ratio = pb / pa
            if ratio >= 1.0:
                continue

            out.append(Divergence(
                kind="trend" if is_trend else "consolidation",
                direction=direction,
                seg_a=a, seg_b=b,
                idx_a=seg_a.start_idx, idx_b=seg_b.end_idx,
                price_a=(seg_a.high if direction > 0 else seg_a.low),
                price_b=extreme,
                power_a=pa, power_b=pb,
                ratio=ratio, metric=mb,
            ))
            break   # 同一离开段同一方向只记一次

    return out


def _power(segments: Sequence[Segment], i: int, direction: int,
           macd: Optional[dict]):
    """返回 (力度值, 度量名)。"""
    seg = segments[i]
    if macd and all(k in macd for k in ("hist", "dif")):
        hist, dif = macd["hist"], macd["dif"]
        lo, hi = _abs_bounds(seg)
        area = sum(abs(hist[k]) for k in range(lo, min(hi + 1, len(hist))))
        if area > 0:
            return area, "macd_area"
        # 面积退化时改用 DIF 极值
        seg_dif = dif[lo:min(hi + 1, len(dif))]
        if seg_dif:
            ext = max(seg_dif) if direction > 0 else -min(seg_dif)
            if ext > 0:
                return ext, "macd_diff"
    return max(seg.amplitude, 1e-9), "range"


def _abs_bounds(obj) -> tuple:
    return int(obj.start_idx), int(obj.end_idx)
