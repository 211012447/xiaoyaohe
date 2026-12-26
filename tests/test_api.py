"""接口集成测试：确认入库触发查重、顺延限一次、时钟推进触发提醒、草稿不影响排程。"""

import pytest
from fastapi.testclient import TestClient

import app.store as store_mod
from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(store_mod, "STATE_PATH", tmp_path / "state.json")
    fresh = store_mod.Store()
    import app.main as main_mod
    monkeypatch.setattr(main_mod, "store", fresh)
    return TestClient(app)


def test_index_and_state_ok(client):
    r = client.get("/")
    assert r.status_code == 200 and "小药盒" in r.text
    s = client.get("/api/state").json()
    assert len(s["conflicts"]) == 0
    assert s["llm_status"]["mode_label"]


def test_confirm_seed_draft_triggers_ingredient_conflict(client):
    r = client.post("/api/confirm", json={
        "draft_id": "draft_seed_ganmaoling",
        "fields": {
            "name": "感冒灵颗粒（演示样例）", "box_label": "蓝盒",
            "ingredients": ["对乙酰氨基酚", "马来酸氯苯那敏", "咖啡因"],
            "dose_amount": 1, "dose_unit": "袋", "times_per_day": 3,
            "meal_relation": "after_meal", "timing_rule": "interval",
        },
    })
    assert r.status_code == 200
    body = r.json()
    assert len(body["conflicts"]) == 1
    s = client.get("/api/state").json()
    assert any("对乙酰氨基酚" in c["ingredient"] for c in s["conflicts"])


def test_extract_text_marks_local_engine_and_null_not_guessed(client):
    r = client.post("/api/extract/text", json={
        "text": "药品名称：布洛芬颗粒\n成份：布洛芬\n用法用量：口服，一次 1~2 袋，一日 3 次。",
        "prefer_llm": True,
    })
    assert r.status_code == 200
    b = r.json()
    assert b["engine"] == "local_rule"
    assert b["draft"]["dose_amount"] is None  # 区间剂量不猜测
    assert "dose_amount" in b["draft"]["missing_fields"]


def test_clock_advance_and_postpone_limit(client):
    s = client.get("/api/state").json()
    # 把时钟设到早上第一顿前 5 分钟
    client.post("/api/clock", json={"set_hhmm": "07:10"})
    s = client.post("/api/clock", json={"advance_minutes": 20}).json()  # 07:30 到点
    due_events = [e for e in s["events"] if e["state"] == "due"]
    assert len(due_events) >= 1
    ev_id = due_events[0]["id"]
    # 第一次顺延成功
    r1 = client.post("/api/events/action", json={"event_id": ev_id, "action": "postpone"})
    assert r1.status_code == 200
    # 推进到顺延后时间触发 due 后，再顺延应报错 400
    client.post("/api/clock", json={"advance_minutes": 31})
    r2 = client.post("/api/events/action", json={"event_id": ev_id, "action": "postpone"})
    assert r2.status_code == 400 and "一次" in r2.json()["detail"]


def test_image_upload_without_vision_key_is_explicitly_manual(client):
    r = client.post("/api/extract/image", files={"file": ("box.png", b"\x89PNG\r\n\x1a\nfake", "image/png")})
    assert r.status_code == 200
    b = r.json()
    assert b["engine"] == "manual"
    assert "未自动识别" in b["engine_label"]


def test_all_state_endpoints_return_full_fields(client):
    """回归测试：时钟/打卡/作息等接口也必须带 llm_status 与 eval_result，防止前端渲染崩溃。"""
    snap = client.get("/api/state").json()
    due_ev = next(e for e in snap["events"] if e["state"] == "due")
    responses = [
        client.post("/api/clock", json={"advance_minutes": 15}),
        client.post("/api/events/action", json={"event_id": due_ev["id"], "action": "taken_now"}),
        client.put("/api/profile", json=snap["profile"]),
        client.post("/api/reset"),
    ]
    for r in responses:
        assert r.status_code == 200
        body = r.json()
        assert "llm_status" in body and body["llm_status"].get("mode_label")
        assert "eval_result" in body
