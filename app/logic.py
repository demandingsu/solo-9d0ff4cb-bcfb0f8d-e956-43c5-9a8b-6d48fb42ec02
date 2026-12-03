"""墨量推演、架位层重核对与配比判定。

纯函数模块：不依赖 Flask 和数据库，方便单元测试。
所有内部分量一律不取整（float），仅在展示时保留两位小数。

周转架规则：
- 桶可放在地面、上层或下层；移架本身也是一条按序入账的记录。
- 首次上架（上层/下层）须登记空桶重量（克），之后不可更改。
- 层重按该层各桶「空桶重 + 当前净墨量」合计；上层限重 10000 克，下层 20000 克。
- 移桶、加料、转倒或更正称量，每一步做完后都按入账时的架位与称量记录重放核对层重；
  超限即抛出 Conflict，指出哪层超了多少，整笔作废。
- 同层转倒只在桶间挪动墨量，该层总毛重不变，满载时只要墨量与桶容量允许仍可登记。
"""

EPS = 1e-9

GROUND = "ground"
UPPER = "upper"
LOWER = "lower"
RACKS = (UPPER, LOWER)
RACK_NAMES = {UPPER: "上层", LOWER: "下层", GROUND: "地面"}
RACK_LIMITS = {UPPER: 10000.0, LOWER: 20000.0}  # 上层 10 千克，下层 20 千克


class Conflict(Exception):
    """按原顺序核对时，某一步因墨量不足、超容量或架位超限重做不成。"""

    def __init__(self, seq, message):
        super().__init__(message)
        self.seq = seq  # 第一笔冲突的步号（从 1 开始，按登记顺序）
        self.message = message


def total(contents):
    return sum(contents.values())


def rack_weights(contents, positions, tares):
    """当前各架层的总毛重：层内每桶空桶重 + 净墨量。"""
    weights = {UPPER: 0.0, LOWER: 0.0}
    for bid, pos in positions.items():
        if pos in weights:
            weights[pos] += tares.get(bid, 0.0) + total(contents[bid])
    return weights


def _check_rack_limits(seq, contents, positions, tares, buckets):
    """每一步做完后核对两层限重；超限抛出 Conflict，指出层位与超出克数。"""
    weights = rack_weights(contents, positions, tares)
    for rack in RACKS:
        w = weights[rack]
        limit = RACK_LIMITS[rack]
        if w > limit + EPS:
            raise Conflict(seq, (
                f"第{seq}步做完后，{RACK_NAMES[rack]}总重将为 {w:.2f} 克，"
                f"超过该层限重 {limit:g} 克（超出 {w - limit:.2f} 克）"
            ))


