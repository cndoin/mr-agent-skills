#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
解析 MRAgent 的 output/ 目录，产出结构化摘要。

不依赖 pandas —— 用标准库 csv 读，避免在 3.11/3.12 venv 之外的解释器中因
numpy/pandas 版本锁而无法运行。

用法：
  python summarize_output.py <output根目录或某个run目录>
  python summarize_output.py ./mragent-runs/back_pain_O_xxx/output

mr_run.csv 只记录 step8 待分析组合；非空且结构有效不代表 step9 已完成。
"""

import csv
import json
import os
import sys

EXPOSURE_OUTCOME_CSV = "Exposure_and_Outcome.csv"
OUTCOME_SNP_CSV = "Outcome_SNP.csv"
MR_RUN_CSV = "mr_run.csv"


def read_csv_rows(path):
    """读 CSV 成 dict 列表；编码失败时退到 latin-1，绝不因此中断。"""
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))
    except UnicodeDecodeError:
        with open(path, newline="", encoding="latin-1") as fh:
            return list(csv.DictReader(fh))
    except Exception as exc:
        return [{"__error__": "%s" % exc}]


def inspect_mr_run(path, limit=50):
    """检查 step8 候选组合的最小 CSV 契约，不验证 MR 分析本身。"""
    result = {"valid": False, "row_count": 0, "valid_pair_count": 0,
              "combos": [], "analysis_verified": False}
    if not path:
        result.update(status="missing", error="未找到 mr_run.csv")
        return result
    try:
        for encoding in ("utf-8-sig", "latin-1"):
            try:
                with open(path, newline="", encoding=encoding) as fh:
                    rows = list(csv.reader(fh, strict=True))
                break
            except UnicodeDecodeError:
                continue
    except (OSError, csv.Error) as exc:
        result.update(status="invalid", error="无法读取 mr_run.csv: %s" % exc)
        return result

    if not rows or not rows[0]:
        result.update(status="invalid", error="mr_run.csv 缺少表头")
        return result
    header = rows[0]
    data = [row for row in rows[1:] if row]
    result["row_count"] = len(data)
    if (len(set(header)) != len(header) or
            not {"Exposure", "Outcome"}.issubset(header)):
        result.update(status="invalid", error="mr_run.csv 缺少唯一的 Exposure/Outcome 列")
        return result
    e_index, o_index = header.index("Exposure"), header.index("Outcome")
    missing = {"", "none", "null", "nan"}
    combos = set()
    for row in data:
        if len(row) != len(header):
            continue
        exposure, outcome = row[e_index].strip(), row[o_index].strip()
        if exposure.casefold() in missing or outcome.casefold() in missing:
            continue
        result["valid_pair_count"] += 1
        combos.add("%s -> %s" % (exposure, outcome))
    result["combos"] = sorted(combos)[:limit]
    if not data or result["valid_pair_count"] != len(data):
        result.update(status="invalid", error="mr_run.csv 为空或含缺失/畸形暴露结局组合")
        return result
    result.update(valid=True, status="step8_pairs_present")
    return result


def find_first(root, filename):
    for r, _d, files in os.walk(root):
        if filename in files:
            return os.path.join(r, filename)
    return None


def collect_pdfs(root):
    """按分析子目录聚合 PDF 产物。"""
    buckets = {}
    for r, _d, files in os.walk(root):
        pdfs = sorted(f for f in files if f.lower().endswith(".pdf"))
        if pdfs:
            rel = os.path.relpath(r, root).replace("\\", "/")
            buckets[rel] = pdfs
    return buckets


def summarize(root, limit=50):
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        return {"tool": "mragent-summarize", "ok": False,
                "error": "目录不存在: %s" % root}

    eo_path = find_first(root, EXPOSURE_OUTCOME_CSV)
    snp_path = find_first(root, OUTCOME_SNP_CSV)
    run_path = find_first(root, MR_RUN_CSV)

    evidence = inspect_mr_run(run_path, limit=limit)
    report = {
        "tool": "mragent-summarize",
        "root": root,
        "ok": evidence["valid"],
        "mr_run_evidence": evidence,
        "artifacts": {
            "exposure_and_outcome": eo_path,
            "outcome_snp": snp_path,
            "mr_run": run_path,
        },
    }

    if eo_path:
        rows = read_csv_rows(eo_path)
        mr_or_not = {}
        for row in rows:
            key = str(row.get("MRorNot", "<空>"))
            mr_or_not[key] = mr_or_not.get(key, 0) + 1
        pairs = []
        for row in rows:
            e, o = row.get("Exposure"), row.get("Outcome")
            if e and o and e != "None" and o != "None":
                pairs.append({"exposure": e, "outcome": o,
                              "MRorNot": row.get("MRorNot")})
        report["exposure_outcome"] = {
            "row_count": len(rows),
            "non_null_pairs": len(pairs),
            "MRorNot_distribution": mr_or_not,
            "pairs": pairs[:limit],
        }

    if snp_path:
        rows = read_csv_rows(snp_path)
        hit = sum(1 for r in rows if str(r.get("opengwas", "")).upper() == "TRUE")
        with_gwas = sum(1 for r in rows if r.get("gwas_id") not in (None, "", "nan"))
        report["outcome_snp"] = {
            "row_count": len(rows),
            "opengwas_hit": hit,
            "with_gwas_id": with_gwas,
        }

    if run_path:
        report["mr_run"] = {
            "row_count": evidence["row_count"],
            "combos": evidence["combos"],
        }
    if not evidence["valid"]:
        report["warning"] = evidence["error"]
    else:
        report["note"] = ("仅确认 step8 候选组合结构有效；"
                          "不证明 step9 MR 分析实际完成或结果有效。")

    report["pdfs"] = collect_pdfs(root)
    report["pdf_total"] = sum(len(v) for v in report["pdfs"].values())
    return report


def main(argv=None):
    import argparse

    # 用 argparse 而不是裸 sys.argv：否则 `--help` 会被当成目录路径，
    # 返回 "目录不存在" 的 JSON（exit 1）—— 与其余 10 个脚本
    # 「--help 输 usage、exit 0」的约定不一致。
    ap = argparse.ArgumentParser(
        prog="summarize_output.py",
        description="解析 MRAgent 的 output/ 目录，产出结构化 JSON 摘要",
        epilog="验证 step8 候选组合结构；不验证 step9 MR 结果")
    ap.add_argument("directory", nargs="?",
                    help="output 根目录，或某个 run 目录（含 output/ 的那层）")
    ap.add_argument("--limit", type=int, default=50,
                    help="pairs / combos 的最大输出条数，默认 50")
    ap.add_argument("--strict", action="store_true",
                    help="mr_run.csv 缺失或无有效组合时退出码 1（默认行为）")
    args = ap.parse_args(argv)

    if not args.directory:
        sys.stderr.write("用法: python summarize_output.py <output目录>\n")
        json.dump({"tool": "mragent-summarize", "ok": False,
                   "error": "缺少目录参数",
                   "hint": "运行 `python summarize_output.py --help` 查看用法"},
                  sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return 2

    report = summarize(args.directory, limit=args.limit)
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
