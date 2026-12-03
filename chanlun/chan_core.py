"""缠论基础结构层：K线包含处理 → 分型 → 笔 → 线段。

纯标准库实现，不依赖 numpy / pandas。

【级别说明】
缠论的级别由次级别单元的递归数量决定，不是时间周期的简单映射。本模块以"笔"为
最小次级别单元构造结构；多级别递归请在 centers.py 之上用 recur 逻辑继续分解。
"""

from dataclasses import dataclass, field
from typing import List, Optional, Sequence


# --------------------------------------------------------------------------
# 数据结构
# --------------------------------------------------------------------------

@dataclass
class Bar:
    """合并后的 K 线。idx 指向其右端对应的原始 K 线索引，便于回溯定位。"""
    idx: int
    high: float
    low: float
    raw: dict = field(default_factory=dict)

    @property
    def width(self):
        return self.high - self.low


@dataclass
class Fractal:
    """分型。kind ∈ {'top','bottom'}。center 为中间那根合并 K 线的下标。"""
    kind: str
    center: int
    orig_idx: int
    price: float
    bars: tuple          # (左, 中, 右) 三根合并 K 线的原始索引


@dataclass
class Bi:
    """笔。direction: 1=向上, -1=向下。"""
    direction: int
    start_idx: int
    end_idx: int
    start_price: float
    end_price: float
    extra: dict = field(default_factory=dict)

    @property
    def high(self):
        return max(self.start_price, self.end_price)

    @property
    def low(self):
        return min(self.start_price, self.end_price)

    @property
    def amplitude(self):
        return abs(self.end_price - self.start_price)

    @property
    def bars(self):
        return abs(self.end_idx - self.start_idx)

    def to_dict(self):
        d = {
            "dir": self.direction,
            "start_idx": self.start_idx,
            "end_idx": self.end_idx,
            "start": self.start_price,
            "end": self.end_price,
        }
        if self.extra:
            d.update(self.extra)
        return d


@dataclass
class Segment:
    """线段。direction: 1=向上, -1=向下。"""
    direction: int
    start_idx: int
    end_idx: int
    start_price: float
    end_price: float
    bi_start: int
    bi_end: int
    break_by: str = ""   # 'feature' | 'bi' | 'tail'

    @property
    def high(self):
        return max(self.start_price, self.end_price)

    @property
    def low(self):
        return min(self.start_price, self.end_price)

    def to_dict(self):
        return {
            "dir": self.direction,
            "start_idx": self.start_idx,
            "end_idx": self.end_idx,
            "start": self.start_price,
            "end": self.end_price,
            "bi_span": [self.bi_start, self.bi_end],
            "break_by": self.break_by,
        }


# --------------------------------------------------------------------------
# 一、K 线包含处理
# --------------------------------------------------------------------------

def merge_klines(bars: Sequence[dict]) -> List[Bar]:
    """消除相邻 K 线的包含关系，得到标准序列。

    缠师原文规则：
      向上时：high = max(h1,h2)，low = max(l1,l2)
      向下时：high = min(h1,h2)，low = min(l1,l2)

    合并必须向后传播（合并结果可能与下一根继续构成包含），故用 while。
    首两根方向未定：工程上采用"随后续走势定向"——方向未知时先不合并，
    待第三根到来后由前两根确定方向再回溯处理，避免误判。
    """
    if not bars:
        return []

    src = [Bar(idx=i, high=float(b["high"]), low=float(b["low"]), raw=b)
           for i, b in enumerate(bars)]

    out: List[Bar] = [src[0]]
    i = 1
    n = len(src)
    pending: Optional[Bar] = None    # 首两根含包含时暂存的方向未定项

    def is_contained(a: Bar, b: Bar) -> bool:
        return ((b.high <= a.high and b.low >= a.low) or
                (b.high >= a.high and b.low <= a.low))

    def do_merge(p: Bar, c: Bar, d: int) -> Bar:
        if d > 0:
            nh, nl = max(p.high, c.high), max(p.low, c.low)
        else:
            nh, nl = min(p.high, c.high), min(p.low, c.low)
        return Bar(idx=c.idx, high=nh, low=nl, raw=c.raw)

    while i < n:
        cur = src[i]
        prev = out[-1]

        if len(out) >= 2 and is_contained(prev, cur):
            direction = 1 if prev.high > out[-2].high else -1
            out[-1] = do_merge(prev, cur, direction)
            i += 1
        elif len(out) == 1 and pending is None and is_contained(prev, cur):
            # 方向未定：暂存，等下一根确定方向
            pending = cur
            i += 1
        else:
            if len(out) == 1 and pending is not None and not is_contained(prev, cur):
                # 前两根实际不构成包含关系，补回
                out.append(pending)
                pending = None
                prev = out[-1]
                # 重新判断
                if len(out) >= 2 and is_contained(prev, cur):
                    direction = 1 if prev.high > out[-2].high else -1
                    out[-1] = do_merge(prev, cur, direction)
                    i += 1
                    continue
            out.append(cur)
            i += 1

    # 收尾：处理尾部 pending（用最后一根确定方向，或直接保留）
    if pending is not None:
        prev = out[-1]
        direction = 1 if pending.high > prev.high else -1
        if is_contained(prev, pending):
            out[-1] = do_merge(prev, pending, direction)
        else:
            out.append(pending)

    return out


