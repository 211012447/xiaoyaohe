"""说明书信息抽取层。

两种引擎：
1. LLM 抽取（llm）：通过环境变量配置 OpenAI 兼容或 Anthropic 兼容接口；支持文本与图片（视觉模型）。
2. 本地规则解析（local_rule）：正则/规则解析说明书文字，用于无 API Key 时的本地演示与测试。
   结果会明确标注 engine = 'local_rule'，前端提示「本地规则解析（未调用大模型）」，绝不冒充模型效果。

两种引擎的产物都只是 MedicationDraft（status=pending），必须经过人工确认才生效入库。
"""

import base64
import json
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import httpx

from .ingredients import INGREDIENT_ALIASES, normalize_list
from .models import MedicationDraft

# 加载项目根目录下的 .env（若存在）
_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
if _ENV_PATH.exists():
    for _line in _ENV_PATH.read_text(encoding="utf-8").splitlines():
        if "=" in _line and not _line.strip().startswith("#"):
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

EXTRACT_SYSTEM_PROMPT = """你是药品说明书信息抽取助手。请从用户给出的药品说明书或药盒文字中抽取字段，只返回 JSON，不要输出任何医学建议或用药判断。

字段要求：
- name: 药品通用名（去掉厂家、品牌、规格包装描述，如「感冒灵颗粒」或「复方氨酚烷胺片」）。
- ingredients: 有效成分名称列表。只取有效成分（或主要成份），去掉含量数字（如「对乙酰氨基酚 200mg」写成「对乙酰氨基酚」）；复方药若只写商品复名且未列明细，可保留复名；未提及则返回空列表 []。
- dose_amount: 每次服用数量（数字），例如「一次 1 粒」「每次一片」「1~2 片」取最小推荐常规起始量之外的字段时，若为范围请把范围写入 dose_note 并在 dose_amount 取区间下限，同时在 missing_fields 提示人工核对。若说明书未写明每次具体数量（如写「遵医嘱」），dose_amount 必须为 null，绝不猜测。
- dose_unit: 计量单位（粒、片、袋、支、毫升等，与原文一致）。
- times_per_day: 每日次数整数，如「一日三次」「一日 3 次」-> 3；「必要时服」「遵医嘱」无法确定 -> null。
- meal_relation: 「饭后/餐后/饭后半小时」-> "after_meal"；「饭前/餐前/空腹」-> "before_meal"；未写明或随餐未特别说明 -> "none"。

JSON 格式（严格遵守键名）：
{"name": "...", "ingredients": ["..."], "dose_amount": 1, "dose_unit": "粒", "times_per_day": 3, "meal_relation": "after_meal", "frequency_note": "原文中的用法用量原句"}"""

_CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_UNIT_WORDS = "片|粒|袋|支|丸|包|瓶|毫升|ml|克|g|胶囊粒"
# 常见剂型词 -> 默认单位提示（用于未写单位但剂型是颗粒/片剂等情形，仍保留在 missing_fields 提醒确认）
_FORM_UNIT = {"片": "片", "胶囊": "粒", "颗粒": "袋", "颗粒剂": "袋", "丸": "丸", "口服液": "支", "注射液": "支"}


def _cn_to_int(token: str) -> Optional[int]:
    token = token.strip()
    if token.isdigit():
        return int(token)
    if token in _CN_NUM:
        return _CN_NUM[token]
    if token.startswith("十") and len(token) == 2:
        return 10 + _CN_NUM.get(token[1], 0)
    if token.endswith("十") and len(token) == 2:
        return _CN_NUM.get(token[0], 0) * 10
    return None


def _detect_times_per_day(text: str) -> Optional[int]:
    m = re.search(r"(?:一日|每日)\s*([0-9一二三四五六七八九十两]+)\s*次", text)
    if m:
        return _cn_to_int(m.group(1))
    m = re.search(r"(?:tid|TID|q\.d\.?|bid|BID)", text)
    if m:
        t = m.group(0).lower().replace(".", "")
        return {"tid": 3, "bid": 2, "qd": 1}.get(t)
    if "早晚" in text or "早晚各" in text:
        return 2
    return None


def _detect_meal_relation(text: str) -> str:
    if re.search(r"饭后|餐后|饭后半小时|饭后服", text):
        return "after_meal"
    if re.search(r"饭前|餐前|空腹|饭前半小时", text):
        return "before_meal"
    return "none"


