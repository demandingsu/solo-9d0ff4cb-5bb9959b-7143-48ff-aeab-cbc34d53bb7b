"""袋号、交杯留档、追查、旧库兼容的测试。"""

import os
import tempfile
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

os.environ.setdefault(
    "DATABASE_URL",
    f"sqlite:///{tempfile.mkdtemp(prefix='cupping-test-')}/test.db",
)

from app import services  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="session")
def client():
    # raise_server_exceptions=False：留档失败等服务端异常以 500 返回，便于断言回滚
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture(autouse=True)
def fresh_db(client):
    r = client.post("/admin/reset")
    assert r.status_code == 200
    yield


def groups(client):
    return client.get("/groups").json()


def group(client, gid):
    return client.get(f"/groups/{gid}").json()


def open_group(client):
    return next(g for g in groups(client) if g["status"] == "open" and g["taster"])


def open_groups(client):
    return [g for g in groups(client) if g["status"] == "open" and g["taster"]]


def batch_ids(client):
    bs = client.get("/bean-batches").json()
    return {b["name"]: b["id"] for b in bs}


def pour(client, code, batch_id, bag_no=None):
    payload = {"batch_id": batch_id}
    if bag_no is not None:
        payload["bag_no"] = bag_no
    return client.post(f"/cups/{code}/pour", json=payload)


def submit_current(client, gid):
    codes = [c["code"] for c in group(client, gid)["cups"] if c["status"] == "valid"]
    return client.post("/submissions", json={"cup_codes": codes})


# ---------- 袋号：登记、换批清空、同批保留 ----------

def test_pour_with_bag_no(client):
    g = open_group(client)
    cup = group(client, g["id"])["cups"][0]
    r = pour(client, cup["code"], cup["planned_batch_id"], " BAG-01 ")
    assert r.status_code == 200
    body = r.json()
    assert body["actual_bag_no"] == "BAG-01"  # 去空格
    # 同批重新登记且给空白袋号 -> 视为未给，保留原袋号
    r = pour(client, cup["code"], cup["planned_batch_id"], "   ")
    assert r.status_code == 200
    assert r.json()["actual_bag_no"] == "BAG-01"


def test_bag_cleared_when_batch_changes_without_new_bag(client):
    g = open_group(client)
    cup = group(client, g["id"])["cups"][0]
    batches = batch_ids(client)
    pour(client, cup["code"], cup["planned_batch_id"], "BAG-01")
    # 换豆批且未重新填袋号 -> 清空
    other = next(bid for name, bid in batches.items() if bid != cup["planned_batch_id"])
    r = pour(client, cup["code"], other)
    assert r.status_code == 200
    body = r.json()
    assert body["actual_batch_id"] == other
    assert body["actual_bag_no"] is None


def test_bag_kept_when_same_batch_reregistered_without_bag(client):
    g = open_group(client)
    cup = group(client, g["id"])["cups"][0]
    pour(client, cup["code"], cup["planned_batch_id"], "BAG-02")
    # 同一豆批重新登记、未给袋号 -> 保留原袋号
    r = pour(client, cup["code"], cup["planned_batch_id"])
    assert r.status_code == 200
    assert r.json()["actual_bag_no"] == "BAG-02"


def test_bag_replaced_on_batch_change_with_new_bag(client):
    g = open_group(client)
    cup = group(client, g["id"])["cups"][0]
    batches = batch_ids(client)
    pour(client, cup["code"], cup["planned_batch_id"], "BAG-OLD")
    other = next(bid for bid in batches.values() if bid != cup["planned_batch_id"])
    r = pour(client, cup["code"], other, "BAG-NEW")
    assert r.status_code == 200
    body = r.json()
    assert body["actual_batch_id"] == other
    assert body["actual_bag_no"] == "BAG-NEW"


# ---------- 交杯留档 ----------

def test_submission_archives_taster_and_three_cups(client):
    g = open_group(client)
    sheet = group(client, g["id"])
    bag_by_code = {}
    for c in sheet["cups"]:
        bag = f"BAG-{c['position']}"
        pour(client, c["code"], c["planned_batch_id"], bag)
        bag_by_code[c["code"]] = bag

    r = submit_current(client, g["id"])
    assert r.status_code == 200

    records = client.get(f"/submission-records?group_id={g['id']}").json()
    assert len(records) == 1
    rec = records[0]
    assert rec["group_id"] == g["id"]
    assert rec["taster"] == g["taster"]
    assert rec["taster_missing"] is False
    assert rec["seq"] >= 1
    assert len(rec["cups"]) == 3
    for sc in rec["cups"]:
        live = next(c for c in sheet["cups"] if c["code"] == sc["cup_code"])
        assert sc["actual_batch_id"] == live["planned_batch_id"]
        assert sc["actual_bag_no"] == bag_by_code[sc["cup_code"]]
        assert sc["position"] == live["position"]