def simulate_all(buckets, ops):
    """按登记顺序重放全部操作，返回墨量、架位、空桶重与层重的完整状态。

    buckets: {id: {"name": str, "capacity": float, "tare": float|None}}
    ops:     按登记顺序排列的 dict：
             加色浆 {"type": "add", "bucket_id": int, "color": str, "grams": float}
             转倒   {"type": "transfer", "src_id": int, "dst_id": int, "grams": float}
             移架   {"type": "move", "bucket_id": int, "rack": "upper"/"lower"/"ground",
                     "tare": float|None（仅首次上架带空桶重）}
    任一步做不成时抛出 Conflict，携带第一笔冲突的步号与原因。
    """
    contents = {bid: {} for bid in buckets}
    positions = {bid: GROUND for bid in buckets}
    tares = {bid: (buckets[bid].get("tare") or 0.0) for bid in buckets}
    for seq, op in enumerate(ops, start=1):
        grams = op["grams"]
        if op["type"] == "add":
            bid = op["bucket_id"]
            cur = total(contents[bid])
            cap = buckets[bid]["capacity"]
            new = cur + grams
            if new > cap + EPS:
                raise Conflict(seq, (
                    f"第{seq}步：向「{buckets[bid]['name']}」加入 {grams:g} 克"
                    f"「{op['color']}」色浆后将为 {new:.2f} 克，超过桶容量 {cap:g} 克"
                    f"（当时已有 {cur:.2f} 克，超出 {new - cap:.2f} 克）"
                ))
            contents[bid][op["color"]] = contents[bid].get(op["color"], 0.0) + grams
            _check_rack_limits(seq, contents, positions, tares, buckets)
        elif op["type"] == "transfer":
            sid, did = op["src_id"], op["dst_id"]
            stot = total(contents[sid])
            if grams > stot + EPS:
                raise Conflict(seq, (
                    f"第{seq}步：从「{buckets[sid]['name']}」转倒 {grams:g} 克，"
                    f"但桶内当时仅有 {stot:.2f} 克，墨量不足（差 {grams - stot:.2f} 克）"
                ))
            dtot = total(contents[did])
            dcap = buckets[did]["capacity"]
            if dtot + grams > dcap + EPS:
                raise Conflict(seq, (
                    f"第{seq}步：向「{buckets[did]['name']}」倒入 {grams:g} 克后将为 "
                    f"{dtot + grams:.2f} 克，超过桶容量 {dcap:g} 克"
                    f"（当时已有 {dtot:.2f} 克，超出 {dtot + grams - dcap:.2f} 克）"
                ))
            # 转倒按源桶当时的配比分出各色，分量不取整
            for color, amt in list(contents[sid].items()):
                moved = grams * amt / stot
                contents[did][color] = contents[did].get(color, 0.0) + moved
                left = amt - moved
                if left < EPS:
                    del contents[sid][color]
                else:
                    contents[sid][color] = left
            _check_rack_limits(seq, contents, positions, tares, buckets)
        else:  # move：移架
            bid = op["bucket_id"]
            target = op["rack"]
            if target not in RACK_NAMES:
                raise Conflict(seq, f"第{seq}步：「{buckets[bid]['name']}」的目标架位无效")
            if op.get("tare"):
                tares[bid] = float(op["tare"])
            positions[bid] = target
            if target in RACK_LIMITS and tares[bid] <= EPS:
                raise Conflict(seq, (
                    f"第{seq}步：「{buckets[bid]['name']}」首次上架"
                    f"（{RACK_NAMES[target]}）未登记空桶重量，无法核对层重"
                ))
            _check_rack_limits(seq, contents, positions, tares, buckets)
    return {
        "contents": contents,
        "positions": positions,
        "tares": tares,
        "weights": rack_weights(contents, positions, tares),
    }


def simulate(buckets, ops):
    """兼容旧调用：只返回每桶最终各色克数（内部同样做架位限重核对）。"""
    return simulate_all(buckets, ops)["contents"]


def judge_bucket(bucket_contents, recipe, tol):
    """判定一桶是否合格，返回 (qualified, reason)。

    qualified: True 合格 / False 不合格 / None 未设置配方无法判定。
    tol 单位为百分点。
    """
    if not recipe:
        return None, "未设置配方"
    t = total(bucket_contents)
    if t <= EPS:
        return False, "空桶，无上机墨"
    for color, target in recipe.items():
        actual = bucket_contents.get(color, 0.0) / t * 100.0
        if abs(actual - target) > tol + 1e-9:
            return False, (f"「{color}」实际 {actual:.2f}%，目标 {target:g}%，"
                           f"超出允差 ±{tol:g} 个百分点")
    for color, amt in bucket_contents.items():
        if color not in recipe and amt / t * 100.0 > tol + 1e-9:
            return False, (f"「{color}」实际 {amt / t * 100.0:.2f}%，"
                           f"不在配方内，超出允差 ±{tol:g} 个百分点")
    return True, "合格"


def bucket_rows(bucket_contents, recipe, tol):
    """每桶各色的展示行：实际克数、实际百分比、目标百分比、该色是否达标。"""
    t = total(bucket_contents)
    if t <= EPS:
        return []
    rows = []
    for color in sorted(set(recipe) | set(bucket_contents)):
        grams = bucket_contents.get(color, 0.0)
        actual = grams / t * 100.0
        target = recipe.get(color)
        if target is None:
            ok = actual <= tol + 1e-9
        else:
            ok = abs(actual - target) <= tol + 1e-9
        rows.append({"color": color, "grams": grams, "actual": actual,
                     "target": target, "ok": ok})
    return rows


def describe(op, buckets):
    """操作记录的文字描述。"""
    if op["type"] == "add":
        return (f"向「{buckets[op['bucket_id']]['name']}」"
                f"加入「{op['color']}」色浆 {op['grams']:g} 克")
    if op["type"] == "move":
        name = buckets[op["bucket_id"]]["name"]
        target_name = "移回地面" if op["rack"] == GROUND else f"移至{RACK_NAMES[op['rack']]}"
        text = f"将「{name}」{target_name}"
        if op.get("tare"):
            text += f"（首次上架，登记空桶重 {op['tare']:g} 克）"
        return text
    return (f"从「{buckets[op['src_id']]['name']}」转倒 {op['grams']:g} 克"
            f"到「{buckets[op['dst_id']]['name']}」")