def _detect_dose(text: str, med_name: str) -> Tuple[Optional[float], str, bool]:
    """返回 (dose_amount, unit, need_review_flag)。范围或模糊剂量标 need_review=True。"""
    # 优先匹配「每次/一次 X 单位」
    m = re.search(rf"(?:每次|一次)\s*(?:服|口服|冲服|含服|用)?\s*([0-9]+(?:\.[0-9]+)?|[一二两三四五六七八九十半]+)\s*~?\s*([0-9]+(?:\.[0-9]+)?|[一二两三四五六七八九十半]+)?\s*({_UNIT_WORDS})?", text)
    need_review = False
    if m:
        raw_amt = m.group(1)
        amt = 0.5 if raw_amt == "半" else float(_cn_to_int(raw_amt) or 0)
        if m.group(2):
            need_review = True  # 区间剂量必须人工确认
        unit = m.group(3) or _FORM_UNIT.get("片")
        if not m.group(3):
            need_review = True
            for k, u in _FORM_UNIT.items():
                if k in med_name:
                    unit = u
                    need_review = False
                    break
        if unit == "ml":
            unit = "毫升"
        return amt, unit, need_review

    m2 = re.search(rf"(\d+(?:\.\d+)?)\s*({_UNIT_WORDS})\s*[，,]?\s*(?:一日|每日)", text)
    if m2:
        unit = m2.group(2)
        return float(m2.group(1)), ("毫升" if unit == "ml" else unit), False
    return None, ("粒" if "胶囊" in med_name else "片"), True


def _extract_ingredients_local(text: str, name: str) -> List[str]:
    seg = text
    for marker in ("主要成份", "主要成分", "成份", "成分", "含"):
        idx = text.find(marker)
        if idx != -1:
            seg = text[idx:]
            break
    found: List[str] = []
    # 对别名表做全文扫描（处理复方药多个成分）
    for std_name, aliases in INGREDIENT_ALIASES.items():
        for a in aliases:
            if len(a) >= 2 and a.lower() in seg.lower():
                if std_name not in found:
                    found.append(std_name)
                break
    # 如果找到的是「氨咖黄敏」且文本同时列出了对乙酰氨基酚等明细，则移除笼统复方名
    if len(found) > 1 and "氨咖黄敏" in found:
        found.remove("氨咖黄敏")
    return found


def extract_from_text_local_v1(text: str) -> MedicationDraft:
    """本地规则解析：确定字段提取，不确定字段留空并标进 missing_fields。"""
    text = (text or "").strip()
    # 药名：优先【药品名称】/「药品名称：」后内容
    name = ""
    m = re.search(r"(?:通用名称|药品名称|品名)\s*[】：:\]]?\s*([^\n，。；;（(]{2,20})", text)
    if m:
        name = m.group(1).strip()
    else:
        first_line = text.splitlines()[0] if text else ""
        first_line = re.sub(r"^\s*药品[:：]?\s*", "", first_line).strip()
        name = re.split(r"[\n，。；;（(【]", first_line)[0].strip()[:20] if first_line else ""
    # 去掉品牌名前缀（粗略：保留常见剂型后缀前的通用部分）
    name = re.sub(r"（.*?）", "", name).strip()

    dose_amount, dose_unit, dose_review = _detect_dose(text, name)
    times_per_day = _detect_times_per_day(text)
    meal_relation = _detect_meal_relation(text)
    ingredients = _extract_ingredients_local(text, name)

    freq_m = re.search(r"(?:用法用量|用法与用量)[：:】\s]*([^\n]+)", text)
    frequency_note = freq_m.group(1).strip()[:60] if freq_m else (text[:60] if text else "")

    missing: List[str] = []
    if not name:
        missing.append("name")
    if not ingredients:
        missing.append("ingredients")
    if dose_amount is None or dose_review:
        missing.append("dose_amount")
    if times_per_day is None:
        missing.append("times_per_day")
    if meal_relation == "none" and not re.search(r"饭前|饭后|餐前|餐后|空腹", text):
        missing.append("meal_relation")

    return MedicationDraft(
        name=name,
        box_label="",
        ingredients=ingredients,
        dose_amount=dose_amount,
        dose_unit=dose_unit,
        times_per_day=times_per_day,
        meal_relation=meal_relation,  # type: ignore[arg-type]
        frequency_note=frequency_note,
        missing_fields=missing,
    )