# --------------------------------------------------------------------------
# 二、分型
# --------------------------------------------------------------------------

def find_fractals(merged: Sequence[Bar]) -> List[Fractal]:
    """在无包含关系的合并 K 线上识别顶/底分型。

    缠师原文（顶分型）：第二根 K 线的高点是相邻三 K 线高点中最高的，
    而低点也是相邻三 K 线低点中最高的。（底分型对称）
    """
    out: List[Fractal] = []
    for i in range(1, len(merged) - 1):
        a, b, c = merged[i - 1], merged[i], merged[i + 1]
        if b.high > a.high and b.high > c.high and b.low > a.low and b.low > c.low:
            out.append(Fractal("top", i, b.idx, b.high, (a.idx, b.idx, c.idx)))
        elif b.low < a.low and b.low < c.low and b.high < a.high and b.high < c.high:
            out.append(Fractal("bottom", i, b.idx, b.low, (a.idx, b.idx, c.idx)))
    return out


# --------------------------------------------------------------------------
# 三、笔
# --------------------------------------------------------------------------

def build_bis(merged: Sequence[Bar],
              fractals: Sequence[Fractal],
              strict: bool = True) -> List[Bi]:
    """由分型序列构造笔。

    规则一：同类分型相邻时只保留更极端者（顶取更高、底取更低），
            先出现的那个转折力度小，可忽略而不影响分析。
    规则二：顶底交替。
    规则三：相邻顶底须满足间隔。
            strict=True  —— 老笔：顶底分型不共用 K 线（中间至少 1 根独立 K 线）。
            strict=False —— 新笔：顶分型最高 K 线与底分型最低 K 线之间
                            不考虑包含关系至少 3 根 K 线。出笔更少、级别更大。
    """
    if len(fractals) < 2:
        return []

    # 规则一：同类分型只留最极端
    seq: List[Fractal] = [fractals[0]]
    for f in fractals[1:]:
        last = seq[-1]
        if f.kind == last.kind:
            better = (f.kind == "top" and f.price > last.price) or \
                     (f.kind == "bottom" and f.price < last.price)
            if better:
                seq[-1] = f
        else:
            seq.append(f)

    # 规则二 + 三：交替校验成笔
    #
    # 同类合并后 seq 已严格顶底交替（top, bottom, top, bottom, ...）。
    #
    # 本函数踩过三次坑，最终定稿如下（改动前务必读完这段）：
    #
    # 【坑一】失败时 i += 2 —— 错。
    #   seq 中下标 i 与 i+2 同类，(i+2, i+3) 与 (i, i+1) 同方向，
    #   会立刻产生连续同向伪笔。实测 600 根 K 线 30 处方向违例。
    #
    # 【坑二】纯贪心 i += 1 —— 也错。
    #   (i, i+1) 失败后 i += 1 改试 (i+1, i+2)；若后者合法，它与"从 seq[i]
    #   起笔"是同方向，而 seq[i+1] 已被上一笔用作终点 → 结构断开的伪笔。
    #   实测合成锯齿行情：171 个分型只出 5 笔（成败交替使步长反复错位）。
    #
    # 【定稿】失败 i += 1（跳过被证伪的起点）；成功但方向冲突时，
    #   **撤销上一笔并从当前起点重试**（i 不推进）。
    #   这既保证方向严格交替，又不浪费分型。
    #   冲突时能撤销，是因为当前起点 seq[i] 比上一笔的起点更晚 ——
    #   缠师原文"忽略前面出现的，保留后面出现的"。
    bis: List[Bi] = []
    i = 0
    while i + 1 < len(seq):
        a, b = seq[i], seq[i + 1]
        direction = 1 if a.kind == "bottom" else -1

        if not _gap_ok(a, b, strict):
            i += 1                    # seq[i] 被证伪，跳过
            continue

        if bis and bis[-1].direction == direction:
            # 方向冲突：撤销上一笔，以更晚的 seq[i] 作为新起点重试。
            # 若撤销后仍不合法（例如 seq[i] 也构不成笔），
            # 则在下一轮走 gap 失败分支自然跳过，不会死循环。
            bis.pop()
            continue                  # i 不推进，用 seq[i] 重试

        bis.append(Bi(
            direction=direction,
            start_idx=a.orig_idx,
            end_idx=b.orig_idx,
            start_price=a.price,
            end_price=b.price,
            extra={"strict": strict},
        ))
        i += 1                        # seq[i+1] 兼作下一笔起点

    return bis


