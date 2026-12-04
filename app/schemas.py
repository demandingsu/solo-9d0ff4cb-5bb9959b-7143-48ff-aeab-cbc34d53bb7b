from datetime import datetime

from pydantic import BaseModel, Field


class BeanBatchIn(BaseModel):
    name: str


class BeanBatchOut(BaseModel):
    id: int
    name: str


class TasterIn(BaseModel):
    name: str


class TasterOut(BaseModel):
    id: int
    name: str


class ArrangementOut(BaseModel):
    id: int
    label: str
    odd_batch_id: int
    odd_batch: str
    odd_position: int


class PourIn(BaseModel):
    """按杯码登记实际用豆。bag_no 为袋号，可空；
    换豆批（batch_id 与当前实际豆批不同）且未重新填袋号时，原袋号被清空。"""

    batch_id: int
    bag_no: str | None = Field(default=None, max_length=50)


class SubmitIn(BaseModel):
    """凭当前三个杯码交杯"""

    cup_codes: list[str] = Field(min_length=3, max_length=3)


class ClaimIn(BaseModel):
    taster_id: int


class CupOut(BaseModel):
    code: str
    position: int
    planned_batch_id: int
    planned_batch: str
    actual_batch_id: int | None
    actual_batch: str | None
    actual_bag_no: str | None
    status: str
    voided_at: datetime | None


class GroupOut(BaseModel):
    id: int
    status: str
    origin: str
    arrangement: ArrangementOut
    taster_id: int | None
    taster: str | None
    cups: list[CupOut]
    created_at: datetime
    submitted_at: datetime | None
    withdrawn_at: datetime | None


class GroupSummary(BaseModel):
    id: int
    status: str
    origin: str
    arrangement: str
    taster: str | None
    current_codes: list[str]


class RepourItemOut(BaseModel):
    old_code: str
    new_code: str
    position: int
    batch_id: int
    batch: str


class RepourSheetOut(BaseModel):
    id: int
    kind: str
    group_id: int
    new_group_id: int | None
    voided_codes: list[str]
    items: list[RepourItemOut]
    created_at: datetime
    note: str | None = None


class SubmissionCupOut(BaseModel):
    """交杯留档里的单杯快照"""

    cup_code: str
    position: int
    actual_batch_id: int
    actual_batch: str
    actual_bag_no: str | None


class SubmissionRecordOut(BaseModel):
    """一次成功交杯的留档"""

    id: int
    seq: int
    group_id: int
    taster_id: int | None
    taster: str | None
    taster_missing: bool
    created_at: datetime
    cups: list[SubmissionCupOut]


class TraceCupOut(BaseModel):
    """追查结果中的一杯：带组号、杯码、评员（缺评员时标明）"""

    group_id: int
    cup_code: str
    position: int
    actual_batch_id: int
    actual_batch: str
    actual_bag_no: str | None
    taster_id: int | None
    taster: str | None
    taster_missing: bool
    record_id: int
    record_seq: int
    submitted_at: datetime


class LegacyGroupOut(BaseModel):
    """旧库待核组：交过杯（submitted_at 非空）却没有当时留档的组"""

    group_id: int
    status: str
    taster_id: int | None
    taster: str | None
    taster_missing: bool
    submitted_at: datetime | None
    withdrawn_at: datetime | None


class TraceOut(BaseModel):
    """按豆批 + 袋号追查的结果"""

    batch_id: int
    batch: str
    bag_no: str
    confirmed_cups: list[TraceCupOut]
    pending_cups: list[TraceCupOut]
    legacy_pending_groups: list[LegacyGroupOut]