def _draft_from_llm_json(data: Dict) -> MedicationDraft:
    name = str(data.get("name") or "").strip()
    ingredients = normalize_list([str(x) for x in (data.get("ingredients") or [])])
    dose_amount = data.get("dose_amount")
    try:
        dose_amount = float(dose_amount) if dose_amount is not None else None
    except (TypeError, ValueError):
        dose_amount = None
    dose_unit = str(data.get("dose_unit") or "粒").strip()
    times_per_day = data.get("times_per_day")
    try:
        times_per_day = int(times_per_day) if times_per_day is not None else None
    except (TypeError, ValueError):
        times_per_day = None
    meal_relation = data.get("meal_relation") or "none"
    if meal_relation not in ("before_meal", "after_meal", "none"):
        meal_relation = "none"
    frequency_note = str(data.get("frequency_note") or "")[:80]

    missing = []
    if not name:
        missing.append("name")
    if not ingredients:
        missing.append("ingredients")
    if dose_amount is None:
        missing.append("dose_amount")
    if times_per_day is None:
        missing.append("times_per_day")

    return MedicationDraft(
        name=name, ingredients=ingredients, dose_amount=dose_amount, dose_unit=dose_unit,
        times_per_day=times_per_day, meal_relation=meal_relation,  # type: ignore[arg-type]
        frequency_note=frequency_note, missing_fields=missing,
    )


def llm_config_status() -> Dict[str, str]:
    provider = os.environ.get("LLM_PROVIDER", "openai").lower()
    base_url = os.environ.get("LLM_BASE_URL", "").rstrip("/")
    api_key = os.environ.get("LLM_API_KEY", "")
    model = os.environ.get("LLM_MODEL", "")
    vision_model = os.environ.get("VISION_MODEL") or model
    ready = bool(api_key and base_url and model)
    return {
        "provider": provider, "base_url": base_url, "model": model,
        "vision_model": vision_model, "ready": "true" if ready else "false",
        "mode_label": f"大模型抽取（{model}）" if ready else "本地规则解析（未调用大模型）",
    }


def _call_llm(system_prompt: str, user_text: str, image_b64: Optional[str] = None, mime: str = "image/jpeg") -> Dict:
    cfg = llm_config_status()
    if cfg["ready"] != "true":
        raise RuntimeError("未配置有效 LLM_API_KEY，请在 .env 填写后再使用大模型抽取")
    provider = cfg["provider"]
    headers = {}
    if provider == "anthropic":
        model = cfg["model"] if image_b64 is None else cfg["vision_model"]
        headers = {"x-api-key": cfg["api_key"] if "api_key" in cfg else os.environ.get("LLM_API_KEY", ""),
                   "anthropic-version": "2023-06-01", "content-type": "application/json"}
        content = [{"type": "text", "text": user_text}]
        if image_b64:
            content.insert(0, {"type": "image", "source": {"type": "base64", "media_type": mime, "data": image_b64}})
        payload = {"model": model, "max_tokens": 800, "system": system_prompt, "messages": [{"role": "user", "content": content}]}
        r = httpx.post(f"{cfg['base_url']}/v1/messages", headers=headers, json=payload, timeout=60)
        r.raise_for_status()
        body = r.json()
        raw = "".join(b.get("text", "") for b in body.get("content", []) if b.get("type") == "text")
    else:
        model = cfg["model"] if image_b64 is None else cfg["vision_model"]
        headers = {"Authorization": f"Bearer {os.environ.get('LLM_API_KEY', '')}", "content-type": "application/json"}
        content = [{"type": "text", "text": user_text}]
        if image_b64:
            content.insert(0, {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{image_b64}"}})
        payload = {
            "model": model, "temperature": 0.1,
            "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": content}],
            "response_format": {"type": "json_object"},
        }
        r = httpx.post(f"{cfg['base_url']}/chat/completions", headers=headers, json=payload, timeout=60)
        r.raise_for_status()
        raw = r.json()["choices"][0]["message"]["content"]

    m = re.search(r"\{.*\}", raw, flags=re.S)
    if not m:
        raise ValueError("大模型未返回有效 JSON")
    return json.loads(m.group(0))


def extract_from_text_llm(text: str) -> MedicationDraft:
    data = _call_llm(EXTRACT_SYSTEM_PROMPT, f"请抽取以下药品说明书文字中的字段：\n\n{text}")
    return _draft_from_llm_json(data)


def extract_from_image_llm(image_bytes: bytes, mime: str) -> MedicationDraft:
    b64 = base64.b64encode(image_bytes).decode("ascii")
    data = _call_llm(EXTRACT_SYSTEM_PROMPT, "请识别图片中药盒或药品说明书的文字并抽取字段，看不清的粒数/成分留空或空列表，不要猜测。", image_b64=b64, mime=mime)
    return _draft_from_llm_json(data)


# ---------------- v2：根据第 1 轮 badcase 归纳的通用规则改进 ----------------
_CN_NUM_V2 = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_UNIT_RE_V2 = r"(片|粒|袋|支|丸|包|瓶|毫升|ml|克|g)"


