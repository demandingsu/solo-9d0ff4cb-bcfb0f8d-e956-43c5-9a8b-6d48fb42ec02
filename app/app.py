"""丝印工坊墨桶配比核对 —— Flask 网页应用。

功能：
- 登记每桶容量（克）与目标配比（上机配方，各色百分比合计 100%）。
- 按整克登记加色浆、桶间转倒；转倒按源桶当时配比分出各色，分量不取整。
- 周转架：桶可移至上层/下层或移回地面；首次上架登记空桶重量（克）。
  上层限重 10 千克、下层 20 千克，层重按各桶空桶重加净墨合计；
  移桶、加料、转倒或更正称量，每步做完都按入账时的架位与称量记录重放核对层重。
- 更正旧记录克数时，按原顺序用实称克数从头核对全部记录；
  若某一步因墨量不足、超容量或架位超重做不成，拒绝更正并指出第一笔冲突，原记录照旧。
- 逐桶显示当前配比与合格结论；更正成功时标出由合格变为不合格、须撤下的桶。
- 写操作在 BEGIN IMMEDIATE 事务内重读最新状态并核对，两台终端同时操作也不会超限。
"""

import os
import sqlite3
import threading
from contextlib import contextmanager

from flask import Flask, flash, redirect, render_template, request, url_for

import logic

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_TOL = 0.5  # 合格允差默认值，单位：百分点

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "printshop-dev-secret")


