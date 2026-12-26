"""FastAPI 接口层：小药盒（家庭用药提醒与成分重复核对）。"""

import json
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .extract import (
    extract_from_image_llm,
    extract_from_text_llm,
    extract_from_text_local,
    llm_config_status,
)
from .models import MedicationInput, ScheduleProfile
from .store import Store

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
EVAL_RESULT = ROOT / "eval" / "results" / "latest.json"

app = FastAPI(title="小药盒 API", description="家庭用药提醒与成分重复核对（固定流水线，非 Agent）")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

store = Store()


def _read_eval_result():
    try:
        return json.loads(EVAL_RESULT.read_text(encoding="utf-8")) if EVAL_RESULT.exists() else None
    except Exception:
        return None


def full_snapshot() -> dict:
    """所有返回状态的接口统一走这里，保证字段完整（含 llm_status、eval_result）。"""
    snap = store.snapshot()
    snap["llm_status"] = llm_config_status()
    snap["eval_result"] = _read_eval_result()
    return snap


class TextExtractRequest(BaseModel):
    text: str
    prefer_llm: bool = True


class ClockRequest(BaseModel):
    advance_minutes: Optional[int] = None
    set_hhmm: Optional[str] = None


class ConfirmRequest(BaseModel):
    fields: MedicationInput
    draft_id: Optional[str] = None


class EventActionRequest(BaseModel):
    event_id: str
    action: str
    actual_time: Optional[str] = None


SAMPLE_TEXTS = [
    {
        "label": "感冒灵颗粒（含对乙酰氨基酚）",
        "text": "【药品名称】通用名称：感冒灵颗粒\n【主要成份】三叉苦、金盏银盘、野菊花、岗梅、对乙酰氨基酚、马来酸氯苯那敏、咖啡因。辅料为蔗糖粉。\n【功能主治】解热镇痛。用于感冒引起的头痛、发热、鼻塞、流涕、咽痛。\n【用法用量】开水冲服，一次 1 袋，一日 3 次，饭后服。\n【规格】每袋含对乙酰氨基酚 0.2 克、马来酸氯苯那敏 4 毫克、咖啡因 4 毫克。",
    },
    {
        "label": "布洛芬缓释胶囊（12 小时一次）",
        "text": "【药品名称】通用名称：布洛芬缓释胶囊\n【成份】本品每粒含主要成份布洛芬 0.3 克。\n【用法用量】口服，成人一次 1 粒，一日 2 次（早晚各一次），饭后服用。\n【注意事项】对阿司匹林过敏者禁用。不得超量服用。",
    },
    {
        "label": "蒙脱石散（无饭前饭后标注）",
        "text": "药品名称：蒙脱石散\n成份：本品主要成份为蒙脱石。\n用法用量：口服，成人每次 1 袋（3 克），一日 3 次。将本品倒入半杯温开水（约 50 毫升）中混匀快速服完。\n注意事项：治疗急性腹泻时应注意纠正脱水。",
    },
]


@app.get("/")
def index():
    return FileResponse(
        str(STATIC_DIR / "index.html"),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )


@app.get("/api/samples")
def samples():
    return {"samples": SAMPLE_TEXTS}


@app.get("/api/state")
def get_state():
    return full_snapshot()


@app.post("/api/extract/text")
def extract_text(req: TextExtractRequest):
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="说明书文字不能为空")
    llm_ok = llm_config_status()["ready"] == "true"
    if req.prefer_llm and llm_ok:
        try:
            draft = extract_from_text_llm(req.text)
            return {"engine": "llm", "engine_label": f"大模型抽取（{llm_config_status()['model']}）", "draft": draft.model_dump(), "source_text": req.text}
        except Exception as e:
            # 大模型调用失败时明确报错信息，并标注本次降级为本地规则
            draft = extract_from_text_local(req.text)
            return {
                "engine": "local_rule", "engine_label": "本地规则解析（大模型调用失败已降级）",
                "warning": str(e)[:200], "draft": draft.model_dump(), "source_text": req.text,
            }
    draft = extract_from_text_local(req.text)
    return {"engine": "local_rule", "engine_label": "本地规则解析（未调用大模型）", "draft": draft.model_dump(), "source_text": req.text}


@app.post("/api/extract/image")
async def extract_image(file: UploadFile = File(...)):
    content = await file.read()
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="图片不能超过 10MB")
    mime = file.content_type or "image/jpeg"
    if not mime.startswith("image/"):
        raise HTTPException(status_code=400, detail="请上传图片文件")
    if llm_config_status()["ready"] == "true":
        try:
            draft = extract_from_image_llm(content, mime)
            return {"engine": "llm_vision", "engine_label": "视觉模型抽取", "draft": draft.model_dump(), "has_preview": True}
        except Exception as e:
            return {
                "engine": "manual", "engine_label": "视觉模型调用失败，请人工核对填写",
                "warning": str(e)[:200], "draft": {}, "has_preview": True,
            }
    # 无视觉模型时：不伪造识别结果，返回空草稿并明确标注由人工对照图片填写
    return {
        "engine": "manual", "engine_label": "图片人工核对录入（未配置视觉模型，未自动识别）",
        "draft": {}, "has_preview": True,
    }


@app.post("/api/confirm")
def confirm(req: ConfirmRequest):
    if not req.fields.name.strip():
        raise HTTPException(status_code=400, detail="药品名称不能为空")
    result = store.confirm_medication(req.fields, req.draft_id)
    return result


@app.delete("/api/drafts/{draft_id}")
def delete_draft(draft_id: str):
    before = len(store.state["pending_drafts"])
    store.state["pending_drafts"] = [d for d in store.state["pending_drafts"] if d["draft_id"] != draft_id]
    if len(store.state["pending_drafts"]) == before:
        raise HTTPException(status_code=404, detail="草稿不存在")
    store._save()
    return full_snapshot()


@app.put("/api/medications/{med_id}")
def update_med(med_id: str, fields: MedicationInput):
    if not store.update_medication(med_id, fields):
        raise HTTPException(status_code=404, detail="药品不存在")
    return full_snapshot()


@app.delete("/api/medications/{med_id}")
def archive_med(med_id: str):
    if not store.archive_medication(med_id):
        raise HTTPException(status_code=404, detail="药品不存在")
    return full_snapshot()


@app.put("/api/profile")
def update_profile(profile: ScheduleProfile):
    store.update_profile(profile)
    return full_snapshot()


@app.post("/api/events/action")
def event_action(req: EventActionRequest):
    try:
        store.act_on_event(req.event_id, req.action, req.actual_time)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return full_snapshot()


@app.post("/api/clock")
def clock(req: ClockRequest):
    try:
        if req.set_hhmm:
            store.set_clock(req.set_hhmm)
        elif req.advance_minutes is not None:
            store.advance_clock(req.advance_minutes)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return full_snapshot()


@app.post("/api/reset")
def reset():
    store.reset()
    return full_snapshot()