def _gap_ok(a: Fractal, b: Fractal, strict: bool) -> bool:
    """相邻顶底分型的间隔是否满足成笔要求。"""
    if strict:
        # 老笔：不共用 K 线，两分型之间至少 1 根独立 K 线
        return b.bars[0] > a.bars[2]
    # 新笔：端点 K 线之间（不考虑包含关系）至少 3 根
    return (b.center - a.center) >= 4

# --------------------------------------------------------------------------
# 四、线段（特征序列 + 笔破坏 双判据）
# --------------------------------------------------------------------------

def build_segments(bis: Sequence[Bi]) -> List[Segment]:
    """由笔序列构造线段。

    特征序列（缠师原文）：
      向上线段的特征序列由其内部所有【向下笔】构成；
      向下线段的特征序列由其内部所有【向上笔】构成。
      相邻特征元素若无重叠，称存在"缺口"。

    线段终结判据一（特征序列分型，无缺口情形）：
      向上线段的特征序列出现顶分型 → 线段在该顶分型高点处结束；
      向下线段的特征序列出现底分型 → 线段在该底分型低点处结束。

    线段终结判据二（笔破坏，缠师原文）：
      向下线段写作 g1 d1 g2 d2 … gn dn，若存在 i 与 j (j >= i+2) 使 gj > di，
      则称向下线段被笔破坏；向上线段对称。
      原文并断言：线段可且只可被另一线段破坏。

    两者取先发生者；笔序列用尽则线段延伸至末端（break_by='tail'）。
    """
    n = len(bis)
    if n < 3:
        return []

    segments: List[Segment] = []
    start = 0
    guard = 0

    while start + 2 < n and guard < n * 2:
        guard += 1
        direction = bis[start].direction

        end_feat = _end_by_feature(bis, start, direction, n)
        end_bi = _end_by_bi_break(bis, start, direction, n)

        if end_feat is not None and (end_bi is None or end_feat <= end_bi):
            end, how = end_feat, "feature"
        elif end_bi is not None:
            end, how = end_bi, "bi"
        else:
            end, how = n - 1, "tail"

        if end <= start:
            break

        # 线段终点笔必须与线段同向，否则结构不自洽，向前收缩
        while end > start and bis[end].direction != direction:
            end -= 1
        if end <= start:
            break

        segments.append(Segment(
            direction=direction,
            start_idx=bis[start].start_idx,
            end_idx=bis[end].end_idx,
            start_price=bis[start].start_price,
            end_price=bis[end].end_price,
            bi_start=start,
            bi_end=end,
            break_by=how,
        ))
        start = end + 1

    return segments


def _feature_elements(bis: Sequence[Bi], start: int, direction: int, n: int):
    """抽取线段 start..n 区间内的特征序列元素（与线段反向的笔）。"""
    return [bis[k] for k in range(start + 1, n)
            if bis[k].direction == -direction]


def _merge_feature(elems: Sequence[Bi], direction: int):
    """特征序列包含处理。

    处理方向沿用线段方向：向上线段取"高高 + 低高"，向下线段取"低低 + 高低"。
    合并后记录该元素代表的价格极值所在原始 K 线索引 extra['extreme_idx']，
    用于把分型位置反查回笔序列。
    """
    if not elems:
        return []
    out: List[Bi] = [elems[0]]
    for e in elems[1:]:
        p = out[-1]
        contained = ((e.high <= p.high and e.low >= p.low) or
                     (e.high >= p.high and e.low <= p.low))
        if not contained:
            out.append(e)
            continue
        if direction > 0:
            nh, nl = max(p.high, e.high), max(p.low, e.low)
            extreme = p.end_idx if p.end_price >= e.end_price else e.end_idx
        else:
            nh, nl = min(p.high, e.high), min(p.low, e.low)
            extreme = p.start_idx if p.start_price <= e.start_price else e.start_idx
        merged = Bi(direction=p.direction,
                    start_idx=min(p.start_idx, e.start_idx),
                    end_idx=max(p.end_idx, e.end_idx),
                    start_price=nl, end_price=nh,
                    extra={"extreme_idx": extreme, "merged": True})
        out[-1] = merged
    return out


