"""领域逻辑：种子数据、补冲操作、序列化。报错、交杯、用豆登记共用 STATE_LOCK
串行化，保证"按办成的先后处理"——锁内完成即办成，时间戳与留档序号在完成时写入。"""

import threading

from sqlalchemy import func, inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .models import (
    Arrangement,
    Base,
    BeanBatch,
    Cup,
    ErrorReport,
    Group,
    RepourItem,
    RepourSheet,
    SubmissionCup,
    SubmissionRecord,
    Taster,
    utcnow,
)

STATE_LOCK = threading.Lock()

SEED_BATCHES = ["豆批A", "豆批B"]
SEED_TASTERS = [f"评员{i}" for i in range(1, 7)]


class SeqCounter:
    """办成序号：进程内单调递增。启动时以库里已有最大序号为底，
    pour 登记与交杯留档共用同一序号空间，留档顺序即实际生效先后。"""

    def __init__(self) -> None:
        self._value = 0

    def init_from_db(self, db: Session) -> None:
        row = db.scalar(select(func.max(SubmissionRecord.seq)))
        self._value = row or 0

    def next(self) -> int:
        self._value += 1
        return self._value


SEQ = SeqCounter()


# ---------- 序列化 ----------

def arrangement_out(arr: Arrangement, batches: dict[int, str]) -> dict:
    return {
        "id": arr.id,
        "label": arr.label,
        "odd_batch_id": arr.odd_batch_id,
        "odd_batch": batches[arr.odd_batch_id],
        "odd_position": arr.odd_position,
    }


def cup_out(cup: Cup, batches: dict[int, str]) -> dict:
    return {
        "code": cup.code,
        "position": cup.position,
        "planned_batch_id": cup.planned_batch_id,
        "planned_batch": batches[cup.planned_batch_id],
        "actual_batch_id": cup.actual_batch_id,
        "actual_batch": batches.get(cup.actual_batch_id) if cup.actual_batch_id else None,
        "actual_bag_no": cup.actual_bag_no,
        "status": cup.status,
        "voided_at": cup.voided_at,
    }


def group_out(group: Group, batches: dict[int, str]) -> dict:
    return {
        "id": group.id,
        "status": group.status,
        "origin": group.origin,
        "arrangement": arrangement_out(group.arrangement, batches),
        "taster_id": group.taster_id,
        "taster": group.taster.name if group.taster else None,
        "cups": [cup_out(c, batches) for c in group.cups],
        "created_at": group.created_at,
        "submitted_at": group.submitted_at,
        "withdrawn_at": group.withdrawn_at,
    }


def sheet_out(sheet: RepourSheet, note: str | None = None) -> dict:
    items = sorted(sheet.items, key=lambda i: i.position)
    return {
        "id": sheet.id,
        "kind": sheet.kind,
        "group_id": sheet.group_id,
        "new_group_id": sheet.new_group_id,
        "voided_codes": [i.old_cup.code for i in items],
        "items": [
            {
                "old_code": i.old_cup.code,
                "new_code": i.new_cup.code,
                "position": i.position,
                "batch_id": i.batch_id,
                "batch": i.batch.name,
            }
            for i in items
        ],
        "created_at": sheet.created_at,
        "note": note,
    }


def batch_names(db: Session) -> dict[int, str]:
    return {b.id: b.name for b in db.scalars(select(BeanBatch))}


# ---------- 轻量迁移（旧库补列/补表，不引入迁移工具） ----------

def init_schema(engine: Engine) -> None:
    """create_all 只补缺失的表；对旧库已有的 cups 表再补 actual_bag_no 列。
    旧行袋号为 NULL —— 它们交过杯也不会有当时留档，追查时列入旧库待核。"""
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        cup_cols = {c["name"] for c in inspect(conn).get_columns("cups")}
        if "actual_bag_no" not in cup_cols:
            conn.execute(text("ALTER TABLE cups ADD COLUMN actual_bag_no VARCHAR(50)"))


def normalize_bag(bag_no: str | None) -> str | None:
    if bag_no is None:
        return None
    bag_no = bag_no.strip()
    return bag_no or None


# ---------- 用豆登记（含袋号、换批清袋号） ----------

def register_pour(db: Session, cup: Cup, batch_id: int, bag_no: str | None) -> None:
    """锁内调用。换豆批且未重新填写袋号 -> 清空原袋号；
    同一豆批重新登记且未给袋号 -> 保留原袋号。"""
    bag_no = normalize_bag(bag_no)
    batch_changed = cup.actual_batch_id is not None and cup.actual_batch_id != batch_id
    if bag_no is None and batch_changed:
        cup.actual_bag_no = None
    elif bag_no is not None:
        cup.actual_bag_no = bag_no
    cup.actual_batch_id = batch_id