def test_archive_survives_later_pour_edits(client):
    """之后改登记，仍能查到交杯当时的记录（不可变快照）。"""
    g = open_group(client)
    sheet = group(client, g["id"])
    target = sheet["cups"][0]
    pour(client, target["code"], target["planned_batch_id"], "BAG-SNAPSHOT")
    submit_current(client, g["id"])

    # 交杯后复核改登记（设计决定 3 允许已交杯组重新登记）
    batches = batch_ids(client)
    other = next(bid for bid in batches.values() if bid != target["planned_batch_id"])
    r = pour(client, target["code"], other, "BAG-CHANGED")
    assert r.status_code == 200

    rec = client.get(f"/submission-records?group_id={g['id']}").json()[0]
    snap = next(c for c in rec["cups"] if c["cup_code"] == target["code"])
    assert snap["actual_bag_no"] == "BAG-SNAPSHOT"  # 留档不变
    assert snap["actual_batch_id"] == target["planned_batch_id"]


def test_archive_survives_full_withdrawal(client):
    """撤回整组后，当时的留档仍可查，且追查仍能追到该杯。"""
    g = open_group(client)
    sheet = group(client, g["id"])
    odd = next(c for c in sheet["cups"] if c["position"] == 1)
    batches = batch_ids(client)
    wrong = next(bid for bid in batches.values() if bid != odd["planned_batch_id"])
    pour(client, odd["code"], wrong, "BAG-RECALL")
    submit_current(client, g["id"])
    # 已交杯报错 -> 整组撤回
    r = client.post(f"/cups/{odd['code']}/report")
    assert r.status_code == 200 and r.json()["kind"] == "full"
    assert group(client, g["id"])["status"] == "withdrawn"

    rec = client.get(f"/submission-records?group_id={g['id']}").json()
    assert len(rec) == 1
    trace = client.get(
        "/traces", params={"batch_id": wrong, "bag_no": "BAG-RECALL"}
    ).json()
    codes = [c["cup_code"] for c in trace["confirmed_cups"]]
    assert odd["code"] in codes
    hit = next(c for c in trace["confirmed_cups"] if c["cup_code"] == odd["code"])
    assert hit["group_id"] == g["id"]
    assert hit["taster"] == g["taster"]


def test_archive_failure_rolls_back_submission(client, monkeypatch):
    """留档失败 -> 交杯不生效：组状态、杯、留档全部保持原样。"""
    g = open_group(client)

    import app.main as main_module

    def boom(*a, **kw):
        raise RuntimeError("模拟留档写库失败")

    monkeypatch.setattr(main_module, "archive_submission", boom)
    r = submit_current(client, g["id"])
    assert r.status_code == 500

    monkeypatch.undo()
    assert group(client, g["id"])["status"] == "open"
    assert client.get("/submission-records").json() == []
    # 恢复后可以正常交杯
    assert submit_current(client, g["id"]).status_code == 200
    assert len(client.get("/submission-records").json()) == 1


def test_missing_taster_marked_in_archive_and_trace(client):
    """补冲新组未指派评员也能交杯（无领取限制的组），留档标明缺评员。"""
    g = open_group(client)
    cup = group(client, g["id"])["cups"][0]
    batches = batch_ids(client)
    wrong = next(bid for bid in batches.values() if bid != cup["planned_batch_id"])
    pour(client, cup["code"], wrong)
    submit_current(client, g["id"])
    sheet = client.post(f"/cups/{cup['code']}/report").json()
    new_gid = sheet["new_group_id"]
    # 新组不领取（无评员），登记后直接交杯
    new_sheet = group(client, new_gid)
    for c in new_sheet["cups"]:
        pour(client, c["code"], c["planned_batch_id"], "BAG-NOTASTER")
    r = submit_current(client, new_gid)
    assert r.status_code == 200

    rec = client.get(f"/submission-records?group_id={new_gid}").json()[0]
    assert rec["taster"] is None
    assert rec["taster_id"] is None
    assert rec["taster_missing"] is True

    bid = new_sheet["cups"][0]["planned_batch_id"]
    trace = client.get("/traces", params={"batch_id": bid, "bag_no": "BAG-NOTASTER"}).json()
    assert all(c["taster_missing"] for c in trace["confirmed_cups"])
    assert all(c["taster"] is None for c in trace["confirmed_cups"])