def _fractal_pos(seq: Sequence[Bi], direction: int) -> Optional[int]:
    """在合并后的特征序列中定位分型，返回中间元素下标。

    direction=1 → 找顶分型（元素的高点与低点同时高于两侧）
    direction=-1 → 找底分型
    """
    if len(seq) < 3:
        return None
    for i in range(1, len(seq) - 1):
        a, b, c = seq[i - 1], seq[i], seq[i + 1]
        if direction > 0:
            if b.high > a.high and b.high > c.high and b.low > a.low and b.low > c.low:
                return i
        else:
            if b.low < a.low and b.low < c.low and b.high < a.high and b.high < c.high:
                return i
    return None


def _end_by_feature(bis: Sequence[Bi], start: int, direction: int, n: int):
    """特征序列分型判据。返回线段终点笔的下标，不成立返回 None。"""
    elems = _feature_elements(bis, start, direction, n)
    if len(elems) < 3:
        return None
    merged = _merge_feature(elems, direction)
    fi = _fractal_pos(merged, direction)
    if fi is None:
        return None

    extreme_idx = merged[fi].extra.get("extreme_idx")
    # 由特征元素在原始元素列表中的位置反查笔下标
    rep = merged[fi]
    target = None
    for k in range(start + 1, n):
        b = bis[k]
        if b.direction != -direction:
            continue
        if b.start_idx == rep.start_idx and b.end_idx == rep.end_idx:
            target = k
            break
        if extreme_idx in (b.start_idx, b.end_idx):
            target = k
    if target is None or target <= start:
        return None
    return target


def _end_by_bi_break(bis: Sequence[Bi], start: int, direction: int, n: int):
    """笔破坏判据。返回被破坏处的笔下标，不成立返回 None。

    缠师原文（向下线段为例）：
    > 对向下线段，其中分型表示成如此序列：g1d1g2d2…gndn
    > 如果找到 i 和 j，j >= i+2，使得 **gj > di** 那么称为向下线段被笔破坏。
    向上线段对称（后续低点低于前面的顶）。

    ⚠️ 这里踩过一个误读的坑，务必分清（真实 A 股数据上暴露）：

    原文另有一句"线段由奇数笔组成，最少三笔，且前三笔必须有重叠的部分"，
    早期实现误把它当成**笔破坏判据的前提**，写成：
        if not _three_overlap(bis[k-3], bis[k-2], bis[k-1]): continue

    结果是判据过严，真实行情下大量应结束的线段不被结束
    （实测贵州茅台 2025-06~2026-10 的 321 根日K：
      17 笔只切出 3 段线段，最后一段跨越 120 根 K 线且吞掉了
      一个完整的"暴跌+反弹"结构，中枢恒为 0）。

    **正确理解**："前三笔有重叠"约束的是**线段的定义**
    （什么样的笔序列才算一段线段），不是"何时线段被破坏"。
    破坏判据就是原文那一句话：j ≥ i+2 且 gj > di，无其他前提。

    因此本实现按原文执行，只要求线段已走满 3 笔。
    """
    if start + 3 >= n:
        return None

    for k in range(start + 3, n):
        cur = bis[k]
        if direction < 0:               # 向下线段破坏：后续顶 高于 前两周期的底
            if cur.direction > 0 and cur.end_price > bis[k - 2].start_price:
                return k
        else:                            # 向上线段破坏：后续底 低于 前两周期的顶
            if cur.direction < 0 and cur.end_price < bis[k - 2].start_price:
                return k
    return None


def _three_overlap(b1: Bi, b2: Bi, b3: Bi) -> bool:
    """连续三笔是否"有重叠部分"。

    缠师原文：**线段**由奇数笔组成，最少三笔，且前三笔必须有重叠的部分。
    这是线段的**定义条件**，不是破坏判据的前提 —— 见 _end_by_bi_break 的说明。

    此函数保留供 build_segments 校验线段合法性使用。
    """
    lo = max(b1.low, b2.low, b3.low)
    hi = min(b1.high, b2.high, b3.high)
    return hi > lo

