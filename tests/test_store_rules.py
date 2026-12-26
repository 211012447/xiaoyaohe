"""跨模块业务规则测试：人工确认才生效、改作息不改历史、成分查重联动。"""

import pytest

from app.models import MedicationInput, ScheduleProfile
from app.store import Store


@pytest.fixture
def fresh_store(tmp_path, monkeypatch):
    import app.store as store_mod
    monkeypatch.setattr(store_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(store_mod, "STATE_PATH", tmp_path / "state.json")
    return Store()


def test_confirm_pending_then_schedules(fresh_store):
    st = fresh_store
    # 预置的感冒灵草稿在未确认前不在今日时间表里
    assert all(e["med_id"] != "draft_seed_ganmaoling" for e in st.state["events"])
    pending_before = [m for m in st.state["medications"] if m["status"] == "pending"]
    assert len(pending_before) == 0
    ev_count_before = len(st.state["events"])
    res = st.confirm_medication(MedicationInput(
        name="感冒灵颗粒（演示样例）", box_label="蓝盒",
        ingredients=["对乙酰氨基酚", "马来酸氯苯那敏", "咖啡因"],
        dose_amount=1, dose_unit="袋", times_per_day=3, meal_relation="after_meal",
    ), draft_id="draft_seed_ganmaoling")
    assert len(st.state["events"]) == ev_count_before + 3
    assert len(res["conflicts"]) == 1  # 与白盒对乙酰氨基酚片冲突


def test_changing_profile_preserves_taken_records(fresh_store):
    st = fresh_store
    first_ev = st.state["events"][0]
    st.act_on_event(first_ev["id"], "taken_now")
    old_actual = st.state["events"][0]["actual_time"]
    st.update_profile(ScheduleProfile(wake_time="06:30", lunch_time="12:30", dinner_time="19:30", sleep_time="23:00"))
    kept = [e for e in st.state["events"] if e["id"] == first_ev["id"]][0]
    assert kept["state"] == "taken" and kept["actual_time"] == old_actual


def test_update_profile_meals_only_moves_dinner_slot(fresh_store):
    st = fresh_store
    st.confirm_medication(MedicationInput(
        name="三餐药", box_label="绿盒", ingredients=["蒙脱石"], dose_amount=1, dose_unit="袋",
        times_per_day=3, meal_relation="after_meal", timing_rule="meals",
    ))
    meals_evs = sorted([e for e in st.state["events"] if e["med_name"] == "三餐药"], key=lambda e: e["id"])
    before_times = [e["planned_time"] for e in meals_evs]
    st.update_profile(ScheduleProfile(wake_time="07:00", lunch_time="12:00", dinner_time="19:00", sleep_time="22:30"))
    meals_evs2 = sorted([e for e in st.state["events"] if e["med_name"] == "三餐药"], key=lambda e: e["id"])
    after_times = [e["planned_time"] for e in meals_evs2]
    assert before_times[:2] == after_times[:2]
    assert after_times[2] == "19:15"
