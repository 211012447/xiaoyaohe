"""排程规则与漏服状态机（纯代码实现，可脱离服务单独测试）。

规则约定（与简历口径一致）：
- 「按间隔」模式：从起床后首剂时间起算，按固定小时间隔排（1 次/天=24h、2 次=12h、3 次=8h、4 次=6h）。
  首剂锚点：饭后 = 起床后 30 分钟；饭前 = 起床时刻；无特别要求 = 起床后 15 分钟。后续剂量不随午晚餐时间变动。
- 「按三餐」模式：挂到早（起床）、午、晚三餐时间点上；第 4 次固定挂睡前 15 分钟。
  饭后偏移 +15 分钟、饭前偏移 -30 分钟、无要求偏移 0 分钟。
- 修改晚餐时间只影响「按三餐」模式下的晚餐剂量（以及依赖晚餐的位置），不影响「按间隔」模式的药品。
- 漏服状态机：到点发第 1 次提醒；超过 15 分钟未打卡只补 1 次提醒；用户三选一：
  taken_now（记已吃、记实际时间）/ take_actual（记指定实际时间）/ mark_missed（记漏服）/ postpone（顺延 30 分钟，限一次）。
"""

from datetime import datetime, timedelta
from typing import List, Tuple

from .models import DoseEvent, Medication, ScheduleProfile

INTERVAL_HOURS_BY_FREQ = {1: 24, 2: 12, 3: 8, 4: 6}


def parse_hhmm(s: str) -> int:
    parts = s.strip().split(":")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"非法时间: {s}")
    return h * 60 + m


def fmt_hhmm(minutes: int) -> str:
    minutes = int(minutes) % (24 * 60)
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _rel_offset(meal_relation: str) -> int:
    return {"after_meal": 15, "before_meal": -30, "none": 0}[meal_relation]


def compute_times(med: Medication, profile: ScheduleProfile) -> List[Tuple[str, str]]:
    """返回 [(HH:MM, 时段说明)]，已排序。"""
    n = med.times_per_day
    if n not in INTERVAL_HOURS_BY_FREQ:
        raise ValueError(f"每日次数仅支持 1-4 次，收到: {n}")

    if med.timing_rule == "interval":
        first_offset = {"after_meal": 30, "before_meal": 0, "none": 15}[med.meal_relation]
        first = parse_hhmm(profile.wake_time) + first_offset
        step = INTERVAL_HOURS_BY_FREQ[n] * 60
        labels = {1: "首剂", 2: "第 2 次", 3: "第 3 次", 4: "第 4 次"}
        # 保持服药先后顺序（第 1 -> 第 n 次），跨午夜不循环重排到清晨之前
        result = [(fmt_hhmm(first + k * step), f"{labels.get(k + 1, f'第{k+1}次')}（按间隔）") for k in range(n)]
        return result

    # timing_rule == 'meals'
    rel = med.meal_relation
    rel_suffix = {"after_meal": "后", "before_meal": "前", "none": "时段"}[rel]
    morning = parse_hhmm(profile.wake_time) + _rel_offset(rel)
    lunch = parse_hhmm(profile.lunch_time) + _rel_offset(rel)
    dinner = parse_hhmm(profile.dinner_time) + _rel_offset(rel)
    bedtime = parse_hhmm(profile.sleep_time) - 15
    pool = [(morning, f"早餐{rel_suffix}"), (lunch, f"午餐{rel_suffix}"), (dinner, f"晚餐{rel_suffix}")]
    if n == 1:
        out = [pool[0]]
    elif n == 2:
        out = [pool[0], pool[2]]
    elif n == 3:
        out = pool[:3]
    else:  # n == 4
        out = pool + [(bedtime, "睡前")]
    return sorted([(fmt_hhmm(t), label) for t, label in out], key=lambda x: x[0])