# ---------- 交杯留档（不可变快照） ----------

def archive_submission(db: Session, group: Group, cups: list[Cup]) -> SubmissionRecord:
    """交杯成功的同事务内写留档：记下当时的评员与三杯实际豆批/袋号。
    任一杯缺实际用豆应在调用前拦截；快照冗余名称，日后改名/删除仍可查。"""
    record = SubmissionRecord(
        seq=SEQ.next(),
        group_id=group.id,
        taster_id=group.taster_id,
        taster_name=group.taster.name if group.taster else None,
    )
    db.add(record)
    db.flush()
    for cup in sorted(cups, key=lambda c: c.position):
        if cup.actual_batch_id is None or cup.actual_batch is None:
            # 正常流程不会到这；兜底保证留档完整，抛错则整事务回滚、交杯不生效
            raise RuntimeError(f"杯 {cup.code} 缺实际用豆，无法留档")
        db.add(SubmissionCup(
            record_id=record.id,
            cup_id=cup.id,
            position=cup.position,
            cup_code=cup.code,
            actual_batch_id=cup.actual_batch_id,
            actual_batch_name=cup.actual_batch.name,
            actual_bag_no=cup.actual_bag_no,
        ))
    db.flush()
    return record


def record_out(record: SubmissionRecord) -> dict:
    return {
        "id": record.id,
        "seq": record.seq,
        "group_id": record.group_id,
        "taster_id": record.taster_id,
        "taster": record.taster_name,
        "taster_missing": record.taster_id is None,
        "created_at": record.created_at,
        "cups": [
            {
                "cup_code": sc.cup_code,
                "position": sc.position,
                "actual_batch_id": sc.actual_batch_id,
                "actual_batch": sc.actual_batch_name,
                "actual_bag_no": sc.actual_bag_no,
            }
            for sc in record.cups
        ],
    }


# ---------- 按豆批 + 袋号追查 ----------

def _trace_cup(sc: SubmissionCup, record: SubmissionRecord) -> dict:
    return {
        "group_id": record.group_id,
        "cup_code": sc.cup_code,
        "position": sc.position,
        "actual_batch_id": sc.actual_batch_id,
        "actual_batch": sc.actual_batch_name,
        "actual_bag_no": sc.actual_bag_no,
        "taster_id": record.taster_id,
        "taster": record.taster_name,
        "taster_missing": record.taster_id is None,
        "record_id": record.id,
        "record_seq": record.seq,
        "submitted_at": record.created_at,
    }


def trace_usage(db: Session, batch_id: int, batch_name: str, bag_no: str) -> dict:
    """只依据交杯当时的留档快照：
    - confirmed_cups：确用该袋的杯（同豆批且袋号精确相等）；
    - pending_cups：同批缺袋号的待核杯（留档里 actual_bag_no 为 NULL）；
    - legacy_pending_groups：旧库里交过杯（submitted_at 非空）却没有留档的组。
    """
    records = db.scalars(select(SubmissionRecord)).all()
    confirmed: list[dict] = []
    pending: list[dict] = []
    for record in records:
        for sc in record.cups:
            if sc.actual_batch_id != batch_id:
                continue
            if sc.actual_bag_no == bag_no:
                confirmed.append(_trace_cup(sc, record))
            elif sc.actual_bag_no is None:
                pending.append(_trace_cup(sc, record))
    confirmed.sort(key=lambda d: (d["record_seq"], d["group_id"], d["position"]))
    pending.sort(key=lambda d: (d["record_seq"], d["group_id"], d["position"]))

    archived_group_ids = set(db.scalars(select(SubmissionRecord.group_id)).all())
    legacy_groups = db.scalars(
        select(Group)
        .where(Group.submitted_at.is_not(None))
        .order_by(Group.id)
    ).all()
    legacy = [
        {
            "group_id": g.id,
            "status": g.status,
            "taster_id": g.taster_id,
            "taster": g.taster.name if g.taster else None,
            "taster_missing": g.taster_id is None,
            "submitted_at": g.submitted_at,
            "withdrawn_at": g.withdrawn_at,
        }
        for g in legacy_groups
        if g.id not in archived_group_ids
    ]

    return {
        "batch_id": batch_id,
        "batch": batch_name,
        "bag_no": bag_no,
        "confirmed_cups": confirmed,
        "pending_cups": pending,
        "legacy_pending_groups": legacy,
    }


