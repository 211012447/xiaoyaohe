"""内存 + 本地 JSON 文件持久化的应用状态（单机演示用）。

安全与数据一致性规则：
- 待确认草稿（pending_drafts）与 status='pending' 药品一律不进入排程；
- 人工确认后才入库为 active 并触发成分查重；
- 修改作息参数或药品频次后重排当天计划，但已「已吃 / 漏服」的历史记录原样保留，不被改写；
- 老人端只读取当前待处理的一条计划（一屏一件事）。
"""

import json
import uuid
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

from .ingredients import find_active_medication_conflicts
from .models import DoseEvent, Medication, MedicationInput, ScheduleProfile
from .schedule import apply_action, build_daily_schedule, compute_times, fmt_hhmm, parse_hhmm, tick_events

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
STATE_PATH = DATA_DIR / "state.json"

BOX_LABELS = ["白盒", "蓝盒", "黄盒", "绿盒", "橙盒", "紫盒"]


def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def default_state() -> Dict:
    date_str = _today_str()
    meds = [
        Medication(
            id="m_white", name="对乙酰氨基酚片（演示样例）", box_label="白盒",
            ingredients=["对乙酰氨基酚"], dose_amount=1, dose_unit="片",
            times_per_day=3, meal_relation="after_meal", timing_rule="interval",
            status="active", source_mode="manual",
        ),
        Medication(
            id="m_yellow", name="维生素C片（演示样例）", box_label="黄盒",
            ingredients=["维生素C"], dose_amount=1, dose_unit="片",
            times_per_day=1, meal_relation="after_meal", timing_rule="meals",
            status="active", source_mode="manual",
        ),
    ]
    profile = ScheduleProfile()
    events = build_daily_schedule(meds, profile, date_str)
    pending = [
        {
            "draft_id": "draft_seed_ganmaoling",
            "engine": "sample",
            "engine_label": "预置演示样例（感冒药）",
            "name": "感冒灵颗粒（演示样例）",
            "box_label": "蓝盒",
            "ingredients": ["对乙酰氨基酚", "马来酸氯苯那敏", "咖啡因"],
            "dose_amount": 1,
            "dose_unit": "袋",
            "times_per_day": 3,
            "meal_relation": "after_meal",
            "timing_rule": "interval",
            "missing_fields": [],
            "frequency_note": "开水冲服，一次 1 袋，一日 3 次，饭后服（演示样例）",
            "source_text": "【演示用预置样例】感冒灵颗粒：含对乙酰氨基酚、马来酸氯苯那敏、咖啡因，一次 1 袋，一日 3 次，饭后服。",
        }
    ]
    # 演示时钟默认落在今天 07:30（首顿刚过点，方便现场演示）
    sim_now = f"{date_str} 07:30"
    tick_events([DoseEvent(**e.model_dump()) for e in events], "07:30")
    # 用 tick_events 推进到 07:30，产生一次到点提醒
    ev_objs = [DoseEvent(**e.model_dump()) for e in events]
    reminders = tick_events(ev_objs, "07:30")
    return {
        "medications": [m.model_dump() for m in meds],
        "profile": profile.model_dump(),
        "events": [e.model_dump() for e in ev_objs],
        "pending_drafts": pending,
        "sim_now": sim_now,
        "reminders_log": reminders[-20:],
    }


