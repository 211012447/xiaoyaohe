"""成分查重规则测试：只查重、不做同服判断，别名归一，pending 药品不计入冲突。"""

from app.ingredients import check_ingredient_conflicts, find_active_medication_conflicts, normalize_ingredient
from app.models import Medication


def med(id_, name, ings, status="active"):
    return Medication(id=id_, name=name, ingredients=ings, dose_amount=1, status=status)


def test_alias_normalization():
    assert normalize_ingredient("扑热息痛") == "对乙酰氨基酚"
    assert normalize_ingredient("对乙酰氨基酚 200mg") == "对乙酰氨基酚"
    assert normalize_ingredient("扑尔敏") == "马来酸氯苯那敏"


def test_duplicate_acetaminophen_detected():
    target = ["对乙酰氨基酚", "马来酸氯苯那敏", "咖啡因"]
    existing = [med("m1", "对乙酰氨基酚片", ["对乙酰氨基酚"])]
    c = check_ingredient_conflicts(target, existing)
    assert len(c) == 1 and c[0]["ingredient"] == "对乙酰氨基酚"
    assert c[0]["with_medication_names"] == ["对乙酰氨基酚片"]


def test_different_ingredients_no_conflict():
    c = check_ingredient_conflicts(["布洛芬"], [med("m1", "对乙酰氨基酚片", ["对乙酰氨基酚"])])
    assert c == []


def test_pending_medication_not_counted_in_active_conflicts():
    meds = [
        med("m1", "对乙酰氨基酚片", ["对乙酰氨基酚"], status="active"),
        med("m2", "感冒灵颗粒", ["对乙酰氨基酚"], status="pending"),
    ]
    assert find_active_medication_conflicts(meds) == []


def test_pair_conflict_listed_in_active_meds():
    meds = [
        med("m1", "感冒药A", ["对乙酰氨基酚", "咖啡因"], status="active"),
        med("m2", "感冒药B", ["对乙酰氨基酚"], status="active"),
        med("m3", "胃药", ["奥美拉唑"], status="active"),
    ]
    pairs = find_active_medication_conflicts(meds)
    assert len(pairs) == 1 and pairs[0]["ingredient"] == "对乙酰氨基酚"


def test_suggested_message_never_judges_co_administration():
    # 核对提示文案由接口层固定为「建议咨询药师」，本测试确保查重结构只携带事实字段
    c = check_ingredient_conflicts(["布洛芬"], [med("m1", "退烧药", ["布洛芬"])])
    assert set(c[0].keys()) == {"ingredient", "with_medication_ids", "with_medication_names"}