def _num_val_v2(tok: str) -> Optional[float]:
    tok = tok.strip()
    if tok == "半":
        return 0.5
    if tok.isdigit():
        return float(tok)
    v = _cn_to_int(tok)
    return float(v) if v is not None else None


def _strip_spec_v2(text: str) -> str:
    """去掉规格/含量句子，防止把「每片含 0.5 克」里的数字当成服药数量。"""
    cleaned = []
    for seg in re.split(r"[\n。；;]", text):
        if re.search(r"^\s*(【)?规格", seg) or re.match(r"^\s*每(片|粒|袋|支|毫升)含", seg):
            continue
        cleaned.append(seg)
    return "\n".join(cleaned)


def _freq_v2_second(text: str) -> Optional[int]:
    # 区间频次（如「一日 1~2 次」「一日 3～4 次」）不取近似值，留空交人工确认
    if re.search(r"(?:一日|每日|一天|每天)\s*[0-9一二三四五六七八九十两]+\s*[~～—至到]\s*[0-9一二三四五六七八九十两]+\s*次", text):
        return None
    m = re.search(r"(?:一日|每日|一天|每天)\s*([0-9一二三四五六七八九十两]+)\s*次", text)
    if m:
        return _cn_to_int(m.group(1))
    # 「每 8 小时一次」「间隔 8 小时」「每 12 小时」换算每日次数
    m_h = re.search(r"(?:每|每隔|间隔)\s*(\d+(?:\.\d+)?)\s*个?小时", text)
    if m_h:
        hours = float(m_h.group(1))
        if hours > 0 and abs(24 / hours - round(24 / hours)) < 1e-6:
            return int(round(24 / hours))
        return None
    m_abbr = re.search(r"\b(tid|TID|bid|BID|qd|QD)\b", text)
    if m_abbr:
        return {"tid": 3, "bid": 2, "qd": 1}[m_abbr.group(1).lower()]
    if "早晚" in text:
        return 2
    return None


def _dose_v2(text: str, med_name: str) -> Tuple[Optional[float], str, bool]:
    clean = _strip_spec_v2(text)
    unit_fallback = "粒" if "胶囊" in med_name else "片"
    for k, u in _FORM_UNIT.items():
        if k in med_name:
            unit_fallback = u
            break

    # 区间剂量：支持 ~ ～ — 至 到 等写法，一律留空交人工确认
    m_range = re.search(rf"(?:每次|一次)\s*(?:服|口服|冲服|含服|用)?\s*(\d+(?:\.\d+)?|[一二两三四五六七八九十半]+)\s*[~～—至到]\s*(\d+(?:\.\d+)?|[一二两三四五六七八九十半]+)\s*{_UNIT_RE_V2}?", clean)
    if m_range:
        unit = m_range.group(3) or unit_fallback
        return None, ("毫升" if unit == "ml" else unit), True

    # 明确「每次 / 一次 / 每剂 X 单位」
    m = re.search(rf"(?:每次|一次|每剂)\s*(?:服|口服|冲服|含服|用)?\s*([0-9]+(?:\.\d+)?|[一二两三四五六七八九十半]+)\s*{_UNIT_RE_V2}?", clean)
    if m:
        amt = _num_val_v2(m.group(1))
        unit = m.group(2)
        if not unit:
            unit = unit_fallback
            # 没写单位（如「一次一片」其实已写；无单位时）标复核
            return amt, ("毫升" if unit == "ml" else unit), True
        return amt, ("毫升" if unit == "ml" else unit), False

    # 无「一次/每次」字样，如「早晚各服 1 片」「早晚各一片」
    m_each = re.search(rf"各\s*(?:服|口服|用)?\s*([0-9]+(?:\.\d+)?|[一二两三四五六七八九十半]+)\s*{_UNIT_RE_V2}?", clean)
    if m_each:
        amt = _num_val_v2(m_each.group(1))
        unit = m_each.group(2) or unit_fallback
        return amt, ("毫升" if unit == "ml" else unit), False

    # 句首直接写数量，如「一片，一日三次」
    m_head = re.search(rf"(?:^|，|,|。|\s)([0-9]+(?:\.\d+)?|[一二两三四五六七八九十半]+)\s*{_UNIT_RE_V2}\s*[，,]\s*(?:一日|每日|一天|每天)", clean)
    if m_head:
        amt = _num_val_v2(m_head.group(1))
        unit = m_head.group(2)
        return amt, ("毫升" if unit == "ml" else unit), False
    return None, unit_fallback, True