# ---------- 追查：确用该袋 / 同批缺袋号 ----------

def test_trace_splits_confirmed_and_pending(client):
    g1, g2, g3 = open_groups(client)[:3]
    batches = batch_ids(client)
    bid_a = batches["豆批A"]
    bid_b = batches["豆批B"]

    def first_cup(gid):
        return group(client, gid)["cups"][0]

    # 组1：杯1 豆批A + 袋 X（确用该袋）；其余两杯也登记袋号，避免混入待核
    c1 = first_cup(g1["id"])
    pour(client, c1["code"], bid_a, "BAG-X")
    for c in group(client, g1["id"])["cups"][1:]:
        pour(client, c["code"], c["planned_batch_id"], f"BAG-G1-{c['position']}")
    # 组2：杯1 豆批A 无袋号（待核）；另两杯登记别的袋号
    c2 = first_cup(g2["id"])
    pour(client, c2["code"], bid_a)
    for c in group(client, g2["id"])["cups"][1:]:
        pour(client, c["code"], c["planned_batch_id"], f"BAG-G2-{c['position']}")
    # 组3：杯1 豆批B + 袋 X（同袋号但豆批不同，不应出现）；其余杯登记别的袋号
    c3 = first_cup(g3["id"])
    pour(client, c3["code"], bid_b, "BAG-X")
    for c in group(client, g3["id"])["cups"][1:]:
        pour(client, c["code"], c["planned_batch_id"], f"BAG-G3-{c['position']}")
    for g in (g1, g2, g3):
        assert submit_current(client, g["id"]).status_code == 200

    trace = client.get("/traces", params={"batch_id": bid_a, "bag_no": "BAG-X"}).json()
    confirmed = [c["cup_code"] for c in trace["confirmed_cups"]]
    pending = [c["cup_code"] for c in trace["pending_cups"]]
    assert confirmed == [c1["code"]]
    assert pending == [c2["code"]]
    assert c3["code"] not in confirmed + pending
    hit = trace["confirmed_cups"][0]
    assert hit["group_id"] == g1["id"]
    assert hit["taster"] == g1["taster"]
    assert hit["actual_bag_no"] == "BAG-X"
    # 待核杯带组号、杯码、评员
    p = trace["pending_cups"][0]
    assert p["group_id"] == g2["id"] and p["taster"] == g2["taster"]
    assert p["actual_bag_no"] is None


def test_trace_bag_no_exact_match(client):
    g = open_group(client)
    cup = group(client, g["id"])["cups"][0]
    bid = cup["planned_batch_id"]
    pour(client, cup["code"], bid, "BAG-10")
    submit_current(client, g["id"])
    # BAG-1 与 BAG-10 是不同袋号，精确匹配
    trace = client.get("/traces", params={"batch_id": bid, "bag_no": "BAG-1"}).json()
    assert trace["confirmed_cups"] == []


def test_trace_rejects_empty_bag(client):
    bid = batch_ids(client)["豆批A"]
    assert client.get("/traces", params={"batch_id": bid, "bag_no": "  "}).status_code == 422
    assert client.get("/traces", params={"batch_id": 999, "bag_no": "X"}).status_code == 404


# ---------- 同时提交：按实际生效先后留档 ----------

def test_concurrent_pour_and_submit_ordered_archive(client):
    """用豆登记与交杯同时提交：两种可能先后都合法，留档快照必须与办成时的状态一致。"""
    for attempt in range(5):
        client.post("/admin/reset")
        g = open_group(client)
        sheet = group(client, g["id"])
        cup = sheet["cups"][0]
        batches = batch_ids(client)
        other = next(bid for bid in batches.values() if bid != cup["planned_batch_id"])
        codes = [c["code"] for c in sheet["cups"] if c["status"] == "valid"]

        barrier = threading.Barrier(2)
        results = {}

        def do_pour():
            barrier.wait()
            results["pour"] = pour(client, cup["code"], other, "BAG-RACE")

        def do_submit():
            barrier.wait()
            results["submit"] = client.post(
                "/submissions", json={"cup_codes": codes}
            )

        t1 = threading.Thread(target=do_pour)
        t2 = threading.Thread(target=do_submit)
        t1.start(); t2.start()
        t1.join(); t2.join()

        assert results["pour"].status_code == 200
        assert results["submit"].status_code == 200
        # 两种先后都合法，但留档快照必须与"交杯办成那一刻"的杯状态一致：
        # 若快照是旧豆批 -> 交杯先办成；若快照是新豆批+新袋号 -> 登记先办成。
        rec = client.get(f"/submission-records?group_id={g['id']}").json()[0]
        snap = next(c for c in rec["cups"] if c["cup_code"] == cup["code"])
        if snap["actual_batch_id"] == cup["planned_batch_id"]:
            # 交杯先办成：快照不含后来的换批与袋号
            assert snap["actual_bag_no"] is None
        else:
            # 登记先办成：快照反映换批后的豆批与袋号
            assert snap["actual_batch_id"] == other
            assert snap["actual_bag_no"] == "BAG-RACE"
        assert group(client, g["id"])["status"] == "submitted"


