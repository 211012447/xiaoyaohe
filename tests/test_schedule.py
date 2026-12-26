"""排程规则与漏服状态机单元测试（纯代码规则验证）。"""

import pytest

from app.models import Medication, ScheduleProfile
from app.schedule import (
    apply_action,
    build_daily_schedule,
    compute_times,
    tick_events,
)


@pytest.fixture
def profile():
    return ScheduleProfile(wake_time="07:00", lunch_time="12:00", dinner_time="18:00", sleep_time="22:30")


def make_med(**kw):
    base = dict(id="m1", name="测试药", ingredients=["布洛芬"], dose_amount=1, dose_unit="粒",
                times_per_day=3, meal_relation="after_meal", timing_rule="interval", status="active")
    base.update(kw)
    return Medication(**base)


# ---------- 按间隔模式 ----------
def test_interval_1_time(profile):
    times = compute_times(make_med(times_per_day=1), profile)
    assert [t for t, _ in times] == ["07:30"]


def test_interval_2_times_is_12h_apart(profile):
    times = [t for t, _ in compute_times(make_med(times_per_day=2), profile)]
    assert times == ["07:30", "19:30"]


def test_interval_3_times_is_8h_apart(profile):
    times = [t for t, _ in compute_times(make_med(times_per_day=3), profile)]
    assert times == ["07:30", "15:30", "23:30"]


def test_interval_4_times_is_6h_apart(profile):
    times = [t for t, _ in compute_times(make_med(times_per_day=4), profile)]
    assert times == ["07:30", "13:30", "19:30", "01:30"]


def test_before_meal_first_anchor_at_wake(profile):
    times = [t for t, _ in compute_times(make_med(meal_relation="before_meal"), profile)]
    assert times[0] == "07:00"


# ---------- 按三餐模式 ----------
def test_meals_3_times_after_meal(profile):
    times = [t for t, _ in compute_times(make_med(timing_rule="meals"), profile)]
    assert times == ["07:15", "12:15", "18:15"]


def test_meals_2_times_skips_lunch(profile):
    times = [t for t, _ in compute_times(make_med(timing_rule="meals", times_per_day=2), profile)]
    assert times == ["07:15", "18:15"]


def test_meals_1_time_is_morning_only(profile):
    times = [t for t, _ in compute_times(make_med(timing_rule="meals", times_per_day=1), profile)]
    assert times == ["07:15"]


def test_meals_4_times_includes_bedtime(profile):
    times = [t for t, _ in compute_times(make_med(timing_rule="meals", times_per_day=4), profile)]
    assert times[-1] == "22:15"


def test_meals_before_meal_offset_minus_30(profile):
    times = [t for t, _ in compute_times(make_med(timing_rule="meals", meal_relation="before_meal"), profile)]
    assert times == ["06:30", "11:30", "17:30"]


# ---------- 改作息只挪对应剂量（简历核心机制） ----------
def test_change_dinner_only_shifts_dinner_slot_in_meals_rule(profile):
    med = make_med(timing_rule="meals", times_per_day=3)
    before = [t for t, _ in compute_times(med, profile)]
    p2 = profile.model_copy(update={"dinner_time": "19:30"})
    after = [t for t, _ in compute_times(med, p2)]
    assert before[:2] == after[:2]
    assert after[2] == "19:45"


def test_change_dinner_does_not_affect_interval_rule(profile):
    med = make_med(timing_rule="interval", times_per_day=3)
    before = compute_times(med, profile)
    p2 = profile.model_copy(update={"dinner_time": "21:00", "lunch_time": "14:00"})
    after = compute_times(med, p2)
    assert before == after


def test_change_wake_time_shifts_interval_anchor(profile):
    med = make_med(timing_rule="interval")
    p2 = profile.model_copy(update={"wake_time": "08:00"})
    assert compute_times(med, p2)[0][0] == "08:30"


def test_invalid_times_per_day_rejected(profile):
    with pytest.raises(ValueError):
        compute_times(make_med(times_per_day=5), profile)


# ---------- 排程范围：pending 不进排程 ----------
def test_pending_medication_never_scheduled(profile):
    meds = [make_med(id="a", status="pending"), make_med(id="b", status="active", box_label="白盒")]
    events = build_daily_schedule(meds, profile, "2026-12-26")
    assert all(e.med_id == "b" for e in events)
    assert len(events) == 3


def test_archived_medication_never_scheduled(profile):
    meds = [make_med(id="a", status="archived")]
    assert build_daily_schedule(meds, profile, "2026-12-26") == []


# ---------- 漏服状态机 ----------
def test_tick_sends_first_reminder_on_time(profile):
    evs = build_daily_schedule([make_med()], profile, "2026-12-26")
    msgs = tick_events(evs, "07:30")
    assert evs[0].state == "due" and evs[0].reminder_count == 1
    assert len(msgs) == 1


def test_no_supplement_before_15_minutes(profile):
    evs = build_daily_schedule([make_med()], profile, "2026-12-26")
    tick_events(evs, "07:30")
    msgs = tick_events(evs, "07:44")
    assert msgs == [] and evs[0].reminder_count == 1


def test_supplement_reminder_only_once_after_15_minutes(profile):
    evs = build_daily_schedule([make_med()], profile, "2026-12-26")
    tick_events(evs, "07:30")
    m1 = tick_events(evs, "07:45")
    m2 = tick_events(evs, "07:50")
    m3 = tick_events(evs, "08:05")
    assert len(m1) == 1 and m2 == [] and m3 == []
    assert evs[0].reminder_count == 2


def test_action_taken_now_records_actual_time(profile):
    evs = build_daily_schedule([make_med()], profile, "2026-12-26")
    tick_events(evs, "07:31")
    apply_action(evs[0], "taken_now", "07:35")
    assert evs[0].state == "taken" and evs[0].actual_time == "07:35"


def test_action_take_actual_rejects_future_time(profile):
    evs = build_daily_schedule([make_med()], profile, "2026-12-26")
    tick_events(evs, "07:31")
    with pytest.raises(ValueError):
        apply_action(evs[0], "take_actual", "07:35", actual_time="08:00")
    apply_action(evs[0], "take_actual", "07:35", actual_time="07:20")
    assert evs[0].actual_time == "07:20"


def test_action_mark_missed(profile):
    evs = build_daily_schedule([make_med()], profile, "2026-12-26")
    tick_events(evs, "07:31")
    apply_action(evs[0], "mark_missed", "08:00")
    assert evs[0].state == "missed"
    with pytest.raises(ValueError):
        apply_action(evs[0], "taken_now", "08:10")


def test_postpone_only_allowed_once(profile):
    evs = build_daily_schedule([make_med()], profile, "2026-12-26")
    tick_events(evs, "07:31")
    apply_action(evs[0], "postpone", "07:32")
    assert evs[0].postpone_used is True and evs[0].planned_time == "08:02"
    tick_events(evs, "08:02")
    with pytest.raises(ValueError):
        apply_action(evs[0], "postpone", "08:03")


def test_postpone_then_can_mark_taken_or_missed(profile):
    evs = build_daily_schedule([make_med()], profile, "2026-12-26")
    tick_events(evs, "07:31")
    apply_action(evs[0], "postpone", "07:32")
    tick_events(evs, "08:02")
    apply_action(evs[0], "mark_missed", "08:05")
    assert evs[0].state == "missed"
