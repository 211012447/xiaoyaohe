"""评测脚本：跑字段提取准确率（药名 / 每次粒数 / 成分完全匹配 / 每日频次 / 饭前饭后）+ 排程规则单元测试。

用法：
  # 本地规则解析模式（无需 Key）：
  python eval/run_eval.py
  # 大模型抽取模式（需在 .env 配置有效 LLM_API_KEY）：
  python eval/run_eval.py --engine llm

所有结果写入 eval/results/latest.json，前端页面直接读取该文件展示，不在代码里写死数字。
"""

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.extract import (  # noqa: E402
    extract_from_text_llm,
    extract_from_text_local,
    extract_from_text_local_v1,
    extract_from_text_local_v2,
    llm_config_status,
)
from app.ingredients import normalize_list  # noqa: E402


def norm_name(s: str) -> str:
    s = re.sub(r"（.*?）|\(.*?\)|【.*?】", "", s or "")
    return re.sub(r"\s+", "", s)


def eval_one(pred, gold: dict) -> dict:
    g_name = norm_name(gold["name"])
    p_name = norm_name(pred.name)
    name_ok = bool(p_name) and (p_name == g_name or g_name in p_name or p_name in g_name)

    if gold["dose_amount"] is None:
        dose_ok = pred.dose_amount is None
    else:
        dose_ok = pred.dose_amount is not None and abs(float(pred.dose_amount) - float(gold["dose_amount"])) < 1e-6

    unit_ok = (pred.dose_unit == gold["dose_unit"]) if gold["dose_amount"] is not None else True
    ing_ok = set(normalize_list(pred.ingredients)) == set(gold["ingredients"])
    freq_ok = pred.times_per_day == gold["times_per_day"]
    meal_ok = pred.meal_relation == gold["meal_relation"]

    bad_fields = []
    if not name_ok:
        bad_fields.append(f"药名 gold={gold['name']} pred={pred.name}")
    if not dose_ok:
        bad_fields.append(f"每次数量 gold={gold['dose_amount']} pred={pred.dose_amount}")
    if gold["dose_amount"] is not None and not unit_ok:
        bad_fields.append(f"单位 gold={gold['dose_unit']} pred={pred.dose_unit}")
    if not ing_ok:
        bad_fields.append(f"成分 gold={gold['ingredients']} pred={pred.ingredients}")
    if not freq_ok:
        bad_fields.append(f"频次 gold={gold['times_per_day']} pred={pred.times_per_day}")
    if not meal_ok:
        bad_fields.append(f"饭前饭后 gold={gold['meal_relation']} pred={pred.meal_relation}")

    return {
        "name": name_ok, "dose": dose_ok, "unit": unit_ok, "ingredients": ing_ok,
        "freq": freq_ok, "meal": meal_ok, "bad_fields": bad_fields,
    }


def run_round(label: str, samples: list, fn, is_llm: bool) -> dict:
    n = len(samples)
    counts = {"name": 0, "dose": 0, "unit": 0, "ingredients": 0, "freq": 0, "meal": 0}
    badcases = []
    for s in samples:
        if is_llm:
            pred = fn(s["text"])
        else:
            pred = fn(s["text"])
        r = eval_one(pred, s["gold"])
        for k in counts:
            if r[k]:
                counts[k] += 1
        if r["bad_fields"]:
            badcases.append({
                "id": s["id"], "category": s["category"], "name": s["gold"]["name"],
                "bad_fields": r["bad_fields"],
            })
    metrics = {k: round(v / n, 4) for k, v in counts.items()}
    metrics = {
        "name_accuracy": metrics["name"],
        "dose_accuracy": metrics["dose"],
        "unit_accuracy": metrics["unit"],
        "ingredient_exact_accuracy": metrics["ingredients"],
        "freq_accuracy": metrics["freq"],
        "meal_accuracy": metrics["meal"],
    }
    return {"label": label, "sample_count": n, "metrics": metrics, "badcase_count": len(badcases), "badcases": badcases}


def run_schedule_tests() -> str:
    proc = subprocess.run([sys.executable, "-m", "pytest", "tests/", "-q", "--tb=no"], cwd=str(ROOT), capture_output=True, text=True)
    last_line = [l for l in proc.stdout.splitlines() if l.strip()][-1] if proc.stdout.strip() else proc.stderr[:120]
    return last_line.strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", choices=["local", "llm"], default="local")
    args = ap.parse_args()

    samples = json.loads((ROOT / "eval" / "samples.json").read_text(encoding="utf-8"))["samples"]
    rounds = []
    if args.engine == "llm":
        if llm_config_status()["ready"] != "true":
            raise SystemExit("未在 .env 配置有效 LLM_API_KEY，请改用 --engine local 运行本地规则评测。")
        r = run_round("大模型抽取", samples, extract_from_text_llm, True)
        rounds.append(r)
        mode = f"大模型抽取（{llm_config_status()['model']}）"
        note = "30 条说明书文字样本，直接调用配置的大模型接口实测。"
    else:
        r1 = run_round("第 1 轮 · 初版规则解析", samples, extract_from_text_local_v1, False)
        r2 = run_round("第 2 轮 · 修区间剂量/规格干扰后", samples, extract_from_text_local_v2, False)
        r3 = run_round("第 3 轮 · 修语序插入词后", samples, extract_from_text_local, False)
        rounds = [r1, r2, r3]
        mode = "本地规则解析（未调用大模型）"
        note = "因本地未配置可用大模型 API Key，两轮均为本地规则解析器在 30 条说明书文字样本上的真实运行结果；非大模型准确率。在 .env 配置 Key 后可运行 python eval/run_eval.py --engine llm 测大模型。"

    tests_summary = run_schedule_tests()
    out = {
        "run_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "engine_mode": mode,
        "note": note,
        "schedule_tests_summary": f"{tests_summary}（覆盖排程规则、漏服状态机、成分查重与确认边界）",
        "rounds": rounds,
    }
    out_path = ROOT / "eval" / "results" / "latest.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    for r in rounds:
        m = r["metrics"]
        print(f"[{r['label']}] 药名={m['name_accuracy']:.1%} 每次数量={m['dose_accuracy']:.1%} 成分完全匹配={m['ingredient_exact_accuracy']:.1%} 频次={m['freq_accuracy']:.1%} 饭前饭后={m['meal_accuracy']:.1%} | badcase={r['badcase_count']}/{r['sample_count']}")
        for b in r["badcases"]:
            print("   -", b["id"], b["category"], "; ".join(b["bad_fields"]))
    print("单元测试：", tests_summary)
    print("结果已保存：", out_path)


if __name__ == "__main__":
    main()