def test_archive_seq_monotonic_and_survives_reset_counter(client):
    g1, g2 = open_groups(client)[:2]
    submit_current(client, g1["id"])
    submit_current(client, g2["id"])
    seqs = [r["seq"] for r in client.get("/submission-records").json()]
    assert seqs == sorted(seqs) and len(set(seqs)) == 2


# ---------- 旧库：迁移与待核组 ----------

def test_legacy_db_migration_and_pending_groups(tmp_path):
    """模拟旧版库（cups 无 actual_bag_no 列、无留档表，且有已交杯的组）：
    启动后自动补列，旧组追查时列入 legacy_pending_groups。"""
    db_path = tmp_path / "legacy.db"
    legacy_url = f"sqlite:///{db_path}"

    # 1) 先用当前模型建库并种子，再降级成旧版结构
    engine = create_engine(legacy_url)
    from app.models import Base
    Base.metadata.create_all(engine)
    from sqlalchemy.orm import sessionmaker as sm1
    seed_session = sm1(bind=engine)()
    services.seed_if_empty(seed_session)
    seed_session.close()
    with engine.begin() as conn:
        # 降级：重建不含 actual_bag_no 的 cups 表
        conn.execute(text("ALTER TABLE cups RENAME TO cups_old"))
        conn.execute(text(
            "CREATE TABLE cups (id INTEGER PRIMARY KEY, group_id INTEGER, "
            "code VARCHAR(20), position INTEGER, planned_batch_id INTEGER, "
            "actual_batch_id INTEGER, status VARCHAR(20), "
            "created_at DATETIME, voided_at DATETIME)"
        ))
        conn.execute(text(
            "INSERT INTO cups SELECT id, group_id, code, position, "
            "planned_batch_id, actual_batch_id, status, created_at, voided_at "
            "FROM cups_old"
        ))
        conn.execute(text("DROP TABLE cups_old"))
        conn.execute(text("DROP TABLE submission_cups"))
        conn.execute(text("DROP TABLE submission_records"))
        # 造一个"交过杯"的旧组（含一个已撤回的，验证两类都能识别）
        conn.execute(text(
            "UPDATE groups SET status='submitted', submitted_at=CURRENT_TIMESTAMP "
            "WHERE id=1"
        ))
        conn.execute(text(
            "UPDATE groups SET status='withdrawn', submitted_at=CURRENT_TIMESTAMP, "
            "withdrawn_at=CURRENT_TIMESTAMP WHERE id=2"
        ))
        # 旧库残留的 bean_batches 行
        row = conn.execute(text("SELECT id, name FROM bean_batches ORDER BY id LIMIT 1")).first()
    engine.dispose()

    # 2) 用旧库重新打开：触发轻量迁移
    engine2 = create_engine(legacy_url)
    services.init_schema(engine2)
    cols = {c["name"] for c in inspect(engine2).get_columns("cups")}
    assert "actual_bag_no" in cols
    assert "submission_records" in inspect(engine2).get_table_names()

    Session = sm1(bind=engine2)
    db = Session()
    try:
        result = services.trace_usage(db, row.id, row.name, "ANY-BAG")
        legacy = result["legacy_pending_groups"]
        assert [g["group_id"] for g in legacy] == [1, 2]
        assert legacy[0]["status"] == "submitted"
        assert legacy[1]["status"] == "withdrawn"
        # 旧组没有留档，因此不出现在 confirmed/pending 杯列表里
        assert result["confirmed_cups"] == []
        assert result["pending_cups"] == []
    finally:
        db.close()
        engine2.dispose()