def build_daily_schedule(
    meds: List[Medication],
    profile: ScheduleProfile,
    date_str: str,
) -> List[DoseEvent]:
    """为所有 status == 'active' 的药品生成当日计划；pending 药品一律不排程。"""
    events: List[DoseEvent] = []
    for med in meds:
        if med.status != "active":
            continue
        times = compute_times(med, profile)
        # 计算首剂绝对分钟锚点，用于排序时把「次日」排在当天各顿之后
        base_times_min = [parse_hhmm(h) for h, _ in times]
        anchor_abs = base_times_min[0]
        for seq, (hhmm, label) in enumerate(times):
            raw_min = parse_hhmm(hhmm)
            abs_min = raw_min if seq == 0 else max(raw_min, anchor_abs + seq * INTERVAL_HOURS_BY_FREQ[med.times_per_day] * 60 - INTERVAL_HOURS_BY_FREQ[med.times_per_day]*60)
            if med.timing_rule == "interval":
                first_off = {"after_meal": 30, "before_meal": 0, "none": 15}[med.meal_relation]
                first_abs = parse_hhmm(profile.wake_time) + first_off
                abs_min = first_abs + seq * INTERVAL_HOURS_BY_FREQ[med.times_per_day] * 60
            else:
                abs_min = raw_min
            day_offset = 1 if abs_min >= 1440 else 0
            display_label = ("次日·" + label) if day_offset else label
            dose_label = f"{int(med.dose_amount) if float(med.dose_amount).is_integer() else med.dose_amount} {med.dose_unit}"
            events.append(DoseEvent(
                id=f"{date_str}_{med.id}_{seq + 1}",
                med_id=med.id,
                med_name=med.name,
                box_label=med.box_label,
                ingredients=list(med.ingredients),
                dose_text=dose_label,
                relation_label=display_label,
                planned_time=hhmm,
                day_offset=day_offset,
            ))
            events[-1].__dict__["_sort_abs"] = abs_min
    # 挂临时排序键（不写入模型字段）
    events.sort(key=lambda e: (e.__dict__.get("_sort_abs", parse_hhmm(e.planned_time)), e.id))
    for e in events:
        e.__dict__.pop("_sort_abs", None)
    return events


def tick_events(events: List[DoseEvent], now_hhmm: str) -> List[str]:
    """推进时间，更新到点与补提醒状态。返回本次新触发的提醒文案列表。"""
    now_min = parse_hhmm(now_hhmm)
    new_reminders: List[str] = []
    for ev in events:
        if ev.state in ("taken", "missed"):
            continue
        planned_min = parse_hhmm(ev.planned_time) + getattr(ev, "day_offset", 0) * 1440
        if now_min >= planned_min:
            if ev.reminder_count == 0 or ev.state == "upcoming":
                ev.state = "due"
                ev.reminder_count = 1
                ev.reminder_times.append(now_hhmm if now_min > planned_min else ev.planned_time)
                new_reminders.append(f"{ev.planned_time} 服药提醒：{ev.box_label or ev.med_name} {ev.dose_text}")
            elif ev.reminder_count == 1 and not ev.postpone_used and (now_min - planned_min) >= 15:
                ev.reminder_count = 2
                ev.reminder_times.append(now_hhmm)
                new_reminders.append(f"补一次提醒（15 分钟未打卡）：{ev.box_label or ev.med_name} {ev.dose_text}")
            elif ev.reminder_count == 1 and ev.postpone_used and (now_min - planned_min) >= 15:
                # 顺延后的那一次也只补提醒一次
                ev.reminder_count = 2
                ev.reminder_times.append(now_hhmm)
                new_reminders.append(f"补一次提醒（顺延后仍未打卡）：{ev.box_label or ev.med_name} {ev.dose_text}")
        elif now_min < planned_min and ev.state == "upcoming":
            continue
    return new_reminders


def apply_action(ev: DoseEvent, action: str, now_hhmm: str, actual_time: str | None = None) -> None:
    """执行三选一/打卡操作；非法操作抛出 ValueError。"""
    now_min = parse_hhmm(now_hhmm)
    if action == "taken_now":
        if ev.state not in ("due", "upcoming"):
            raise ValueError("该次服药已处理，不能重复打卡")
        ev.state = "taken"
        ev.actual_time = now_hhmm
        ev.action_log.append(f"{now_hhmm} 点击已吃（实际时间 {now_hhmm}）")
    elif action == "take_actual":
        if ev.state != "due":
            raise ValueError("仅「待确认」状态的服药可补记实际时间")
        at = actual_time or now_hhmm
        at_min = parse_hhmm(at)
        if at_min > now_min:
            raise ValueError("实际服药时间不能晚于当前时间")
        ev.state = "taken"
        ev.actual_time = at
        ev.action_log.append(f"{now_hhmm} 补记已吃（实际时间 {at}）")
    elif action == "mark_missed":
        if ev.state != "due":
            raise ValueError("仅「待确认」状态的服药可记为漏服")
        ev.state = "missed"
        ev.action_log.append(f"{now_hhmm} 记为漏服")
    elif action == "postpone":
        if ev.state != "due":
            raise ValueError("仅「待确认」状态的服药可顺延")
        if ev.postpone_used:
            raise ValueError("顺延仅限一次，请在三项选择中处理（记已吃或记漏服）")
        old_planned = ev.planned_time
        new_abs = max(now_min, parse_hhmm(old_planned) + getattr(ev, "day_offset", 0) * 1440) + 30
        ev.day_offset = 1 if new_abs >= 1440 else 0
        ev.planned_time = fmt_hhmm(new_abs)
        ev.postpone_used = True
        ev.reminder_count = 0
        ev.state = "upcoming"
        ev.action_log.append(f"{now_hhmm} 顺延 30 分钟（原计划 {old_planned} -> {ev.planned_time}）")
    else:
        raise ValueError(f"未知操作: {action}")