def db_path():
    # 动态读取，便于测试切换库；正常运行时环境变量恒定
    return os.environ.get("DB_PATH", os.path.join(BASE_DIR, "printshop.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS buckets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    capacity REAL NOT NULL,
    tare REAL,
    must_pull INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS recipe (
    color TEXT PRIMARY KEY,
    percent REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ops (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL CHECK (type IN ('add', 'transfer', 'move')),
    bucket_id INTEGER,
    color TEXT,
    src_id INTEGER,
    dst_id INTEGER,
    grams REAL NOT NULL,
    rack TEXT,
    tare REAL
);
"""


def init_db():
    path = db_path()
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    # 老库轻量迁移：补齐新列
    bucket_cols = {r[1] for r in conn.execute("PRAGMA table_info(buckets)")}
    if "tare" not in bucket_cols:
        conn.execute("ALTER TABLE buckets ADD COLUMN tare REAL")
    ops_cols = {r[1] for r in conn.execute("PRAGMA table_info(ops)")}
    if "rack" not in ops_cols:
        conn.execute("ALTER TABLE ops ADD COLUMN rack TEXT")
    if "tare" not in ops_cols:
        conn.execute("ALTER TABLE ops ADD COLUMN tare REAL")
    # 老库 ops 的 CHECK 约束只允许 add/transfer，需重建以放行 move（数据原样保留）
    ddl = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='ops'").fetchone()[0]
    if ddl and "'move'" not in ddl:
        conn.executescript("""
        CREATE TABLE ops_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT NOT NULL CHECK (type IN ('add', 'transfer', 'move')),
            bucket_id INTEGER,
            color TEXT,
            src_id INTEGER,
            dst_id INTEGER,
            grams REAL NOT NULL,
            rack TEXT,
            tare REAL
        );
        INSERT INTO ops_new (id, type, bucket_id, color, src_id, dst_id, grams, rack, tare)
            SELECT id, type, bucket_id, color, src_id, dst_id, grams, rack, tare FROM ops;
        DROP TABLE ops;
        ALTER TABLE ops_new RENAME TO ops;
        """)
    conn.commit()
    conn.close()


# 线程本地连接：Flask 的应用上下文对象在本环境的多线程/测试客户端下会被复用，
# 用 threading.local 保证每个线程（每台终端的请求处理）持有独立连接，事务互不串扰。
_local = threading.local()


def get_db():
    # 每线程按当前 DB_PATH 惰性建连（测试可能切换库路径；正常运行时路径恒定）
    path = db_path()
    conn = getattr(_local, "db", None)
    if conn is None or getattr(_local, "db_path", None) != path:
        if conn is not None:
            conn.close()
        conn = sqlite3.connect(path, timeout=15.0, isolation_level=None)
        # isolation_level=None：关闭 Python sqlite3 的隐式事务，
        # 事务边界完全由 write_tx 的 BEGIN IMMEDIATE/COMMIT 控制
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA journal_mode=WAL")
        _local.db = conn
        _local.db_path = path
    return conn


@app.teardown_appcontext
def close_db(_exc):
    # 请求结束归还连接：线程本地连接随线程池复用，这里关闭以保证下一个请求从干净状态开始
    conn = getattr(_local, "db", None)
    if conn is not None:
        conn.close()
        _local.db = None
        _local.db_path = None


@app.errorhandler(sqlite3.OperationalError)
def handle_db_busy(_exc):
    # 并发写抢锁且等待超时（busy_timeout 内仍未拿到锁）时兜底，整笔未写入
    flash("登记未保存：数据库正被另一台终端占用，请稍后重试。", "error")
    return redirect(url_for("index"))


@contextmanager
def write_tx(db):
    """立即拿写锁：事务内读到的是最新已提交状态，写请求被串行化。

    业务校验抛出的 logic.Conflict 属于正常拒绝：回滚但不重抛，
    让路由里已写好的 flash + 重定向正常返回；其它异常才回滚并继续上抛。
    """
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception as exc:
        db.rollback()
        if not isinstance(exc, logic.Conflict):
            raise
    else:
        db.commit()


def load_state(db):
    buckets = {}
    for r in db.execute("SELECT * FROM buckets ORDER BY id"):
        buckets[r["id"]] = {"id": r["id"], "name": r["name"],
                            "capacity": r["capacity"], "must_pull": r["must_pull"],
                            "tare": r["tare"]}
    ops = [dict(r) for r in db.execute("SELECT * FROM ops ORDER BY id")]
    recipe = {r["color"]: r["percent"]
              for r in db.execute("SELECT * FROM recipe ORDER BY color")}
    row = db.execute("SELECT value FROM settings WHERE key='tol'").fetchone()
    tol = float(row["value"]) if row else DEFAULT_TOL
    return buckets, ops, recipe, tol


def parse_whole_grams(raw):
    """按整克登记：合法返回 float 克数，非法返回 None。"""
    try:
        v = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if v < 1 or abs(v - round(v)) > 1e-9:
        return None
    return float(round(v))


def parse_positive_grams(raw):
    """空桶重量等正数称量：合法返回 float，非法返回 None。"""
    try:
        v = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


@app.route("/")
def index():
    db = get_db()
    buckets, ops, recipe, tol = load_state(db)
    error = None
    try:
        state = logic.simulate_all(buckets, ops)
    except logic.Conflict as c:  # 正常流程不会发生，兜底展示
        state = {
            "contents": {bid: {} for bid in buckets},
            "positions": {bid: logic.GROUND for bid in buckets},
            "tares": {bid: (b["tare"] or 0.0) for bid, b in buckets.items()},
            "weights": {logic.UPPER: 0.0, logic.LOWER: 0.0},
        }
        error = c.message
    contents, positions, tares, weights = (state["contents"], state["positions"],
                                           state["tares"], state["weights"])
    bucket_views = []
    for b in buckets.values():
        ct = contents.get(b["id"], {})
        qualified, reason = logic.judge_bucket(ct, recipe, tol)
        pos = positions[b["id"]]
        tare = tares[b["id"]]
        bucket_views.append({
            **b,
            "total": logic.total(ct),
            "rows": logic.bucket_rows(ct, recipe, tol),
            "qualified": qualified,
            "reason": reason,
            "position": pos,
            "position_name": logic.RACK_NAMES[pos],
            "tare": tare,
            "gross": tare + logic.total(ct),
        })
    rack_views = []
    for rack in logic.RACKS:
        members = [bv for bv in bucket_views if bv["position"] == rack]
        limit = logic.RACK_LIMITS[rack]
        w = weights[rack]
        rack_views.append({
            "rack": rack,
            "name": logic.RACK_NAMES[rack],
            "limit": limit,
            "weight": w,
            "over": w > limit + logic.EPS,
            "members": members,
        })
    ground_members = [bv for bv in bucket_views if bv["position"] == logic.GROUND]
    op_views = [{"id": op["id"], "seq": i, "type": op["type"],
                 "desc": logic.describe(op, buckets), "grams": op["grams"]}
                for i, op in enumerate(ops, start=1)]
    known_colors = sorted(set(recipe) | {c for ct in contents.values() for c in ct})
    return render_template("index.html",
                           buckets=bucket_views, ops=op_views,
                           rack_views=rack_views, ground_members=ground_members,
                           rack_names=logic.RACK_NAMES,
                           recipe=recipe, tol=tol, known_colors=known_colors,
                           recipe_rows=list(recipe.items()) + [("", "")] * 3,
                           error=error)


@app.route("/recipe", methods=["POST"])
def save_recipe():
    colors = request.form.getlist("color")
    percents = request.form.getlist("percent")
    recipe = {}
    for c, p in zip(colors, percents):
        c, p = c.strip(), p.strip()
        if not c and not p:
            continue
        if not c:
            flash("配方未保存：存在只填了百分比、没填色名的行。", "error")
            return redirect(url_for("index"))
        try:
            v = float(p)
        except ValueError:
            flash(f"配方未保存：「{c}」的百分比不是数字。", "error")
            return redirect(url_for("index"))
        if v <= 0:
            flash(f"配方未保存：「{c}」的百分比必须大于 0。", "error")
            return redirect(url_for("index"))
        if c in recipe:
            flash(f"配方未保存：色名「{c}」重复。", "error")
            return redirect(url_for("index"))
        recipe[c] = v
    try:
        tol = float(request.form.get("tol", ""))
        if tol < 0:
            raise ValueError
    except ValueError:
        flash("配方未保存：允差必须是不小于 0 的数字。", "error")
        return redirect(url_for("index"))
    if not recipe:
        flash("配方未保存：至少填写一种色浆。", "error")
        return redirect(url_for("index"))
    s = sum(recipe.values())
    if abs(s - 100.0) > 0.01:
        flash(f"配方未保存：各项百分比合计为 {s:g}%，必须等于 100%。", "error")
        return redirect(url_for("index"))
    db = get_db()
    with write_tx(db):
        db.execute("DELETE FROM recipe")
        db.executemany("INSERT INTO recipe (color, percent) VALUES (?, ?)",
                       recipe.items())
        db.execute("INSERT INTO settings (key, value) VALUES ('tol', ?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (repr(tol),))
    desc = "、".join(f"{c} {p:g}%" for c, p in recipe.items())
    flash(f"配方已保存：{desc}，允差 ±{tol:g} 个百分点。", "ok")
    return redirect(url_for("index"))


@app.route("/buckets", methods=["POST"])
def add_bucket():
    name = request.form.get("name", "").strip()
    try:
        capacity = float(request.form.get("capacity", ""))
    except ValueError:
        capacity = -1
    if not name:
        flash("桶未保存：名称不能为空。", "error")
    elif capacity <= 0:
        flash("桶未保存：容量必须是大于 0 的数字（克）。", "error")
    else:
        db = get_db()
        with write_tx(db):
            db.execute("INSERT INTO buckets (name, capacity) VALUES (?, ?)",
                       (name, capacity))
        flash(f"已添加桶「{name}」，容量 {capacity:g} 克。", "ok")
    return redirect(url_for("index"))


@app.route("/ops/add", methods=["POST"])
def op_add():
    db = get_db()
    try:
        bucket_id = int(request.form.get("bucket_id", ""))
    except ValueError:
        bucket_id = -1
    color = request.form.get("color", "").strip()
    grams = parse_whole_grams(request.form.get("grams", ""))
    with write_tx(db):
        buckets, ops, _recipe, _tol = load_state(db)
        if bucket_id not in buckets:
            flash("登记被拒绝：请选择目标桶。", "error")
        elif not color:
            flash("登记被拒绝：色浆名称不能为空。", "error")
        elif grams is None:
            flash("登记被拒绝：克数必须是不小于 1 的整数（按整克登记）。", "error")
        else:
            candidate = ops + [{"type": "add", "bucket_id": bucket_id,
                                "color": color, "grams": grams}]
            try:
                logic.simulate(buckets, candidate)
            except logic.Conflict as c:
                flash(f"登记被拒绝：{c.message}。记录未保存，架位、称量和撤下标记照旧。",
                      "error")
            else:
                db.execute("INSERT INTO ops (type, bucket_id, color, grams) "
                           "VALUES ('add', ?, ?, ?)", (bucket_id, color, grams))
                flash(f"已登记：向「{buckets[bucket_id]['name']}」"
                      f"加入「{color}」色浆 {grams:g} 克。", "ok")
    return redirect(url_for("index"))


@app.route("/ops/transfer", methods=["POST"])
def op_transfer():
    db = get_db()
    try:
        src_id = int(request.form.get("src_id", ""))
        dst_id = int(request.form.get("dst_id", ""))
    except ValueError:
        src_id = dst_id = -1
    grams = parse_whole_grams(request.form.get("grams", ""))
    with write_tx(db):
        buckets, ops, _recipe, _tol = load_state(db)
        if src_id not in buckets or dst_id not in buckets:
            flash("登记被拒绝：请选择源桶和目标桶。", "error")
        elif src_id == dst_id:
            flash("登记被拒绝：源桶和目标桶不能相同。", "error")
        elif grams is None:
            flash("登记被拒绝：克数必须是不小于 1 的整数（按整克登记）。", "error")
        else:
            candidate = ops + [{"type": "transfer", "src_id": src_id,
                                "dst_id": dst_id, "grams": grams}]
            try:
                logic.simulate(buckets, candidate)
            except logic.Conflict as c:
                flash(f"登记被拒绝：{c.message}。记录未保存，架位、称量和撤下标记照旧。",
                      "error")
            else:
                db.execute("INSERT INTO ops (type, src_id, dst_id, grams) "
                           "VALUES ('transfer', ?, ?, ?)", (src_id, dst_id, grams))
                flash(f"已登记：从「{buckets[src_id]['name']}」转倒 {grams:g} 克"
                      f"到「{buckets[dst_id]['name']}」。", "ok")
    return redirect(url_for("index"))


@app.route("/ops/move", methods=["POST"])
def op_move():
    db = get_db()
    try:
        bucket_id = int(request.form.get("bucket_id", ""))
    except ValueError:
        bucket_id = -1
    target = request.form.get("rack", "")
    tare_raw = request.form.get("tare", "").strip()
    with write_tx(db):
        buckets, ops, _recipe, _tol = load_state(db)
        if bucket_id not in buckets:
            flash("移架未保存：请选择要移动的桶。", "error")
        elif target not in logic.RACK_NAMES:
            flash("移架未保存：目标架位无效。", "error")
        else:
            b = buckets[bucket_id]
            current = logic.simulate_all(buckets, ops)["positions"][bucket_id]
            if target == current:
                flash(f"移架未保存：「{b['name']}」已经在{logic.RACK_NAMES[target]}。",
                      "error")
            else:
                tare = parse_positive_grams(tare_raw) if tare_raw else None
                if tare_raw and tare is None:
                    flash("移架未保存：空桶重量必须是大于 0 的数字（克）。", "error")
                elif target in logic.RACK_LIMITS and tare is None and not b["tare"]:
                    flash("移架未保存：首次上架必须填写空桶重量（克）。", "error")
                elif tare is not None and b["tare"]:
                    flash(f"移架未保存：「{b['name']}」已登记空桶重 "
                          f"{b['tare']:g} 克，不能重复填写。", "error")
                else:
                    candidate = ops + [{"type": "move", "bucket_id": bucket_id,
                                        "rack": target, "tare": tare, "grams": 0.0}]
                    try:
                        logic.simulate(buckets, candidate)
                    except logic.Conflict as c:
                        flash(f"移架被拒绝：{c.message}。架位、称量和撤下标记照旧。",
                              "error")
                    else:
                        db.execute("INSERT INTO ops (type, bucket_id, grams, rack, tare) "
                                   "VALUES ('move', ?, 0, ?, ?)",
                                   (bucket_id, target, tare))
                        if tare is not None:
                            db.execute("UPDATE buckets SET tare=? WHERE id=?",
                                       (tare, bucket_id))
                        if target == logic.GROUND:
                            flash(f"已登记：将「{b['name']}」移回地面。", "ok")
                        elif tare is not None:
                            flash(f"已登记：将「{b['name']}」移至"
                                  f"{logic.RACK_NAMES[target]}，首次上架登记空桶重 "
                                  f"{tare:g} 克。", "ok")
                        else:
                            flash(f"已登记：将「{b['name']}」移至"
                                  f"{logic.RACK_NAMES[target]}（空桶重沿用已登记的 "
                                  f"{b['tare']:g} 克）。", "ok")
    return redirect(url_for("index"))


@app.route("/ops/<int:op_id>/correct", methods=["POST"])
def op_correct(op_id):
    db = get_db()
    grams = parse_whole_grams(request.form.get("grams", ""))
    if grams is None:
        flash("更正未保存：克数必须是不小于 1 的整数（按整克登记）。", "error")
        return redirect(url_for("index"))
    with write_tx(db):
        buckets, ops, recipe, tol = load_state(db)
        target = next((op for op in ops if op["id"] == op_id), None)
        if target is None:
            flash("更正未保存：找不到该条记录。", "error")
            return redirect(url_for("index"))
        if target["type"] == "move":
            flash("更正未保存：移架记录没有称量克数，不能在这里更正。", "error")
            return redirect(url_for("index"))
        seq = ops.index(target) + 1
        try:
            before_state = logic.simulate_all(buckets, ops)
        except logic.Conflict as c:
            flash(f"更正未保存：原记录核对出现异常（{c.message}）。", "error")
            return redirect(url_for("index"))
        before_ok = {bid: logic.judge_bucket(before_state["contents"][bid], recipe, tol)[0]
                     for bid in buckets}
        modified = [dict(op) for op in ops]
        modified[seq - 1]["grams"] = grams
        try:
            after_state = logic.simulate_all(buckets, modified)
        except logic.Conflict as c:
            flash(f"更正未保存：按更正后的实称克数从头核对，{c.message}。"
                  f"原记录和配方判断照旧（架位、称量和撤下标记也照旧）。", "error")
            return redirect(url_for("index"))
        after_contents = after_state["contents"]
        after_ok = {bid: logic.judge_bucket(after_contents[bid], recipe, tol)[0]
                    for bid in buckets}
        db.execute("UPDATE ops SET grams=? WHERE id=?", (grams, op_id))
        pulled, restored = [], []
        for bid, b in buckets.items():
            if before_ok[bid] is True and after_ok[bid] is False:
                db.execute("UPDATE buckets SET must_pull=1 WHERE id=?", (bid,))
                pulled.append(b["name"])
            elif after_ok[bid] is True and b["must_pull"]:
                db.execute("UPDATE buckets SET must_pull=0 WHERE id=?", (bid,))
                restored.append(b["name"])
    parts = [f"第{seq}步克数已更正为 {grams:g} 克，全部记录按原顺序核对通过"
             f"（含架位层重核对）。"]
    if pulled:
        parts.append("以下桶由合格变为不合格，须撤下："
                     + "、".join(f"「{n}」" for n in pulled) + "。")
    else:
        parts.append("没有桶由合格变为不合格。")
    if restored:
        parts.append("以下桶恢复合格，已取消撤下标记："
                     + "、".join(f"「{n}」" for n in restored) + "。")
    flash("".join(parts), "warn" if pulled else "ok")
    return redirect(url_for("index"))


@app.route("/buckets/<int:bucket_id>/clear_pull", methods=["POST"])
def clear_pull(bucket_id):
    db = get_db()
    with write_tx(db):
        db.execute("UPDATE buckets SET must_pull=0 WHERE id=?", (bucket_id,))
    flash("已取消撤下标记。", "ok")
    return redirect(url_for("index"))


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
