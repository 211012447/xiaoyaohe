"""数据模型定义：药品草稿、在用药、作息参数、每日服药计划条目。"""

from typing import List, Literal, Optional
from pydantic import BaseModel, Field

MedicationStatus = Literal["pending", "active", "archived"]
MealRelation = Literal["before_meal", "after_meal", "none"]
TimingRule = Literal["interval", "meals"]


class ScheduleProfile(BaseModel):
    """作息参数：排程挂在这些时间点上，而不是写死钟点。"""

    wake_time: str = "07:00"      # 起床
    lunch_time: str = "12:00"     # 午餐
    dinner_time: str = "18:00"    # 晚餐
    sleep_time: str = "22:30"     # 睡觉


class MedicationDraft(BaseModel):
    """抽取结果（待确认草稿）。字段不确定时置空，绝不猜测粒数。"""

    name: str = ""
    box_label: str = ""           # 药盒标签，如「白盒」
    ingredients: List[str] = Field(default_factory=list)
    dose_amount: Optional[float] = None
    dose_unit: str = "粒"
    times_per_day: Optional[int] = None
    meal_relation: MealRelation = "none"
    frequency_note: str = ""      # 原始用法原文片段，供人工核对
    missing_fields: List[str] = Field(default_factory=list)


class Medication(BaseModel):
    id: str
    name: str
    box_label: str = ""
    ingredients: List[str] = Field(default_factory=list)
    dose_amount: float = 1.0
    dose_unit: str = "粒"
    times_per_day: int = 1
    meal_relation: MealRelation = "none"
    timing_rule: TimingRule = "interval"   # interval=按间隔 / meals=按三餐
    status: MedicationStatus = "pending"
    source_mode: str = "manual"            # llm / local_rule / manual
    note: str = ""


class MedicationInput(BaseModel):
    """人工确认或修改后的入库表单。"""

    name: str
    box_label: str = ""
    ingredients: List[str] = Field(default_factory=list)
    dose_amount: float = 1.0
    dose_unit: str = "粒"
    times_per_day: int = 1
    meal_relation: MealRelation = "none"
    timing_rule: TimingRule = "interval"
    note: str = ""


class DoseEvent(BaseModel):
    """某一天的一次服药计划事件。"""

    id: str                     # {date}_{med_id}_{seq}
    med_id: str
    med_name: str
    box_label: str = ""
    ingredients: List[str] = Field(default_factory=list)
    dose_text: str              # 如「1 粒」
    relation_label: str = ""    # 如「饭后」
    planned_time: str           # HH:MM
    day_offset: int = 0         # 0=当天，1=次日（跨午夜间隔服药）
    state: str = "upcoming"     # upcoming 未到点 / due 已到点待吃 / taken 已吃 / missed 已记漏服
    reminder_count: int = 0     # 已发提醒次数（首次到点 1 次，15 分钟未打卡补 1 次）
    reminder_times: List[str] = Field(default_factory=list)
    postpone_used: bool = False
    actual_time: Optional[str] = None
    action_log: List[str] = Field(default_factory=list)
