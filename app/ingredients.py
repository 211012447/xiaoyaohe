"""成分归一化与重复核对：用代码字典和别名表比对，不让大模型判断是否同服。

边界：只提示「含有相同成分，请勿自行叠加，建议先咨询药师」，不下能否同服的结论。
"""

from typing import Dict, List, Tuple

# 常见非处方药有效成分及别名（归一化后的标准名 -> 别名集合）
INGREDIENT_ALIASES: Dict[str, List[str]] = {
    "对乙酰氨基酚": ["对乙酰氨基酚", "扑热息痛", "乙酰氨基酚", "acetaminophen", "paracetamol", "apap"],
    "布洛芬": ["布洛芬", "ibuprofen"],
    "马来酸氯苯那敏": ["马来酸氯苯那敏", "氯苯那敏", "扑尔敏", "chlorphenamine", "chlorpheniramine"],
    "盐酸伪麻黄碱": ["盐酸伪麻黄碱", "伪麻黄碱", "pseudoephedrine"],
    "氢溴酸右美沙芬": ["氢溴酸右美沙芬", "右美沙芬", "dextromethorphan"],
    "咖啡因": ["咖啡因", "caffeine"],
    "阿司匹林": ["阿司匹林", "乙酰水杨酸", "aspirin"],
    "氨咖黄敏": ["氨咖黄敏"],  # 复方名，若说明书列出单体成分则按单体比对
    "异丙安替比林": ["异丙安替比林"],
    "金刚烷胺": ["金刚烷胺", "盐酸金刚烷胺", "amantadine"],
    "人工牛黄": ["人工牛黄"],
    "双氯芬酸钠": ["双氯芬酸钠", "双氯芬酸", "diclofenac"],
    "西咪替丁": ["西咪替丁", "cimetidine"],
    "奥美拉唑": ["奥美拉唑", "omeprazole"],
    "雷尼替丁": ["雷尼替丁", "ranitidine"],
    "铝碳酸镁": ["铝碳酸镁"],
    "蒙脱石": ["蒙脱石", "蒙脱石散"],
    "口服补液盐": ["口服补液盐"],
    "氯雷他定": ["氯雷他定", "loratadine"],
    "西替利嗪": ["西替利嗪", "盐酸西替利嗪", "cetirizine"],
    "苯海拉明": ["苯海拉明", "盐酸苯海拉明", "diphenhydramine"],
    "多潘立酮": ["多潘立酮", "domperidone"],
    "维生素C": ["维生素c", "维生素C", "vc", "vitamin c", "抗坏血酸"],
    "维生素B1": ["维生素b1", "维生素B1", "硫胺素"],
    "维生素B2": ["维生素b2", "维生素B2", "核黄素"],
    "碳酸钙": ["碳酸钙", "钙尔奇"],
    "葡萄糖酸钙": ["葡萄糖酸钙"],
    "乳酸钙": ["乳酸钙"],
}

_ALIAS_LOOKUP: Dict[str, str] = {}
for std_name, aliases in INGREDIENT_ALIASES.items():
    _ALIAS_LOOKUP[std_name.lower()] = std_name
    for a in aliases:
        _ALIAS_LOOKUP[a.lower()] = std_name


def normalize_ingredient(raw: str) -> str:
    """把别名映射到标准成分名；未收录的成分去掉常见前缀后原样返回（仍参与精确比对）。"""
    s = (raw or "").strip()
    if not s:
        return ""
    for suffix in ("每片含", "每粒含", "主要成分", "含"):
        if s.startswith(suffix) and len(s) > len(suffix):
            s = s[len(suffix):].strip()
    s = s.strip(" ：:，,。. ")
    key = s.lower()
    if key in _ALIAS_LOOKUP:
        return _ALIAS_LOOKUP[key]
    # 去掉含量标注，如「对乙酰氨基酚200mg」-> 拆数字部分
    cleaned = ""
    for ch in s:
        if ch.isdigit() or ch in ".%（）()mg克毫克μ":
            continue
        cleaned += ch
    cleaned = cleaned.strip() or s
    return _ALIAS_LOOKUP.get(cleaned.lower(), cleaned)


def normalize_list(raw_list: List[str]) -> List[str]:
    out: List[str] = []
    for item in raw_list or []:
        n = normalize_ingredient(item)
        if n and n not in out:
            out.append(n)
    return out


def check_ingredient_conflicts(
    target_ingredients: List[str],
    existing_meds: List,
    exclude_id: str | None = None,
) -> List[Dict[str, object]]:
    """核对目标药品成分与已在服药品是否重复。

    existing_meds: Medication 对象列表（只核对 status == 'active' 的）。
    返回 [{ingredient, with_medication_ids, with_medication_names}]。
    """
    target_norm = set(normalize_list(target_ingredients))
    conflicts: Dict[str, Dict[str, object]] = {}
    for med in existing_meds:
        if getattr(med, "status", "active") != "active":
            continue
        if exclude_id and med.id == exclude_id:
            continue
        med_norm = set(normalize_list(med.ingredients))
        overlap = target_norm & med_norm
        for ing in overlap:
            if ing not in conflicts:
                conflicts[ing] = {
                    "ingredient": ing,
                    "with_medication_ids": [],
                    "with_medication_names": [],
                }
            conflicts[ing]["with_medication_ids"].append(med.id)
            if med.name not in conflicts[ing]["with_medication_names"]:
                conflicts[ing]["with_medication_names"].append(med.name)
    return sorted(conflicts.values(), key=lambda x: x["ingredient"])


def find_active_medication_conflicts(meds: List) -> List[Dict[str, object]]:
    """找出当前所有 active 药品之间的成分冲突对。"""
    active = [m for m in meds if m.status == "active"]
    result = []
    for i, med in enumerate(active):
        for c in check_ingredient_conflicts(med.ingredients, active[i + 1:]):
            other_ids = c["with_medication_ids"]
            result.append({
                "med_a_id": med.id,
                "med_a_name": med.name,
                "med_b_ids": other_ids,
                "med_b_names": c["with_medication_names"],
                "ingredient": c["ingredient"],
            })
    return result