# ---------- 建杯 ----------

def make_cup(db: Session, group_id: int, position: int, planned_batch_id: int,
             actual_batch_id: int | None = None) -> Cup:
    cup = Cup(
        group_id=group_id,
        code="",
        position=position,
        planned_batch_id=planned_batch_id,
        actual_batch_id=actual_batch_id,
    )
    db.add(cup)
    db.flush()  # 拿到自增 id 后生成杯码
    cup.code = f"C{cup.id:04d}"
    return cup


def planned_batches(arr: Arrangement, batch_ids: list[int]) -> dict[int, int]:
    """摆法 -> 每个杯位的计划豆批。单杯杯位用 odd_batch，其余杯位用另一批。"""
    (other,) = [b for b in batch_ids if b != arr.odd_batch_id]
    return {
        pos: (arr.odd_batch_id if pos == arr.odd_position else other)
        for pos in (1, 2, 3)
    }


def make_group_cups(db: Session, group: Group, arr: Arrangement,
                    batch_ids: list[int], with_actual: bool) -> list[Cup]:
    cups = []
    for pos, batch_id in planned_batches(arr, batch_ids).items():
        cups.append(make_cup(db, group.id, pos, batch_id,
                             actual_batch_id=batch_id if with_actual else None))
    return cups


# ---------- 种子数据：两批豆、六名评员、六种摆法各发一组 ----------

def seed_if_empty(db: Session) -> bool:
    if db.scalar(select(func.count(BeanBatch.id))):
        return False
    batches = [BeanBatch(name=n) for n in SEED_BATCHES]
    db.add_all(batches)
    db.flush()
    batch_ids = [b.id for b in batches]

    tasters = [Taster(name=n) for n in SEED_TASTERS]
    db.add_all(tasters)
    db.flush()

    arrangements = []
    for b in batches:
        for pos in (1, 2, 3):
            arrangements.append(Arrangement(
                odd_batch_id=b.id, odd_position=pos,
                label=f"单杯={b.name}@杯位{pos}",
            ))
    db.add_all(arrangements)
    db.flush()

    # 每种摆法发一组，六名评员一人一组；初始实际用豆按计划登记
    for arr, taster in zip(arrangements, tasters):
        group = Group(arrangement_id=arr.id, taster_id=taster.id, origin="initial")
        db.add(group)
        db.flush()
        make_group_cups(db, group, arr, batch_ids, with_actual=True)

    db.commit()
    return True


def reset_and_seed(db: Session, engine) -> None:
    with STATE_LOCK:
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        seed_if_empty(db)
        SEQ.init_from_db(db)


# ---------- 补冲 ----------

def single_repour(db: Session, group: Group, cup: Cup) -> RepourSheet:
    """未交杯：只给错杯换码，按原位补冲，其余照旧。"""
    now = utcnow()
    cup.status = "voided"
    cup.voided_at = now
    new_cup = make_cup(db, group.id, cup.position, cup.planned_batch_id)
    sheet = RepourSheet(kind="single", group_id=group.id, trigger_cup_id=cup.id)
    db.add(sheet)
    db.flush()
    db.add(RepourItem(sheet_id=sheet.id, old_cup_id=cup.id, new_cup_id=new_cup.id,
                      position=cup.position, batch_id=cup.planned_batch_id))
    return sheet


def full_withdrawal(db: Session, group: Group, trigger: Cup,
                    batch_ids: list[int]) -> RepourSheet:
    """已交杯：撤回整组，三杯换码重冲；新组按原摆法，暂不指派评员，
    留给没领过杯的评员。"""
    now = utcnow()
    group.status = "withdrawn"
    group.withdrawn_at = now

    new_group = Group(arrangement_id=group.arrangement_id, taster_id=None, origin="repour")
    db.add(new_group)
    db.flush()

    sheet = RepourSheet(kind="full", group_id=group.id, trigger_cup_id=trigger.id,
                        new_group_id=new_group.id)
    db.add(sheet)
    db.flush()

    valid_cups = [c for c in group.cups if c.status == "valid"]
    for old in valid_cups:
        old.status = "voided"
        old.voided_at = now
        new_cup = make_cup(db, new_group.id, old.position, old.planned_batch_id)
        db.add(RepourItem(sheet_id=sheet.id, old_cup_id=old.id, new_cup_id=new_cup.id,
                          position=old.position, batch_id=old.planned_batch_id))
    return sheet