def _freq_v3(text: str) -> Optional[int]:
    """在第2轮频次规则上允许「一日/每日/每天」与次数之间插入「口服/冲服/服用」等动词。"""
    if re.search(r"(?:一日|每日|一天|每天)\s*(?:口服|冲服|服用|服)?\s*[0-9一二三四五六七八九十两]+\s*[~～—至到]\s*[0-9一二三四五六七八九十两]+\s*次", text):
        return None
    m = re.search(r"(?:一日|每日|一天|每天)\s*(?:口服|冲服|服用|服)?\s*([0-9一二三四五六七八九十两]+)\s*次", text)
    if m:
        return _cn_to_int(m.group(1))
    m_h = re.search(r"(?:每|每隔|间隔)\s*(\d+(?:\.\d+)?)\s*个?小时", text)
    if m_h:
        hours = float(m_h.group(1))
        if hours > 0 and abs(24 / hours - round(24 / hours)) < 1e-6:
            return int(round(24 / hours))
        return None
    m_abbr = re.search(r"\b(tid|TID|bid|BID|qd|QD)\b", text)
    if m_abbr:
        return {"tid": 3, "bid": 2, "qd": 1}[m_abbr.group(1).lower()]
    if "早晚" in text:
        return 2
    return None


def extract_from_text_local_v2(text: str) -> MedicationDraft:
    text = (text or "").strip()
    m = re.search(r"(?:通用名称|药品名称|品名)\s*[】：:\]]?\s*([^\n，。；;（(【]{2,24})", text)
    if m:
        name = m.group(1).strip()
    else:
        first_line = re.sub(r"^\s*药品[:：]?\s*", "", text.splitlines()[0] if text else "")
        name = re.split(r"[\n，。；;（(【]", first_line)[0].strip()[:24]
    name = re.sub(r"（.*?）", "", name).strip()

    dose_amount, dose_unit, dose_review = _dose_v2(text, name)
    times_per_day = _freq_v2_second(text)
    meal_relation = _detect_meal_relation(text)
    ingredients = _extract_ingredients_local(text, name)

    freq_m = re.search(r"(?:用法用量|用法与用量|用法)[：:】\s]*([^\n]+)", text)
    frequency_note = freq_m.group(1).strip()[:60] if freq_m else (text[:60] if text else "")

    missing: List[str] = []
    if not name:
        missing.append("name")
    if not ingredients:
        missing.append("ingredients")
    if dose_amount is None or dose_review:
        missing.append("dose_amount")
    if times_per_day is None:
        missing.append("times_per_day")

    return MedicationDraft(
        name=name, box_label="", ingredients=ingredients,
        dose_amount=dose_amount, dose_unit=dose_unit,
        times_per_day=times_per_day, meal_relation=meal_relation,  # type: ignore[arg-type]
        frequency_note=frequency_note, missing_fields=missing,
    )


def extract_from_text_local_v3(text: str) -> MedicationDraft:
    text = (text or "").strip()
    m = re.search(r"(?:通用名称|药品名称|品名)\s*[】：:\]]?\s*([^\n，。；;（(【]{2,24})", text)
    if m:
        name = m.group(1).strip()
    else:
        first_line = re.sub(r"^\s*药品[:：]?\s*", "", text.splitlines()[0] if text else "")
        name = re.split(r"[\n，。；;（(【]", first_line)[0].strip()[:24]
    name = re.sub(r"（.*?）", "", name).strip()

    dose_amount, dose_unit, dose_review = _dose_v2(text, name)
    times_per_day = _freq_v3(text)
    meal_relation = _detect_meal_relation(text)
    ingredients = _extract_ingredients_local(text, name)

    freq_m = re.search(r"(?:用法用量|用法与用量|用法)[：:】\s]*([^\n]+)", text)
    frequency_note = freq_m.group(1).strip()[:60] if freq_m else (text[:60] if text else "")

    missing: List[str] = []
    if not name:
        missing.append("name")
    if not ingredients:
        missing.append("ingredients")
    if dose_amount is None or dose_review:
        missing.append("dose_amount")
    if times_per_day is None:
        missing.append("times_per_day")

    return MedicationDraft(
        name=name, box_label="", ingredients=ingredients,
        dose_amount=dose_amount, dose_unit=dose_unit,
        times_per_day=times_per_day, meal_relation=meal_relation,  # type: ignore[arg-type]
        frequency_note=frequency_note, missing_fields=missing,
    )



# 默认对外暴露迭代到第 3 轮的本地解析器
extract_from_text_local = extract_from_text_local_v3