class Store:
    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.state: Dict = self._load()

    def _load(self) -> Dict:
        if STATE_PATH.exists():
            try:
                return json.loads(STATE_PATH.read_text(encoding="utf-8"))
            except Exception:
                pass
        s = default_state()
        self._save(s)
        return s

    def _save(self, state: Optional[Dict] = None) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps(state or self.state, ensure_ascii=False, indent=2), encoding="utf-8")

    def reset(self) -> None:
        self.state = default_state()
        self._save()

    # ---------- 模拟时钟 ----------
    def advance_clock(self, minutes: int) -> List[str]:
        dt = datetime.strptime(self.state["sim_now"], "%Y-%m-%d %H:%M") + timedelta(minutes=minutes)
        new_now = dt.strftime("%Y-%m-%d %H:%M")
        # 跨天时重排当日计划
        old_date = self.state["sim_now"][:10]
        if new_now[:10] != old_date:
            meds = [Medication(**m) for m in self.state["medications"]]
            events = build_daily_schedule(meds, ScheduleProfile(**self.state["profile"]), new_now[:10])
        else:
            events = [DoseEvent(**e) for e in self.state["events"]]
        reminders = tick_events(events, new_now[11:16])
        self.state["events"] = [e.model_dump() for e in events]
        self.state["sim_now"] = new_now
        self.state["reminders_log"] = (self.state["reminders_log"] + reminders)[-30:]
        self._save()
        return reminders

    def set_clock(self, hhmm: str) -> None:
        parse_hhmm(hhmm)  # 校验
        self.state["sim_now"] = f"{self.state['sim_now'][:10]} {hhmm}"
        events = [DoseEvent(**e) for e in self.state["events"]]
        reminders = tick_events(events, hhmm)
        self.state["events"] = [e.model_dump() for e in events]
        self.state["reminders_log"] = (self.state["reminders_log"] + reminders)[-30:]
        self._save()

    # ---------- 药品确认 / 修改 ----------
    def _next_box_label(self, prefer: str = "") -> str:
        used = {m["box_label"] for m in self.state["medications"] if m["status"] == "active"}
        if prefer and prefer not in used:
            return prefer
        for lb in BOX_LABELS:
            if lb not in used:
                return lb
        return prefer or "白盒"

    def confirm_medication(self, data: MedicationInput, draft_id: Optional[str] = None) -> Dict:
        meds = [Medication(**m) for m in self.state["medications"]]
        existing_labels = {m.box_label for m in meds if m.status == "active"}
        label = data.box_label.strip() or next((lb for lb in BOX_LABELS if lb not in existing_labels), "白盒")
        med = Medication(
            id=f"m_{uuid.uuid4().hex[:8]}",
            name=data.name.strip(),
            box_label=label,
            ingredients=[x.strip() for x in data.ingredients if x.strip()],
            dose_amount=data.dose_amount,
            dose_unit=data.dose_unit.strip() or "粒",
            times_per_day=data.times_per_day,
            meal_relation=data.meal_relation,
            timing_rule=data.timing_rule,
            status="active",
            source_mode="confirmed",
            note=data.note,
        )
        meds.append(med)
        self.state["medications"] = [m.model_dump() for m in meds]
        if draft_id:
            self.state["pending_drafts"] = [d for d in self.state["pending_drafts"] if d["draft_id"] != draft_id]
        self._rebuild_schedule()
        self._save()
        return {"medication": med.model_dump(), "conflicts": find_active_medication_conflicts(meds)}

    def update_medication(self, med_id: str, data: MedicationInput) -> bool:
        meds = [Medication(**m) for m in self.state["medications"]]
        target = next((m for m in meds if m.id == med_id), None)
        if not target:
            return False
        target.name = data.name.strip()
        target.box_label = data.box_label.strip() or target.box_label
        target.ingredients = [x.strip() for x in data.ingredients if x.strip()]
        target.dose_amount = data.dose_amount
        target.dose_unit = data.dose_unit
        target.times_per_day = data.times_per_day
        target.meal_relation = data.meal_relation
        target.timing_rule = data.timing_rule
        target.note = data.note
        self.state["medications"] = [m.model_dump() for m in meds]
        self._rebuild_schedule()
        self._save()
        return True

    def archive_medication(self, med_id: str) -> bool:
        for m in self.state["medications"]:
            if m["id"] == med_id:
                m["status"] = "archived"
                self._rebuild_schedule()
                self._save()
                return True
        return False

    def update_profile(self, profile: ScheduleProfile) -> None:
        self.state["profile"] = profile.model_dump()
        self._rebuild_schedule()
        self._save()

    def _rebuild_schedule(self) -> None:
        """重排当天计划；保留已处理（已吃/漏服）的事件不改写。"""
        date_str = self.state["sim_now"][:10]
        profile = ScheduleProfile(**self.state["profile"])
        meds = [Medication(**m) for m in self.state["medications"] if m["status"] == "active"]
        old_events = [DoseEvent(**e) for e in self.state["events"] if e["id"].startswith(date_str)]
        handled = [e for e in old_events if e.state in ("taken", "missed")]
        old_by_id = {e.id: e for e in old_events}
        new_events = build_daily_schedule(meds, profile, date_str)
        # 未处理但用户手动顺延过的计划，保留其顺延后的时间与「已顺延」标记，不被新增药/改作息冲掉
        for e in new_events:
            prev = old_by_id.get(e.id)
            if prev and prev.postpone_used and prev.state not in ("taken", "missed"):
                e.planned_time = prev.planned_time
                e.day_offset = prev.day_offset
                e.postpone_used = True
                e.reminder_count = prev.reminder_count
                e.reminder_times = list(prev.reminder_times)
                e.action_log = list(prev.action_log)
        new_ids = {e.id for e in new_events}
        for h in handled:
            if h.id in new_ids:
                new_events = [e if e.id != h.id else h for e in new_events]
            else:
                # 原本已处理的槽位在新频次下被合并/移除时，仍保留在当天记录中，避免历史消失
                new_events.append(h)
        # 恢复模拟时钟对应的提醒状态，但不重复发「已处理」的提醒
        now_hhmm = self.state["sim_now"][11:16]
        untouched = [e for e in new_events if e.state not in ("taken", "missed")]
        tick_events(untouched, now_hhmm)
        new_events.sort(key=lambda e: (e.day_offset * 1440 + parse_hhmm(e.planned_time), e.id))
        self.state["events"] = [e.model_dump() for e in new_events]

    # ---------- 事件操作 ----------
    def act_on_event(self, event_id: str, action: str, actual_time: Optional[str] = None) -> List[str]:
        events = [DoseEvent(**e) for e in self.state["events"]]
        ev = next((e for e in events if e.id == event_id), None)
        if not ev:
            raise ValueError("找不到该服药计划条目")
        now_hhmm = self.state["sim_now"][11:16]
        apply_action(ev, action, now_hhmm, actual_time)
        self.state["events"] = [e.model_dump() for e in events]
        reminders = tick_events(events, now_hhmm)
        self.state["reminders_log"] = (self.state["reminders_log"] + reminders)[-30:]
        self._save()
        return reminders

    def elder_current_event(self) -> Optional[Dict]:
        """老人端只看当前最需要处理的一条：优先 due，其次最近一个 upcoming。"""
        events = [DoseEvent(**e) for e in self.state["events"]]
        dues = [e for e in events if e.state == "due"]
        if dues:
            return sorted(dues, key=lambda e: (e.day_offset, parse_hhmm(e.planned_time)))[0].model_dump()
        ups = [e for e in events if e.state == "upcoming"]
        if ups:
            return sorted(ups, key=lambda e: (e.day_offset, parse_hhmm(e.planned_time)))[0].model_dump()
        return None

    def snapshot(self) -> Dict:
        meds = [Medication(**m) for m in self.state["medications"]]
        return {
            "medications": self.state["medications"],
            "profile": self.state["profile"],
            "events": self.state["events"],
            "pending_drafts": self.state["pending_drafts"],
            "sim_now": self.state["sim_now"],
            "reminders_log": self.state["reminders_log"],
            "conflicts": find_active_medication_conflicts(meds),
            "elder_event": self.elder_current_event(),
        }
