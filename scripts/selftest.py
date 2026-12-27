#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""mr-agent 全量自检。

    python scripts/selftest.py            # 全量
    python scripts/selftest.py --quick    # 跳过真实网络探测，离线也能跑完
    python scripts/selftest.py --json     # 结果输出成 JSON，供 CI 消费

设计要点：

1. **全部用 __file__ 定位**，不硬编码任何绝对路径 —— 从工作区跑、从
   ~/.claude/skills、~/.codex/skills 或 ~/.dsh/skills 跑，结果都一样。
2. **解释器用 sys.executable**，不写死路径。注意这不等于要求 3.12：
   本自检验证的是「脚本的契约与降级行为」，完整 MR 需要 3.11/3.12 的
   另一个环境（preflight 会报出来）。
3. **每个用例前清空凭据环境变量**，否则"缺 token 应报错"这类用例会
   因为外部环境里恰好有 token 而假失败 —— 测试必须可重复。
4. 退出码：没有已记录失败时 0，有失败或框架中断时 1。跳过不等于通过。
"""
import argparse
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(SKILL_ROOT, "scripts")
TOOLS = os.path.join(SKILL_ROOT, "tools")
PY = sys.executable

# 会被清理的环境变量：保证"缺凭据"类用例不被宿主环境污染
CRED_VARS = ["MRAGENT_GWAS_TOKEN", "OPENGWAS_JWT", "MRAGENT_AI_KEY",
             "OPENAI_API_KEY"]

RESULTS = []
QUICK = False


def clean_env(extra=None):
    """复制 os.environ 并去掉凭据与 PYTHONPATH。"""
    e = dict(os.environ)
    for k in CRED_VARS:
        e.pop(k, None)
    e.pop("PYTHONPATH", None)  # 防止宿主环境里的假 mragent 影响导入
    # 子进程和本进程必须用同一个编码解释标准输出。宿主可能是 GBK 控制台，也可能是
    # PYTHONIOENCODING=utf-8 的环境；不钉住就会两边不一致 —— 父进程按 GBK 解码子进程的 UTF-8，
    # 得到 UnicodeDecodeError，stdout 变成 None，后续 json.loads 直接崩。
    e["PYTHONIOENCODING"] = "utf-8"
    if extra:
        e.update(extra)
    return e


def run(args, cwd=None, env=None, timeout=180):
    try:
        p = subprocess.run([PY] + list(args), capture_output=True, text=True, encoding="utf-8", errors="replace",
                           cwd=cwd, env=clean_env(env), timeout=timeout)
        return p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired:
        return "TIMEOUT", "", ""
    except Exception as exc:
        return "EXC", "", "%s: %s" % (type(exc).__name__, exc)


def case(name, args, expect_exit=None, cwd=None, env=None, check=None,
         must_json=True, group=""):
    rc, out, err = run(args, cwd=cwd, env=env)
    ok, detail = True, []
    if expect_exit is not None and rc != expect_exit:
        ok = False
        detail.append("exit=%r 期望=%r" % (rc, expect_exit))
    data = {}
    if must_json:
        try:
            data = json.loads(out)
        except Exception as exc:
            ok = False
            preview = out[:120] if isinstance(out, str) else repr(out)[:120]
            detail.append("stdout 非合法 JSON: %s | 前120=%r" % (str(exc)[:60], preview))
    if ok and check and not check(data):
        ok = False
        detail.append("断言失败")
    RESULTS.append({"case": name, "group": group, "ok": ok, "exit": rc,
                    "detail": "; ".join(detail)})
    print("[%s] %-40s exit=%r %s" % ("PASS" if ok else "FAIL", name, rc,
                                     "-> " + "; ".join(detail) if detail else ""))
    return data


def skip(name, why, group=""):
    RESULTS.append({"case": name, "group": group, "ok": True, "exit": "-",
                    "status": "skipped", "detail": "SKIP: " + why})
    print("[SKIP] %-40s %s" % (name, why))


def doc_ok(name, cond, detail="", group="K"):
    """纯文件系统断言：不起子进程，不解析 JSON。

    文档类用例没有 stdout 可解析，走 case() 会被 must_json 判死，
    所以单列一个轻量入口。
    """
    ok = bool(cond)
    RESULTS.append({"case": name, "group": group, "ok": ok, "exit": "-",
                    "detail": "" if ok else detail})
    print("[%s] %-40s %s" % ("PASS" if ok else "FAIL", name,
                             "" if ok else "-> " + detail))
    return ok



def mkrun(base, name, files):
    """造一个形如 output/<run>/ 的结果目录。"""
    d = os.path.join(base, name, "output", "run1")
    os.makedirs(d, exist_ok=True)
    for fn, content in files.items():
        with io.open(os.path.join(d, fn), "wb") as fh:
            fh.write(content if isinstance(content, bytes)
                     else content.encode("utf-8"))
    return d


# ------------------------------------------------------------------ A
def group_a(quick):
    print("=" * 78)
    print("A. preflight.py 边界")
    print("=" * 78)
    PRE = os.path.join(SCRIPTS, "preflight.py")
    case("A1 默认(当前解释器)", [PRE, "--no-network"], 0, group="A")
    case("A2 --python 不存在", [PRE, "--python", os.path.join("no", "such", "python"),
                                "--no-network"], 0, group="A")
    case("A3 --python 指向非可执行文件", [PRE, "--python", __file__, "--no-network"],
         0, group="A")
    case("A4 --python 空字符串", [PRE, "--python", "", "--no-network"], 0, group="A")
    case("A5 带 token 环境变量", [PRE, "--no-network"], 0,
         env={"MRAGENT_GWAS_TOKEN": "fake", "OPENAI_API_KEY": "fake"}, group="A")
    import importlib.util
    spec = importlib.util.spec_from_file_location("mragent_preflight", PRE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Metadata exclusion is checked directly; no installed 3.9.7 interpreter is needed.
    ok = (not module.is_supported_python((3, 9, 7))
          and module.is_supported_python((3, 9, 6))
          and module.is_supported_python((3, 12, 0)))
    RESULTS.append({"case": "A6 上游排除 Python 3.9.7", "group": "A",
                    "ok": ok, "exit": 0, "detail": ""})
    print("[%s] %-40s" % ("PASS" if ok else "FAIL", "A6 上游排除 Python 3.9.7"))
    if quick:
        skip("A7 网络探测(真实)", "--quick 跳过", group="A")
    else:
        case("A7 网络探测(真实)", [PRE], 0, group="A")


# ------------------------------------------------------------------ B
def group_b():
    print()
    print("=" * 78)
    print("B. run_mr.py 边界")
    print("=" * 78)
    RUN = os.path.join(SCRIPTS, "run_mr.py")
    case("B1 dry-run mode=O 不创建目录", [RUN, "--mode", "O", "--outcome", "back pain",
                               "--dry-run"], 0,
         check=lambda d: bool(d.get("workdir")) and not os.path.exists(d.get("workdir", "")), group="B")
    case("B2 dry-run mode=E", [RUN, "--mode", "E", "--exposure", "BMI",
                               "--dry-run"], 0, group="B")
    case("B3 dry-run mode=OE", [RUN, "--mode", "OE", "--exposure", "a",
                                "--outcome", "b", "--dry-run"], 0, group="B")
    case("B4 缺 outcome(mode=O)", [RUN, "--mode", "O", "--dry-run"], 2, group="B")
    case("B5 非法 steps=abc", [RUN, "--mode", "O", "--outcome", "x",
                               "--steps", "abc", "--dry-run"], 2, group="B")
    case("B6 空 steps(应报错)", [RUN, "--mode", "O", "--outcome", "x",
                                 "--steps", "", "--dry-run"], 2, group="B")
    case("B7 越界 steps=99", [RUN, "--mode", "O", "--outcome", "x",
                              "--steps", "99", "--dry-run"], 2, group="B")
    case("B8 负数 steps=-1", [RUN, "--mode", "O", "--outcome", "x",
                              "--steps", "-1", "--dry-run"], 2, group="B")
    case("B8a 重复 steps", [RUN, "--mode", "O", "--outcome", "x",
                            "--steps", "1,1", "--dry-run"], 2, group="B")
    case("B8b 默认关闭 UMLS", [RUN, "--mode", "O", "--outcome", "x",
                               "--dry-run"], 0,
         check=lambda d: d.get("config", {}).get("synonyms") is False, group="B")
    case("B8c 显式开启 UMLS", [RUN, "--mode", "O", "--outcome", "x",
                               "--synonyms", "--dry-run"], 0,
         check=lambda d: d.get("config", {}).get("synonyms") is True, group="B")
    with tempfile.TemporaryDirectory(prefix="mragent-stale-") as root:
        args = [RUN, "--mode", "O", "--outcome", "x", "--tag", "reuse",
                "--workdir", root, "--dry-run"]
        _rc, out, _err = run(args)
        stale = json.loads(out)["workdir"]
        old_csv = os.path.join(stale, "output", "old", "mr_run.csv")
        os.makedirs(os.path.dirname(old_csv), exist_ok=True)
        with open(old_csv, "w", encoding="utf-8") as fh:
            fh.write("stale result")
        args.remove("--dry-run")
        rc, out, _err = run(args, env={"MRAGENT_GWAS_TOKEN": "fake",
                                      "OPENAI_API_KEY": "fake"})
        try:
            data = json.loads(out)
            ok = rc == 2 and data.get("workdir") != stale and data.get("ok") is False
            detail = data.get("workdir", "")
        except Exception as exc:
            ok, detail = False, str(exc)
        RESULTS.append({"case": "B8d 不复用旧结果目录", "group": "B", "ok": ok,
                        "exit": rc, "detail": detail})
        print("[%s] %-40s exit=%r" % ("PASS" if ok else "FAIL",
                                       "B8d 不复用旧结果目录", rc))
    case("B9 未装 mragent 真跑", [RUN, "--mode", "O", "--outcome", "x",
                                  "--steps", "1"], 2,
         env={"MRAGENT_GWAS_TOKEN": "fake", "OPENAI_API_KEY": "fake"}, group="B")
    case("B10 缺 token 真跑", [RUN, "--mode", "O", "--outcome", "x",
                               "--steps", "1"], 2, group="B")

    # auto 模式推断
    for mode, args, label in [
            ("O", ["--outcome", "back pain"], "B16 auto 只给 outcome"),
            ("E", ["--exposure", "BMI"], "B17 auto 只给 exposure"),
            ("OE", ["--exposure", "BMI", "--outcome", "back pain"],
             "B18 auto 两个都给")]:
        case(label, [RUN, "--mode", "auto"] + args + ["--dry-run"], 0,
             check=lambda d, m=mode: d.get("mode") == m, group="B")
    case("B19 auto 都不给", [RUN, "--mode", "auto", "--dry-run"], 2, group="B")

    # 路径穿越：tag / outcome 都可能被塞进目录名
    for tag, label in [("../../evil", "B11 tag 路径穿越"),
                       ("a/b\\c", "B12 tag 含分隔符"),
                       ("  spaced  ", "B13 tag 含空格"),
                       ("中文tag", "B14 tag 中文")]:
        rc, out, _err = run([RUN, "--mode", "O", "--outcome", "x",
                             "--tag", tag, "--dry-run"])
        try:
            wd = json.loads(out).get("workdir", "")
            escaped = (".." in wd.replace("\\", "/").split("/")[-3:]) or \
                      (not os.path.isabs(wd))
            ok = (rc == 0) and (not escaped)
            RESULTS.append({"case": label, "group": "B", "ok": ok, "exit": rc,
                            "detail": "workdir=%s" % wd})
            print("[%s] %-40s workdir=%s" % ("PASS" if ok else "FAIL", label, wd))
        except Exception as exc:
            RESULTS.append({"case": label, "group": "B", "ok": False,
                            "exit": rc, "detail": str(exc)})
            print("[FAIL] %-40s %s" % (label, exc))

    rc, out, _err = run([RUN, "--mode", "O", "--outcome", "..", "..", "etc",
                         "passwd", "--dry-run"])
    try:
        wd = json.loads(out).get("workdir", "")
        ok = ".." not in wd.split("mragent-runs")[-1]
        RESULTS.append({"case": "B15 outcome 路径穿越", "group": "B", "ok": ok,
                        "exit": rc, "detail": wd})
        print("[%s] %-40s workdir=%s" % ("PASS" if ok else "FAIL",
                                         "B15 outcome 路径穿越", wd))
    except Exception as exc:
        RESULTS.append({"case": "B15 outcome 路径穿越", "group": "B",
                        "ok": False, "exit": rc, "detail": str(exc)})
        print("[FAIL] B15 %s" % exc)

    # 用完全离线的本地 stub 模拟上游写产物及 SystemExit；不运行 MR、不访问外部 API。
    with tempfile.TemporaryDirectory(prefix="mragent-artifact-") as fixture:
        fake = os.path.join(fixture, "stub")
        os.makedirs(fake)
        with open(os.path.join(fake, "mragent.py"), "w", encoding="utf-8") as fh:
            fh.write("""import os
from pathlib import Path
class MRAgent:
    def __init__(self, **kwargs):
        pass
    def run(self, step):
        if os.environ.get("FIXTURE_NO_CSV") != "1":
            p = Path("output/run/mr_run.csv")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(os.environ["FIXTURE_CSV"], encoding="utf-8")
        if "FIXTURE_EXIT" in os.environ:
            raise SystemExit(int(os.environ["FIXTURE_EXIT"]))
MRAgentOE = MRAgent
""")
        valid = "Exposure,Outcome,oeID\nfixture-x,fixture-y,1\n"
        common = {"PYTHONPATH": fake, "MRAGENT_GWAS_TOKEN": "fixture-token",
                  "OPENAI_API_KEY": "fixture-key"}
        args = [RUN, "--mode", "OE", "--exposure", "fixture-x",
                "--outcome", "fixture-y", "--steps", "8,9",
                "--workdir", os.path.join(fixture, "runs")]
        for label, csv_text, overrides, expected, status in (
            ("B20 空 mr_run 非成功", "", {}, 1, "invalid"),
            ("B21 有效 step8 组合", valid, {}, 0, "step8_pairs_present"),
            ("B22 非零 SystemExit 不被 CSV 掩盖", valid, {"FIXTURE_EXIT": "7"}, 1,
             "step8_pairs_present"),
            ("B23 静默 exit0 无 CSV", "", {"FIXTURE_EXIT": "0", "FIXTURE_NO_CSV": "1"},
             1, "missing"),
        ):
            env = dict(common, FIXTURE_CSV=csv_text)
            env.update(overrides)
            case(label, args, expected, env=env, group="B",
                 check=lambda d, code=expected, st=status, extra=overrides: (
                     d.get("ok") is (code == 0) and
                     d.get("mr_run_evidence", {}).get("status") == st and
                     d.get("mr_run_evidence", {}).get("analysis_verified") is False and
                     ("FIXTURE_EXIT" not in extra or
                      d.get("system_exit_code") == int(extra["FIXTURE_EXIT"]))))


# ------------------------------------------------------------------ C
def group_c(base):
    print()
    print("=" * 78)
    print("C. summarize_output.py 边界（畸形输入）")
    print("=" * 78)
    SUM = os.path.join(SCRIPTS, "summarize_output.py")
    for label, d in [
        ("C1 空 CSV(仅表头)",
         mkrun(base, "empty", {"Exposure_and_Outcome.csv":
                               "index,Outcome,Exposure,oeID,MRorNot\n"})),
        ("C2 零字节 CSV", mkrun(base, "zero", {"Exposure_and_Outcome.csv": ""})),
        ("C3 编码异常(latin1)",
         mkrun(base, "latin", {"Exposure_and_Outcome.csv":
                               b"index,Outcome\n1,caf\xe9\n"})),
        ("C4 列缺失", mkrun(base, "nocol",
                            {"Exposure_and_Outcome.csv": "a,b,c\n1,2,3\n"})),
        ("C5 含 None 值",
         mkrun(base, "none", {"Exposure_and_Outcome.csv":
                              "Outcome,Exposure,MRorNot\nNone,None,No\n"})),
        ("C6 完整三件套", mkrun(base, "full", {
            "Exposure_and_Outcome.csv":
                "Outcome,Exposure,oeID,dummy\nback pain,BMI,1,x\n",
            "Outcome_SNP.csv": "OE,sID,opengwas,gwas_id\nBMI,0,True,['ieu-b-40']\n",
            "mr_run.csv": "Exposure,Outcome,oeID\nBMI,back pain,1\n"})),
    ]:
        case(label, [SUM, d], None, group="C")

    deep = mkrun(base, "deep", {"mr_run.csv": "Exposure,Outcome\nA,B\n"})
    cur = deep
    for i in range(12):
        cur = os.path.join(cur, "lvl%d" % i)
        os.makedirs(cur, exist_ok=True)
    with io.open(os.path.join(cur, "x.pdf"), "w") as fh:
        fh.write("%PDF")
    case("C7 深层嵌套 PDF", [SUM, deep], 0, group="C")
    case("C8 目录不存在", [SUM, os.path.join(base, "nope")], 1, group="C")
    case("C9 无参数", [SUM], 2, group="C")
    case("C10 参数是文件不是目录",
         [SUM, os.path.join(base, "full", "output", "run1", "mr_run.csv")], 1,
         group="C")
    # --help 必须走 argparse 的 usage（exit 0），而不是被当成目录路径。
    # 修复前的行为：--help 被当作目录 → 返回 "目录不存在" 的 JSON，exit 1。
    rc, out, err = run([SUM, "--help"], cwd=SCRIPTS)
    ok = rc == 0 and "usage" in (out + err).lower()
    RESULTS.append({"case": "C11 summarize --help", "group": "C", "ok": ok,
                    "exit": rc, "detail": "" if ok else "stdout前80=%r" % out[:80]})
    print("[%s] %-40s exit=%r" % ("PASS" if ok else "FAIL", "C11 summarize --help", rc))

    # 仅文件名、仅表头、错误列、缺值、CSV 引号损坏都不是有效组合。
    for label, content, expected in (
        ("C12 mr_run 零字节", "", 1),
        ("C13 mr_run 仅表头", "Exposure,Outcome\n", 1),
        ("C14 mr_run 缺列", "X,Y\nfixture-x,fixture-y\n", 1),
        ("C15 mr_run 含缺失值", "Exposure,Outcome\nfixture-x,NaN\n", 1),
        ("C16 mr_run 引号损坏", 'Exposure,Outcome\n"fixture-x,fixture-y\n', 1),
        ("C17 mr_run UTF8 BOM 合法组合", b"\xef\xbb\xbfExposure,Outcome\nfixture-x,fixture-y\n", 0),
    ):
        d = mkrun(base, label.split()[0], {"mr_run.csv": content})
        case(label, [SUM, d], expected, group="C",
             check=lambda data, code=expected: (
                 data.get("ok") is (code == 0) and
                 data.get("mr_run_evidence", {}).get("analysis_verified") is False and
                 data.get("mr_run_evidence", {}).get("status") ==
                 ("step8_pairs_present" if code == 0 else "invalid")))


# ------------------------------------------------------------------ D
def group_d(base):
    print()
    print("=" * 78)
    print("D. 工具包：不依赖 mragent，本机可直接实测")
    print("=" * 78)
    run_dir = os.path.join(base, "back_pain_O_test", "output", "back_pain_gpt-4o")
    os.makedirs(os.path.join(run_dir, "BMI_back_pain", "sub"), exist_ok=True)
    io.open(os.path.join(run_dir, "Exposure_and_Outcome.csv"), "w",
            encoding="utf-8").write(
        "index,Outcome,Exposure,oeID,MRorNot,title\n"
        "1,back pain,body mass index,1,No,t1\n"
        "2,back pain,smoking,2,Yes,t2\n"
        "3,back pain,osteoarthritis,3,No,t3\n")
    io.open(os.path.join(run_dir, "Outcome_SNP.csv"), "w", encoding="utf-8").write(
        "OE,sID,opengwas,gwas_id\nback pain,0,True,\"['ieu-a-1']\"\n"
        "BMI,1,True,\"['ieu-b-40']\"\n")
    io.open(os.path.join(run_dir, "mr_run.csv"), "w", encoding="utf-8").write(
        "Exposure,Outcome,oeID\nbody mass index,back pain,1\n")
    io.open(os.path.join(run_dir, "run.log"), "w").write("noise")
    io.open(os.path.join(run_dir, "test.R"), "w").write(
        'Sys.setenv(OPENGWAS_JWT="rawtoken")\n')
    for n in ("pic.scatterplot.pdf", "report.pdf"):
        io.open(os.path.join(run_dir, "BMI_back_pain", "sub", n), "w").write("%PDF")

    d = case("D1 export_results 打包", ["export_results.py", run_dir], 0,
             cwd=TOOLS, check=lambda x: x.get("file_count", 0) >= 5 and x.get("ok"),
             group="D")
    skipped = d.get("skipped") or []
    # 打包必须排除 test.R —— 上游把明文 JWT 写进这个文件，见 SECURITY.md
    ok = "test.R" in skipped
    RESULTS.append({"case": "D1b 打包排除 test.R", "group": "D", "ok": ok,
                    "exit": 0, "detail": "skipped=%s" % skipped})
    print("[%s] %-40s skipped=%s" % ("PASS" if ok else "FAIL",
                                     "D1b 打包排除 test.R", skipped))

    case("D2 export 目录不存在",
         ["export_results.py", os.path.join(base, "nope")], 2, cwd=TOOLS, group="D")
    case("D3 edit_csv --show", ["edit_csv.py", "--dir", run_dir, "--file",
                                "Exposure_and_Outcome.csv", "--show"], 0,
         cwd=TOOLS, check=lambda x: x.get("row_count") == 3, group="D")
    case("D4 edit_csv 改单元格", ["edit_csv.py", "--dir", run_dir, "--file",
                                  "Exposure_and_Outcome.csv", "--row", "1",
                                  "--col", "MRorNot", "--value", "No"], 0,
         cwd=TOOLS, check=lambda x: x.get("action") == "set-cell"
         and x.get("old") == "Yes", group="D")
    case("D5 edit_csv 删行", ["edit_csv.py", "--dir", run_dir, "--file",
                              "Exposure_and_Outcome.csv", "--delete-row", "2"], 0,
         cwd=TOOLS, group="D")
    case("D6 edit_csv 加行", ["edit_csv.py", "--dir", run_dir, "--file",
                              "Exposure_and_Outcome.csv", "--add-row",
                              '{"Outcome":"back pain","Exposure":"vitamin D",'
                              '"oeID":9}'], 0, cwd=TOOLS, group="D")
    case("D7 edit_csv 越界行号", ["edit_csv.py", "--dir", run_dir, "--file",
                                  "mr_run.csv", "--row", "99", "--col", "x",
                                  "--value", "y"], 2, cwd=TOOLS, group="D")
    case("D8 edit_csv 非法文件名", ["edit_csv.py", "--dir", run_dir, "--file",
                                    "evil.csv", "--show"], 2, cwd=TOOLS, group="D")
    case("D9 edit_csv 备份存在", ["edit_csv.py", "--dir", run_dir, "--file",
                                  "mr_run.csv", "--show"], 0, cwd=TOOLS, group="D")

    # --quick 必须真正离线，不能因宿主机缺缓存偷偷下载公开清单。
    # 使用自造的纯元数据 fixture 验证同一检索 CLI，不含真实 GWAS 记录。
    gwas_env = None
    trait, exact_trait = "back pain", "Body mass index"
    if QUICK:
        catalog = os.path.join(base, "synthetic-opengwas.csv")
        with open(catalog, "w", encoding="utf-8", newline="") as fh:
            fh.write("id,trait,population,sample_size\n"
                     "fixture-a,synthetic trait alpha,fixture,10\n"
                     "fixture-b,synthetic trait beta,fixture,20\n")
        gwas_env = {"MRAGENT_OPENGWAS_CSV": catalog}
        trait, exact_trait = "synthetic trait alpha", "synthetic trait beta"

    def gwas_ready():
        rc, out, _ = run(["mr_gwas.py", "--keyword", trait, "--limit", "1"],
                         cwd=TOOLS, env=gwas_env)
        try:
            return rc == 0 and json.loads(out).get("ok") is True
        except Exception:
            return False
    if not QUICK and not gwas_ready():
        sys.stderr.write("[selftest] 离线清单缺失，尝试下载…\n")
        run(["mr_gwas.py", "--fetch"], cwd=TOOLS, timeout=300)

    if gwas_ready() or QUICK:
        # 快速自检若连 fixture 都读不到，必须失败而不是 SKIP 假绿。
        case("D10 mr_gwas 离线检索", ["mr_gwas.py", "--keyword", trait,
                                      "--limit", "3"], 0, cwd=TOOLS, env=gwas_env,
             check=lambda x: x.get("hit_count", 0) > 0, group="D")
        case("D11 mr_gwas 无命中",
             ["mr_gwas.py", "--keyword", "zzz_nonexistent_trait_xyz"], 0,
             cwd=TOOLS, env=gwas_env, check=lambda x: x.get("ok") is False
             and "未命中" in (x.get("note") or ""), group="D")
        case("D12 mr_gwas 精确匹配", ["mr_gwas.py", "--keyword", exact_trait,
                                      "--exact", "--limit", "3"], 0, cwd=TOOLS,
             env=gwas_env, check=lambda x: x.get("hit_count", 0) > 0, group="D")
    else:
        for n in ("D10 mr_gwas 离线检索", "D11 mr_gwas 无命中",
                  "D12 mr_gwas 精确匹配"):
            skip(n, "opengwas.csv 不可用（网络受限），请先 --fetch", group="D")
    case("D13 mr_gwas 缺 keyword", ["mr_gwas.py"], 2, cwd=TOOLS, group="D")
    # serve_web.py --check reports (a) whether Streamlit is importable and (b) whether web_demo.py
    # is present. web_demo.py ships in an upstream repository, not in this package, so exit 2 is
    # correct here for that reason.
    #
    # The original assertion was `x.get("streamlit") is False`, which describes the host rather than
    # the tool: it passed only on a machine without Streamlit installed. What belongs in a self-test
    # is the contract — valid JSON, the promised fields, a boolean for streamlit, and a specific
    # error when Streamlit really is missing.
    def _check_serve_web(report):
        # serve_web.py checks web_demo.py BEFORE checking Streamlit, and returns on the first failure.
        # web_demo.py lives in an upstream repository, so in CI it is always absent and the error is
        # always about web_demo — never about Streamlit. Mapping the streamlit field to the expected
        # message was wrong: it only looked right on a machine where Streamlit happened to be
        # installed, which is exactly the environment-dependent mistake this check is meant to avoid.
        #
        # So assert the observable contract instead: it declines to start, reports a boolean for
        # streamlit, and names one of the two reasons it actually has.
        if not isinstance(report, dict):
            return False
        if report.get("tool") != "mr-serve-web":
            return False
        if not isinstance(report.get("streamlit"), bool):
            return False
        if report.get("ok") is not False:
            return False
        message = str(report.get("error") or "")
        if not message:
            return False
        return ("web_demo" in message) or ("streamlit" in message)

    case("D14 serve_web --check", ["serve_web.py", "--check"], 2, cwd=TOOLS,
         check=_check_serve_web, group="D")

    # 评测工具（不依赖 mragent）
    bench = os.path.join(base, "bench")
    os.makedirs(bench, exist_ok=True)
    io.open(os.path.join(bench, "acc.csv"), "w", encoding="utf-8").write(
        "MRorNot,MRorNot_gpt4o\nYes,Yes\nNo,No\nYes,Yes\nNo,No\n")
    case("D15 mr_bench 准确率", ["mr_bench.py", "--file",
                                 os.path.join(bench, "acc.csv"), "--gt",
                                 "MRorNot", "--pred", "MRorNot_gpt4o",
                                 "--mode", "accuracy"], 0, cwd=TOOLS,
         check=lambda x: x.get("ok") is True, group="D")


# ------------------------------------------------------------------ E
def group_e():
    print()
    print("=" * 78)
    print("E. 工具包：依赖 mragent 的，验证降级路径（本机无 3.12 环境）")
    print("=" * 78)
    # mr_pubmed 已改为原生 NCBI E-utilities 实现（不再 import mragent），
    # 所以原来的「无 mragent 应 exit 2」不再成立 —— 换成两条离线的确定性断言。
    _src = io.open(os.path.join(TOOLS, "mr_pubmed.py"), encoding="utf-8").read()
    _ok = "require_mragent" not in _src and "eutils.ncbi.nlm.nih.gov" in _src
    RESULTS.append({"case": "E1 mr_pubmed 已脱离 mragent", "group": "E", "ok": _ok,
                    "exit": 0, "detail": "" if _ok else "仍引用 require_mragent 或未用 E-utilities"})
    print("[%s] %-40s %s" % ("PASS" if _ok else "FAIL", "E1 mr_pubmed 已脱离 mragent", ""))
    case("E2 mr_pubmed --num 0 参数校验",
         ["mr_pubmed.py", "--keyword", "x", "--num", "0"], 2, cwd=TOOLS,
         check=lambda x: "正整数" in (x.get("error") or ""), group="E")
    case("E3 mr_synonyms 缺 key", ["mr_synonyms.py", "--term", "BMI"], 2,
         cwd=TOOLS, check=lambda x: "UMLS" in (x.get("error") or ""), group="E")
    case("E4 mr_llm 缺 key", ["mr_llm.py", "--prompt", "hi"], 2, cwd=TOOLS,
         check=lambda x: "key" in (x.get("error") or ""), group="E")
    # 换成离线确定性的用例：指向一个必然拒绝连接的端口。
    # 原来这条是"无 mragent 应 exit 2"，但 mr_llm 已改为原生实现，
    # 带 key 时会真去打 api.openai.com（401，非确定性），不适合做单测。
    # 断言「存在可读的连接失败原因」即可：直连时在 error，经代理时
    # （宿主设了 http_proxy）在 hint。写死其中一个位置会随网络环境假失败。
    case("E5 mr_llm 服务不可达",
         ["mr_llm.py", "--prompt", "hi", "--model-type", "ollama",
          "--model", "llama3", "--base-url", "http://127.0.0.1:1"], 1,
         cwd=TOOLS,
         check=lambda x: "无法连接" in ((x.get("error") or "")
                                        + (x.get("hint") or "")), group="E")
    case("E6 mr_eval 缺参数", ["mr_eval.py"], 2, cwd=TOOLS, group="E")
    case("E7 mr_eval --mrornot 缺 exposure",
         ["mr_eval.py", "--mrornot", "--outcome", "x"], 2, cwd=TOOLS, group="E")
    # online 模式不再复刻上游那套已失效的 HTML 爬虫，改为要求 OpenGWAS JWT。
    # 断言：无 JWT 时 exit 2，且提示里要说明上游行为已失效、本工具不复刻。
    case("E8 mr_gwas online 无 JWT",
         ["mr_gwas.py", "--keyword", "BMI", "--mode", "online"], 2, cwd=TOOLS,
         check=lambda x: "JWT" in (x.get("error") or "")
         and "失效" in (x.get("hint") or ""), group="E")
    # 假 JWT 应当被 OpenGWAS 拒绝（HTTP 401）并在本工具里变成结构化错误，
    # 而不是抛出堆栈。这条会真的打一次网络（--quick 时跳过）。
    if not QUICK:
        case("E9 mr_gwas online 假 JWT 被拒",
             ["mr_gwas.py", "--keyword", "BMI", "--mode", "online"], 1, cwd=TOOLS,
             env={"OPENGWAS_JWT": "bogus.jwt.value"},
             check=lambda x: "401" in (x.get("error") or ""), group="E")
    else:
        skip("E9 mr_gwas online 假 JWT 被拒", "--quick 跳过真实网络", group="E")


# ------------------------------------------------------------------ F/G
def group_fg():
    print()
    print("=" * 78)
    print("F. 参数契约：缺 required 参数必须返回结构化 JSON（exit 2）")
    print("=" * 78)
    for name, script, cwd, extra in [
            ("F1 mr_pubmed 无参数", "mr_pubmed.py", TOOLS, []),
            ("F2 mr_gwas 无参数", "mr_gwas.py", TOOLS, []),
            ("F3 mr_synonyms 缺 --term", "mr_synonyms.py", TOOLS, []),
            ("F4 mr_llm 缺 --prompt", "mr_llm.py", TOOLS, []),
            ("F5 mr_eval 无参数", "mr_eval.py", TOOLS, []),
            ("F6 mr_bench 无参数", "mr_bench.py", TOOLS, []),
            ("F7 export_results 缺目录", "export_results.py", TOOLS, []),
            ("F8 edit_csv 缺 --dir/--file", "edit_csv.py", TOOLS, []),
            ("F9 run_mr 缺 --mode", "run_mr.py", SCRIPTS, []),
    ]:
        case(name, [script] + extra, 2, cwd=cwd, group="F",
             check=lambda x: bool(x.get("error")))

    print()
    print("G. --help 不应被当成错误（exit 0）")
    print("-" * 78)
    for name, script, cwd in [("G1 mr_gwas --help", "mr_gwas.py", TOOLS),
                              ("G2 run_mr --help", "run_mr.py", SCRIPTS),
                              ("G3 edit_csv --help", "edit_csv.py", TOOLS),
                              ("G4 mr_bench --help", "mr_bench.py", TOOLS),
                              ("G5 summarize --help", "summarize_output.py", SCRIPTS),
                              ("G6 mr_prompt --help", "mr_prompt.py", TOOLS),
                              ("G7 mr_pubmed --help", "mr_pubmed.py", TOOLS)]:
        rc, out, _ = run([script, "--help"], cwd=cwd)
        ok = rc == 0 and "usage" in out.lower()
        RESULTS.append({"case": name, "group": "G", "ok": ok, "exit": rc,
                        "detail": "" if ok else "stdout前80=%r" % out[:80]})
        print("[%s] %-40s exit=%r" % ("PASS" if ok else "FAIL", name, rc))


# ------------------------------------------------------------------ H
def group_h():
    print()
    print("=" * 78)
    print("H. 开源卫生：不应出现硬编码凭据")
    print("=" * 78)
    import re
    pats = [re.compile(r"sk-[A-Za-z0-9]{20,}"),
            re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
            re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.I)]  # API keys/JWT/UUID keys
    bad = []
    for root, dirs, files in os.walk(SKILL_ROOT):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git")]
        for fn in files:
            if not fn.endswith((".py", ".md")):
                continue
            p = os.path.join(root, fn)
            try:
                txt = io.open(p, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            for pat in pats:
                if pat.search(txt):
                    bad.append(os.path.relpath(p, SKILL_ROOT))
    ok = not bad
    RESULTS.append({"case": "H1 无硬编码凭据", "group": "H", "ok": ok,
                    "exit": 0, "detail": ",".join(bad)})
    print("[%s] %-40s %s" % ("PASS" if ok else "FAIL", "H1 无硬编码凭据",
                             "" if ok else bad))

    # 仓库不该带着 10MB 第三方数据
    csv_present = os.path.exists(os.path.join(SKILL_ROOT, "opengwas.csv"))
    RESULTS.append({"case": "H2 opengwas.csv 未入库", "group": "H",
                    "ok": not csv_present, "exit": 0,
                    "detail": "存在于技能目录（应由 install.py 放到全局缓存）"
                              if csv_present else ""})
    print("[%s] %-40s %s" % ("PASS" if not csv_present else "FAIL",
                             "H2 opengwas.csv 未入库",
                             "技能目录内存在副本" if csv_present else "干净"))

    # 安装复制规则必须排除用户下载到技能根目录的第三方清单。
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "mragent_install", os.path.join(SKILL_ROOT, "install.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        excluded = "opengwas.csv" in module._ignore(SKILL_ROOT, ["opengwas.csv"])
        RESULTS.append({"case": "H3 安装排除第三方清单", "group": "H",
                        "ok": excluded, "exit": 0, "detail": ""})
        print("[%s] %-40s" % ("PASS" if excluded else "FAIL", "H3 安装排除第三方清单"))
    except Exception as exc:
        RESULTS.append({"case": "H3 安装排除第三方清单", "group": "H",
                        "ok": False, "exit": 0, "detail": str(exc)})
        print("[FAIL] H3 安装排除第三方清单 %s" % exc)

    # Codex / DeepSeek Harness 的安装根目录可配置，且默认路径稳定。
    old = {key: os.environ.get(key) for key in ("CODEX_HOME", "DSH_HOME")}
    try:
        os.environ["CODEX_HOME"] = os.path.join(SKILL_ROOT, ".test-codex-home")
        os.environ["DSH_HOME"] = os.path.join(SKILL_ROOT, ".test-dsh-home")
        tg = module.targets()
        ok = (tg["codex"] == os.path.join(os.environ["CODEX_HOME"], "skills", "mr-agent")
              and tg["deepseek"] == os.path.join(os.environ["DSH_HOME"], "skills", "mr-agent"))
        RESULTS.append({"case": "H4 Codex / DeepSeek 安装根目录可配置", "group": "H",
                        "ok": ok, "exit": 0, "detail": ""})
        print("[%s] %-40s" % ("PASS" if ok else "FAIL", "H4 Codex / DeepSeek 安装根目录可配置"))
    except Exception as exc:
        RESULTS.append({"case": "H4 Codex / DeepSeek 安装根目录可配置", "group": "H",
                        "ok": False, "exit": 0, "detail": str(exc)})
        print("[FAIL] H4 Codex / DeepSeek 安装根目录可配置 %s" % exc)
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # 批量安装多个目标时，备份目录名会落在同一秒。
    # 修复前 shutil.move 到已存在目录会静默把源移进去，
    # 降级分支的 copytree 则直接 FileExistsError —— 实测装到第 2 个就崩。
    try:
        import importlib.util as _iu
        _spec = _iu.spec_from_file_location(
            "mragent_install_bak", os.path.join(SKILL_ROOT, "install.py"))
        _mod = _iu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        _tmp = tempfile.mkdtemp(prefix="mr-agent-bak-")
        _old_root = _mod.BACKUP_ROOT
        try:
            _mod.BACKUP_ROOT = os.path.join(_tmp, "backups")
            made = []
            for i in range(3):
                _dst = os.path.join(_tmp, "src%d" % i, "mr-agent")
                os.makedirs(_dst, exist_ok=True)
                with io.open(os.path.join(_dst, "SKILL.md"), "w",
                             encoding="utf-8") as fh:
                    fh.write("stub")
                made.append(_mod.backup_existing(_dst))
            ok = (len(set(made)) == 3
                  and all(os.path.isfile(os.path.join(b, "SKILL.md"))
                          for b in made)
                  and not any(os.path.exists(os.path.join(b, "mr-agent"))
                              for b in made))
            detail = "" if ok else "备份路径重复或错位: %r" % (made,)
        finally:
            _mod.BACKUP_ROOT = _old_root
            shutil.rmtree(_tmp, ignore_errors=True)
        RESULTS.append({"case": "H5 备份目录同秒不撞车", "group": "H",
                        "ok": ok, "exit": 0, "detail": detail})
        print("[%s] %-40s %s" % ("PASS" if ok else "FAIL",
                                 "H5 备份目录同秒不撞车", detail))
    except Exception as exc:
        RESULTS.append({"case": "H5 备份目录同秒不撞车", "group": "H",
                        "ok": False, "exit": 0, "detail": str(exc)})
        print("[FAIL] H5 备份目录同秒不撞车 %s" % exc)


# ------------------------------------------------------------------ I
def group_i():
    print()
    print("=" * 78)
    print("I. 上游能力对齐：提示词库 / 不复刻已失效的爬虫")
    print("=" * 78)
    import ast
    import re

    def mrprompt(*args):
        rc, out, _ = run(["mr_prompt.py"] + list(args), cwd=TOOLS)
        try:
            return rc, json.loads(out)
        except Exception:
            return rc, {}

    # I1 数量与分组
    rc, d = mrprompt("--list")
    n_main = len((d.get("groups") or {}).get("main") or [])
    n_abl = len((d.get("groups") or {}).get("step9_ablation") or [])
    ok = rc == 0 and d.get("total") == 22 and n_main == 10 and n_abl == 12
    RESULTS.append({"case": "I1 提示词库 22 个（10 主 + 12 消融）", "group": "I",
                    "ok": ok, "exit": rc,
                    "detail": "main=%s ablation=%s total=%s" % (n_main, n_abl, d.get("total"))})
    print("[%s] %-40s main=%s ablation=%s" % ("PASS" if ok else "FAIL",
          "I1 提示词库 22 个（10 主 + 12 消融）", n_main, n_abl))

    # I2 主模板原文与上游源码逐字一致（需要上游仓库；没有就跳过）
    up = os.path.join(os.path.dirname(SKILL_ROOT), "MRAgent-upstream",
                      "mragent", "template_text.py")
    if os.path.exists(up):
        tree = ast.parse(io.open(up, encoding="utf-8", errors="replace").read())
        upstream = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) \
                    and isinstance(node.value, ast.Constant) \
                    and isinstance(node.value.value, str):
                upstream[node.targets[0].id] = node.value.value
        lib = json.load(io.open(os.path.join(TOOLS, "prompts.json"), encoding="utf-8"))
        diff = [k for k, v in lib["main"].items() if upstream.get(k) != v["text"]]
        ok = not diff and len(lib["main"]) == 10
        RESULTS.append({"case": "I2 主模板与上游逐字一致", "group": "I", "ok": ok,
                        "exit": 0, "detail": ("不一致: %s" % diff) if diff else ""})
        print("[%s] %-40s %s" % ("PASS" if ok else "FAIL",
                                 "I2 主模板与上游逐字一致", diff or "10/10 一致"))
    else:
        skip("I2 主模板与上游逐字一致", "本机没有 MRAgent-upstream 仓库", group="I")

    # I3 渲染
    rc, d = mrprompt("--render", "synonyms_text", "--var", "OE=back pain")
    ok = rc == 0 and d.get("ok") and "back pain" in (d.get("rendered") or "") \
        and d.get("unused_vars") == []
    RESULTS.append({"case": "I3 模板渲染", "group": "I", "ok": bool(ok), "exit": rc,
                    "detail": "" if ok else "rendered=%r" % (d.get("rendered") or "")[:80]})
    print("[%s] %-40s" % ("PASS" if ok else "FAIL", "I3 模板渲染"))

    # I4 缺占位符必须 exit 2 且指明缺哪个
    case("I4 渲染缺占位符", ["mr_prompt.py", "--render", "pubmed_text_obo",
                             "--var", "Outcome=x"], 2, cwd=TOOLS,
         check=lambda x: "缺少占位符" in (x.get("error") or "")
         and "abstract" in (x.get("error") or ""), group="I")

    # I5 名字写错要有近似提示
    case("I5 模板名写错的近似提示",
         ["mr_prompt.py", "--show", "LLM_MR_templat"], 2, cwd=TOOLS,
         check=lambda x: "近似名" in (x.get("hint") or ""), group="I")

    # I6 step9 消融变体的 6 个变体 × 2 个模型都要在
    lib = json.load(io.open(os.path.join(TOOLS, "prompts.json"), encoding="utf-8"))
    variants = {v["variant"] for v in lib["step9_ablation"].values()}
    models = {v["model"] for v in lib["step9_ablation"].values()}
    ok = len(variants) == 6 and models == {"MR", "MR_MOE"}
    RESULTS.append({"case": "I6 消融变体 6 组 × 2 模型", "group": "I", "ok": ok,
                    "exit": 0, "detail": "variants=%s models=%s" % (sorted(variants), sorted(models))})
    print("[%s] %-40s %s" % ("PASS" if ok else "FAIL", "I6 消融变体 6 组 × 2 模型",
                             sorted(variants)))

    # I7 mr_gwas 不得再调用上游那套已失效的 HTML 爬虫
    src = io.open(os.path.join(TOOLS, "mr_gwas.py"), encoding="utf-8").read()
    code = re.sub(r'(?s)""".*?"""', "", src)  # 去掉 docstring，只看代码
    ok = "check_keyword_in_opengwas(" not in code and "gwas.mrcieu.ac.uk/datasets" not in code
    RESULTS.append({"case": "I7 不复刻失效爬虫", "group": "I", "ok": ok, "exit": 0,
                    "detail": "" if ok else "代码里仍调用上游爬虫"})
    print("[%s] %-40s" % ("PASS" if ok else "FAIL", "I7 不复刻失效爬虫"))

    # I8 这三个工具的原子能力本来就是公开 REST，不该被迫依赖整个 mragent
    freed = {}
    for fn in ("mr_pubmed.py", "mr_synonyms.py", "mr_llm.py"):
        body = io.open(os.path.join(TOOLS, fn), encoding="utf-8").read()
        freed[fn] = "require_mragent(" not in body
    ok = all(freed.values())
    RESULTS.append({"case": "I8 三工具已脱离 mragent", "group": "I", "ok": ok,
                    "exit": 0, "detail": str(freed)})
    print("[%s] %-40s %s" % ("PASS" if ok else "FAIL", "I8 三工具已脱离 mragent",
                             "" if ok else freed))

    # I9 mr_llm 的线上请求形状（本地起一个 OpenAI 兼容 mock 服务真发一次）
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen = {}

    class _H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            seen["path"] = self.path
            seen["auth"] = self.headers.get("Authorization") or ""
            try:
                seen["body"] = json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                seen["body"] = {}
            out = json.dumps({"choices": [{"message": {"content": "MOCK"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        rc, out, _ = run(["mr_llm.py", "--prompt", "PING", "--model", "gpt-4o",
                          "--base-url", "http://127.0.0.1:%d/v1" % srv.server_address[1],
                          "--api-key", "sk-selftest"], cwd=TOOLS)
        body = seen.get("body") or {}
        msgs = body.get("messages") or []
        ok = (rc == 0 and seen.get("path") == "/v1/chat/completions"
              and seen.get("auth", "").startswith("Bearer sk-selftest")
              and body.get("model") == "gpt-4o" and body.get("seed") == 42
              and len(msgs) == 2
              and msgs[0].get("content") == "You are a helpful biomedical scientist."
              and msgs[1].get("content") == "PING")
        RESULTS.append({"case": "I9 mr_llm 线上请求形状", "group": "I", "ok": ok,
                        "exit": rc,
                        "detail": "" if ok else "path=%s body=%s" % (seen.get("path"), body)})
        print("[%s] %-40s exit=%r" % ("PASS" if ok else "FAIL",
                                      "I9 mr_llm 线上请求形状", rc))
    finally:
        srv.shutdown()

    # I10 文本文件一律 LF —— .gitattributes 声明了 `* text=auto eol=lf`。
    # 这不是洁癖：仓库里的 .py 带 shebang，CRLF 会让 Linux 上执行时
    # 变成 "#!/usr/bin/env python\r"，内核找不到解释器且只报 "not found"。
    exts = (".py", ".md", ".json", ".yml", ".yaml", ".example", ".txt",
            ".cfg", ".toml", ".svg")
    crlf = []
    for root, dirs, files in os.walk(SKILL_ROOT):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        for fn in files:
            if not fn.endswith(exts):
                continue
            fp = os.path.join(root, fn)
            try:
                if b"\r\n" in io.open(fp, "rb").read():
                    crlf.append(os.path.relpath(fp, SKILL_ROOT))
            except OSError:
                continue
    ok = not crlf
    RESULTS.append({"case": "I10 文本文件行尾为 LF", "group": "I", "ok": ok,
                    "exit": 0, "detail": ",".join(crlf[:6]) if crlf else ""})
    print("[%s] %-40s %s" % ("PASS" if ok else "FAIL", "I10 文本文件行尾为 LF",
                             "" if ok else crlf[:6]))


# ------------------------------------------------------------------ J
def group_j(base):
    """SMR 工具：参数门禁（防静默丢 flag）+ 数值对官方金标准。"""
    print()
    print("=" * 78)
    print("J. mr_smr.py：参数门禁 / 数值校准")
    print("=" * 78)
    import importlib.util as _iu

    SMR = os.path.join(TOOLS, "mr_smr.py")

    def load_smr():
        spec = _iu.spec_from_file_location("mragent_mr_smr", SMR)
        mod = _iu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    # J1 preflight 必须始终是合法 JSON，且 ok 与「是否找到官方二进制」一致。
    # 无官方二进制时 ok=false，但绝不能退化成非 JSON（把异常堆栈打到 stdout）。
    case("J1 preflight 恒返回 JSON",
         [SMR, "preflight"], 0, env={"SMR_BIN": ""},
         check=lambda d: ("official" in d and "native" in d
                          and isinstance(d["official"].get("found"), bool)
                          and d.get("ok") == d["official"]["found"]),
         group="J")

    # J2/J3 契约：参数错误必须 exit 2 且 stdout 仍是 JSON
    case("J2 缺子命令 exit 2 + JSON", [SMR], 2, group="J")
    case("J3 ld 缺 --bfile exit 2 + JSON", [SMR, "ld"], 2, group="J")
    # dump-besd 没给 --out 时必须拒绝（官方会往 CWD 乱写文件）
    case("J4 dump-besd 缺 --out exit 2", [SMR, "dump-besd", "--besd", "x"],
         2, group="J")

    try:
        mod = load_smr()
    except Exception as exc:
        RESULTS.append({"case": "J5 载入 mr_smr 模块", "group": "J", "ok": False,
                        "exit": 0, "detail": str(exc)})
        print("[FAIL] J5 载入 mr_smr 模块 %s" % exc)
        return

    # J5 参数门禁：analyze 解析器里暴露的每个业务 flag，都必须在
    # OFFICIAL_*_FLAGS 表里有对应项 —— 否则它会被静默丢弃，
    # 用户以为加了参数，实际官方根本没收到。这是最容易悄悄出错的点。
    import argparse as _ap
    ap = mod.build_parser()
    sub = [x for x in ap._subparsers._group_actions
           if isinstance(x, _ap._SubParsersAction)][0]
    an = sub.choices["analyze"]
    SKIP = {"--help", "--version", "--smr-bin", "--engine", "--raw",
            "--esd", "--flist",          # 兜底入口 / native 专用
            "--bfile", "--gwas", "--beqtl", "--out", "--thread-num"}
    # 注意要比 dest（Namespace 属性名）而不是 flag 字面量：
    # 本工具刻意对部分 flag 用了更短的名字（--ld-upper vs 官方
    # --ld-upper-limit，--describe-cis vs 官方 --descriptive-cis），
    # 比字面量会假失败。dest 相同才是"这个值真的会被转发"的充分条件。
    tabled = set(f for f, _ in mod.OFFICIAL_OPT_FLAGS)
    tabled |= set(f for f, _ in mod.OFFICIAL_BOOL_FLAGS)
    tabled_dests = set(a2 for _, a2 in mod.OFFICIAL_OPT_FLAGS)
    tabled_dests |= set(a2 for _, a2 in mod.OFFICIAL_BOOL_FLAGS)
    skip_dests = set(x.lstrip("-").replace("-", "_") for x in SKIP)
    parser_dests = {}
    for act in an._actions:
        d = getattr(act, "dest", None)
        if d and d not in skip_dests and d != "help":
            parser_dests[d] = act.option_strings
    orphan = sorted("%s(dest=%s)" % (parser_dests[d][0], d)
                    for d in parser_dests if d not in tabled_dests)
    ok = not orphan
    RESULTS.append({"case": "J5 每个 flag 都会送到官方", "group": "J", "ok": ok,
                    "exit": 0,
                    "detail": "" if ok else "这些 flag 没有翻译表项: %s" % orphan})
    print("[%s] %-40s %s" % ("PASS" if ok else "FAIL",
                             "J5 每个 flag 都会送到官方",
                             "" if ok else orphan))

    # J6 反向：翻译表里的 dest 解析器必须存在，否则永远传不出去（死条目）
    unknown = sorted(tabled_dests - set(parser_dests))
    ok = not unknown
    RESULTS.append({"case": "J6 翻译表无失效项", "group": "J", "ok": ok,
                    "exit": 0,
                    "detail": "" if ok else "表里有但解析器没有: %s" % unknown})
    print("[%s] %-40s %s" % ("PASS" if ok else "FAIL", "J6 翻译表无失效项",
                             "" if ok else unknown))

    # J7 全填一遍，逐个核对官方 flag 真的被生成（含名字不同的映射）
    VARGS = ["--bfile", "ref", "--gwas", "g.ma", "--beqtl", "e", "--out", "r",
             "--thread-num", "4", "--engine", "official"]
    seen = set()
    for act in an._actions:
        f = next((x for x in (act.option_strings or []) if x.startswith("--")), None)
        if not f or f in SKIP or f in seen:
            continue
        seen.add(f)
        if isinstance(act, (_ap._StoreTrueAction, _ap._StoreFalseAction)):
            VARGS.append(f)
        elif act.choices:
            VARGS += [f, str(act.choices[0])]
        elif act.type is int:
            VARGS += [f, "4"]
        elif act.type is float:
            VARGS += [f, "0.5"]
        else:
            VARGS += [f, "V"]
    a = ap.parse_args(["analyze"] + VARGS)
    args = ["--bfile", a.bfile, "--gwas-summary", a.gwas]
    for x in a.beqtl:
        args += ["--beqtl-summary", x]
    args += ["--out", a.out or "r", "--thread-num", str(a.thread_num)]
    mod.append_official_flags(args, a)
    BASE = {"--bfile", "--gwas-summary", "--beqtl-summary", "--out",
            "--thread-num"}
    missing = sorted(tabled - set(args))
    extra = sorted(x for x in args if x.startswith("--")
                   and x not in tabled and x not in BASE)
    ok = not missing and not extra
    RESULTS.append({"case": "J7 官方 flag 生成完整", "group": "J", "ok": ok,
                    "exit": 0,
                    "detail": "" if ok else "缺=%s 多=%s" % (missing, extra)})
    print("[%s] %-40s %s" % ("PASS" if ok else "FAIL", "J7 官方 flag 生成完整",
                             "" if ok else "缺=%s 多=%s" % (missing, extra)))

    # J8 回归保护：dump-besd 的 --query 是「eQTL p 值阈值」不是「取前 N 条」。
    # 早期实现写成 default=5，官方直接报错
    # "--query should be within the range from 0 to 1"。
    qdef = None
    for act in sub.choices["dump-besd"]._actions:
        if "--query" in (act.option_strings or []):
            qdef = act.default
    ok = (qdef == 1.0)
    RESULTS.append({"case": "J8 dump-besd --query 默认=1", "group": "J", "ok": ok,
                    "exit": 0, "detail": "" if ok else "default=%r" % (qdef,)})
    print("[%s] %-40s" % ("PASS" if ok else "FAIL", "J8 dump-besd --query 默认=1"))

    # J9 write_esd_from_query 往返自洽：合成 query 表 -> ESD 文件 -> 读回一致
    try:
        tmp = os.path.join(base, "esdrt")
        os.makedirs(tmp, exist_ok=True)
        recs = [dict(SNP="rs%02d" % i, Chr="2", BP=str(2000 + i * 10),
                     A1="C", A2="T", Freq="0.31", Probe="cg01", Probe_Chr="2",
                     Probe_bp="2050", Gene="G1", Orientation="+",
                     b="0.1%d" % i, SE="0.02", p="1e-9")
                for i in range(1, 4)]
        recs.append(dict(recs[0], SNP="rs99", Probe="cg02", Probe_bp="9999"))
        pref = os.path.join(tmp, "q")
        made = mod.write_esd_from_query(recs, pref)
        fl = mod.read_flist(pref + ".flist")
        e1 = mod.read_esd(os.path.join(tmp, "q_1.esd"))
        ok = (len(made) == 2 and len(fl) == 2
              and len(e1) == 3
              and abs(e1["rs01"]["b"] - 0.11) < 1e-9
              and e1["rs02"]["bp"] == 2020
              and fl[0]["probe"] == "cg01"
              and os.path.basename(fl[0]["esd"]) == "q_1.esd")
        detail = "" if ok else "made=%d flist=%d esd=%d" % (
            len(made), len(fl), len(e1))
    except Exception as exc:
        ok, detail = False, "%s: %s" % (type(exc).__name__, exc)
    RESULTS.append({"case": "J9 query->ESD 往返自洽", "group": "J", "ok": ok,
                    "exit": 0, "detail": detail})
    print("[%s] %-40s %s" % ("PASS" if ok else "FAIL", "J9 query->ESD 往返自洽",
                             detail))

    # J10 native 引擎数值对官方金标准。
    # fixture 由确定性生成器现造（种子固定 => 逐字节相同），
    # 金标准来自官方 smr 1.3.1 在同一数据集上的 --beqtl-summary 分析。
    fix = os.path.join(base, "fixture")
    gen = os.path.join(SKILL_ROOT, "tests", "gen_smr_fixture.py")
    rc, _o, _e = run([gen, fix], cwd=SKILL_ROOT)
    if rc != 0:
        RESULTS.append({"case": "J10 native SMR 对官方金标准", "group": "J",
                        "ok": False, "exit": rc,
                        "detail": "fixture 生成失败 rc=%r" % (rc,)})
        print("[FAIL] J10 native SMR 对官方金标准 fixture 生成失败")
    else:
        def _golden(d):
            if not d.get("results"):
                return False
            r = d["results"][0]
            # native 与官方在 b/se/p 上一致到约 6 位有效数字；
            # 差异来自 ESD 文本只保留 8 位小数（BESD 内部精度更高）。
            return (abs(float(r["b_SMR"]) - 0.565590) < 1e-5
                    and abs(float(r["se_SMR"]) - 0.130691) < 1e-5
                    and abs(float(r["p_SMR"]) - 1.506901e-05) < 1e-9
                    and int(r["nsnp_HEIDI"]) == 6)

        case("J10 native SMR 对官方金标准",
             [SMR, "analyze", "--engine", "native",
              "--bfile", os.path.join(fix, "ref"),
              "--gwas", os.path.join(fix, "gwas.ma"),
              "--flist", os.path.join(fix, "eqtl.flist"),
              "--out", os.path.join(fix, "native_out")],
             0, env={"SMR_BIN": ""}, check=_golden, group="J")

    # J14 下载请求必须带非默认 UA。官方下载站的 WAF 对 urllib 默认 UA
    #     （Python-urllib/3.x）直接回 403 Forbidden，换浏览器 UA 立刻 200。
    #     这个缺陷原先只有真联网才会暴露，所以离线也要把请求头钉住。
    def _j14():
        req = mod.download_request("https://example.invalid/x.zip")
        hdr = req.headers or {}
        ua = hdr.get("User-agent") or hdr.get("User-Agent") or ""
        return bool(ua) and "urllib" not in ua.lower() and ua == mod.DOWNLOAD_UA
    doc_ok("J14 下载请求带浏览器 UA", _j14(),
           "download_request() 未带非默认 UA —— 官方下载站会直接回 403",
           group="J")

    # J16 `--raw --flag` 的空格写法必须可用。
    #     argparse 会把以 - 开头且不含空格的值当成选项，导致
    #     `--raw --heidi-off` 报 usage 错。_normalize_argv() 负责规范化。
    def _j16():
        if not hasattr(mod, "_normalize_argv"):
            return False
        f = mod._normalize_argv
        return (f(["--raw", "--heidi-off", "--out", "x"])
                == ["--raw=--heidi-off", "--out", "x"]
                and f(["--raw", "--trans", "--out", "x"])
                == ["--raw=--trans", "--out", "x"]
                and f(["--out", "x"]) == ["--out", "x"]
                and f(["--raw"]) == ["--raw"])
    doc_ok("J16 --raw --flag 空格写法可用", _j16(),
           "_normalize_argv() 未启用或转换不完整", group="J")

    # J15 拿同一请求头向真实下载站发一个 1 字节 Range 请求，确认真的被放行。
    #     J14 只能证明"请求头写对了"，证明不了"服务端认"。
    if QUICK:
        skip("J15 官方下载站放行该请求头", "--quick 跳过网络探测", group="J")
    else:
        def _j15():
            import urllib.request
            k = mod.platform_key()
            rel = mod.SMR_RELEASES.get(k) or mod.SMR_RELEASES.get((k[0], k[1]))
            if not rel:
                return None
            req = mod.download_request(rel[1], {"Range": "bytes=0-0"})
            with urllib.request.urlopen(req, timeout=45) as resp:
                return resp.status in (200, 206)
        try:
            _v = _j15()
        except Exception as exc:
            _v = False
            print("      J15 异常: %s: %s" % (type(exc).__name__, exc))
        if _v is None:
            skip("J15 官方下载站放行该请求头", "当前平台没有官方预编译包", group="J")
        else:
            doc_ok("J15 官方下载站放行该请求头", _v,
                   "带浏览器 UA 的请求仍被拒 —— 下载域名、UA 策略或网络可能已变",
                   group="J")

    # J11 / J12 需要官方二进制：没有就 SKIP（而不是假失败）
    binpath = mod.find_smr(None)
    if not binpath:
        skip("J11 make-besd 生成 BESD", "未找到官方 smr 二进制", group="J")
        skip("J12 official 引擎数值", "未找到官方 smr 二进制", group="J")
        skip("J13 official 子命令透传", "未找到官方 smr 二进制", group="J")
        return
    env = {"SMR_BIN": binpath}
    besd = os.path.join(fix, "eqtl")
    case("J11 make-besd 生成 BESD",
         [SMR, "make-besd", "--flist", os.path.join(fix, "eqtl.flist"),
          "--out", besd], 0, env=env,
         check=lambda d: (d.get("ok") and len(d.get("products", [])) >= 3
                          and all(os.path.exists(p["path"])
                                  for p in d["products"])),
         group="J")
    case("J12 official 引擎数值",
         [SMR, "analyze", "--engine", "official", "--bfile", os.path.join(fix, "ref"),
          "--gwas", os.path.join(fix, "gwas.ma"), "--beqtl", besd,
          "--out", os.path.join(fix, "official_out")], 0, env=env,
         check=lambda d: bool(d.get("results")) and abs(
             float(d["results"][0]["b_SMR"]) - 0.56559) < 1e-5,
         group="J")

    # J13 official 子命令必须能原样透传本工具没显式列出的 flag
    case("J13 official 子命令透传",
         [SMR, "official", "--", "--beqtl-summary", besd, "--query", "5e-8",
          "--out", os.path.join(fix, "rawq")], 0, env=env,
         check=lambda d: d.get("ok") and d.get("outputs"),
         group="J")


# ------------------------------------------------------------------ K
# 多语言文档一致性。加这一组的原因很具体：SMR 段落曾经只同步了英文和简体中文，
# 日 / 西 / 法三份概览静默掉队，而没有任何用例看得出来。文档漂移必须能被测出来。
LANGS = ["", ".zh-CN", ".ja", ".es", ".fr"]
DOCLANGS = ["en", "zh-CN", "ja", "es", "fr"]


def read(rel):
    """读仓库内文件；不存在返回 None（安装位可能裁剪过文件）。"""
    p = os.path.join(SKILL_ROOT, rel)
    if not os.path.exists(p):
        return None
    return io.open(p, encoding="utf-8").read()


def group_k():
    # K1 五份 README 都必须提到 SMR
    missing = []
    for sfx in LANGS:
        s = read("README%s.md" % sfx)
        if s is None:
            missing.append("README%s.md 不存在" % sfx)
        elif "SMR" not in s:
            missing.append("README%s.md 未提及 SMR" % sfx)
    doc_ok("K1 五语言 README 均含 SMR", not missing, "; ".join(missing))

    # K2 README 里的 smr.md 链接必须解析得到真实文件
    bad = []
    for sfx in LANGS:
        s = read("README%s.md" % sfx) or ""
        for t in re.findall(r"\]\(([^)]*smr\.md)\)", s):
            if not os.path.exists(os.path.join(SKILL_ROOT, t)):
                bad.append("README%s.md -> %s" % (sfx, t))
    doc_ok("K2 README 的 smr.md 链接可解析", not bad, "; ".join(bad))

    # K3 五份 getting-started 都必须有 SMR 章节
    missing = []
    for lg in DOCLANGS:
        s = read("docs/%s/getting-started.md" % lg)
        if s is None:
            missing.append("docs/%s/getting-started.md 不存在" % lg)
        elif "SMR / HEIDI" not in s:
            missing.append("docs/%s 缺 SMR / HEIDI 章节" % lg)
    doc_ok("K3 五语言 getting-started 均有 SMR 章节", not missing, "; ".join(missing))

    # K4 docs 在子目录里，相对路径必须是 ../../references/smr.md
    bad = []
    for lg in DOCLANGS:
        s = read("docs/%s/getting-started.md" % lg) or ""
        for t in re.findall(r"\]\(([^)]*smr\.md)\)", s):
            target = os.path.normpath(os.path.join(SKILL_ROOT, "docs", lg, t))
            if not t.startswith("../../") or not os.path.exists(target):
                bad.append("docs/%s -> %s" % (lg, t))
    doc_ok("K4 docs 的 smr.md 相对路径正确", not bad, "; ".join(bad))

    # K5 全仓库 markdown 里指向 smr.md 的链接都不是死链
    bad = []
    for root, dirs, files in os.walk(SKILL_ROOT):
        dirs[:] = [d for d in dirs
                   if d not in (".git", "mragent-runs", "__pycache__",
                                ".pytest_cache", ".mypy_cache")]
        for fn in files:
            if not fn.endswith(".md"):
                continue
            p = os.path.join(root, fn)
            try:
                s = io.open(p, encoding="utf-8").read()
            except Exception:
                continue
            for t in re.findall(r"\]\(([^)#?]*smr\.md)\)", s):
                if not os.path.exists(os.path.normpath(os.path.join(root, t))):
                    bad.append("%s -> %s" % (os.path.relpath(p, SKILL_ROOT), t))
    doc_ok("K5 全仓库 smr.md 链接无死链", not bad, "; ".join(bad))


# 声明过用例数的文件。CHANGELOG 刻意排除：它记录的是"当时是多少"，
# 历史条目本来就不该跟着变。
COUNT_FILES = ["Makefile", "CONTRIBUTING.zh-CN.md", "README.zh-CN.md", "SKILL.md",
               "references/upstream-diff.md"]
COUNT_RE = re.compile(r"(\d+)\s*条(?:自检用例|用例|，|\))")


def doc_case_count():
    """K6：文档声明的用例数必须等于实际用例数。

    这个数字历史上漂移过三次（81 / 81 / 95 各留了一处），
    所以值得用一条用例钉住。必须在所有分组跑完之后调用。
    """
    expected = len(RESULTS) + 1          # 加上本用例自身
    found, bad, seen = {}, [], False
    for rel in COUNT_FILES:
        s = read(rel)
        if s is None:
            continue
        seen = True
        for n in COUNT_RE.findall(s):
            found.setdefault(int(n), []).append(rel)
    for n, where in sorted(found.items()):
        if n != expected:
            bad.append("%s 声明 %d，实际 %d" % (sorted(set(where))[0], n, expected))
    if not seen:
        skip("K6 文档用例数声明一致", "未找到任何声明用例数的文件", group="K")
        return
    if not found:
        bad.append("在 %s 中未找到 'N 条' 形式的用例数声明" % ", ".join(COUNT_FILES))
    doc_ok("K6 文档用例数声明一致", not bad, "; ".join(bad))


# ---------------------------------------------------------------- L. 文档命令面
# 教训来源：SKILL.md 长期写着 `preflight.py --json`，而该 flag 根本不存在。
# 文档示例从没被执行过，所以错了很久没人发现。这一组把「文档里写的命令」
# 也当成代码来测：命令引用的脚本必须存在，用到的 flag 必须被工具接受。

DOC_CMD_RE = re.compile(r"python\s+(?:\./)?((?:tools|scripts)/[\w.]+\.py)([^\n`]*)")
DOC_FLAG_RE = re.compile(r"(?<!\S)(--[a-z][\w-]*)")
SRC_FLAG_RE = re.compile(r'"(--[a-z][\w-]*)"')


def accepted_flags(script):
    """工具源码里出现的 flag 字面量集合。

    add_argument 的 flag 一律是字符串字面量，扫源码即可拿到「可接受集合」。
    比 import 工具再摸 argparse 稳：不触发 _common 之类的同目录导入。
    """
    src = read(script)
    if src is None:
        return None
    return set(SRC_FLAG_RE.findall(src))


def doc_commands():
    """遍历所有 md，产出 (相对路径, 脚本, 命令尾串)。"""
    out = []
    for root, dirs, files in os.walk(SKILL_ROOT):
        dirs[:] = [d for d in dirs
                   if d not in (".git", "mragent-runs", "__pycache__",
                                ".pytest_cache", ".mypy_cache")]
        for fn in sorted(files):
            if not fn.endswith(".md"):
                continue
            # CHANGELOG 是历史日志：它会引用「当时写错、后来修掉」的命令，
            # 那是记录而非用法说明，和 K6 的用例数口径一致地排除掉。
            if fn.startswith("CHANGELOG"):
                continue
            p = os.path.join(root, fn)
            try:
                text = io.open(p, encoding="utf-8").read()
            except Exception:
                continue
            rel = os.path.relpath(p, SKILL_ROOT)
            for m in DOC_CMD_RE.finditer(text):
                out.append((rel, m.group(1), m.group(2).split("#")[0].strip()))
    return out


def group_l():
    cmds = doc_commands()
    if not cmds:
        skip("L1 文档命令脚本存在", "文档里未发现 python tools/scripts 命令", group="L")
        skip("L2 文档命令 flag 被接受", "同上", group="L")
        skip("L3 校验覆盖面守卫", "同上", group="L")
        return

    # L1 命令引用的脚本必须真实存在
    bad = sorted({"%s -> %s" % (rel, sc) for rel, sc, _ in cmds
                  if not os.path.isfile(os.path.join(SKILL_ROOT, sc))})
    doc_ok("L1 文档命令脚本存在", not bad, "; ".join(bad), group="L")

    # L2 命令里的 flag 必须被对应工具接受
    cache = {}
    bad, n = [], 0
    for rel, script, rest in cmds:
        if script not in cache:
            cache[script] = accepted_flags(script)
        known = cache[script]
        if known is None:
            continue
        # mr_smr 的 `official -- ...` 是原样透传官方 flag，官方 flag 不在本工具源码里
        if "official" in rest.split("--")[0]:
            continue
        if os.path.basename(script) == "mr_smr.py" and "official" in rest:
            continue
        n += 1
        for f in sorted(set(DOC_FLAG_RE.findall(rest))):
            if f not in known:
                bad.append("%s: %s %s" % (rel, script, f))
    doc_ok("L2 文档命令 flag 被接受", not bad, "; ".join(sorted(set(bad))[:6]), group="L")

    # L3 守卫：必须真的校验到足够多的命令，否则说明提取器失效、用例是"空过"
    doc_ok("L3 校验覆盖面守卫", n >= 40, "只校验到 %d 条命令，提取器可能失效" % n,
           group="L")


def summarize_cases(aborted=False):
    """保持旧 ok/failed 字段，但单列真实通过与跳过状态。"""
    cases = []
    for result in RESULTS:
        status = ("skipped" if result.get("status") == "skipped"
                  else "passed" if result["ok"] else "failed")
        cases.append(dict(result, status=status))
    passed = sum(r["status"] == "passed" for r in cases)
    skipped = sum(r["status"] == "skipped" for r in cases)
    failed = sum(r["status"] == "failed" for r in cases)
    return {"total": len(cases), "passed": passed, "skipped": skipped,
            "failed": failed, "executed": passed + failed, "ok": failed == 0,
            "aborted": aborted, "cases": cases}


def main(argv=None):
    ap = argparse.ArgumentParser(description="mr-agent 全量自检")
    ap.add_argument("--quick", action="store_true", help="跳过真实网络探测")
    ap.add_argument("--json", action="store_true", help="stdout 仅输出 JSON，进度写入 stderr")
    args = ap.parse_args(argv)
    global QUICK
    QUICK = args.quick
    RESULTS.clear()

    # 机器模式必须能够直接 json.loads(stdout)，人类进度保留在 stderr；
    # 不使用 --json 时仍按原有语义在 stdout 显示逐条结果。
    progress = sys.stderr if args.json else sys.stdout
    aborted = False
    with contextlib.redirect_stdout(progress):
        base = None
        try:
            base = tempfile.mkdtemp(prefix="mragentselftest-")
            sys.stderr.write("[selftest] 技能根目录: %s\n" % SKILL_ROOT)
            sys.stderr.write("[selftest] 临时目录  : %s\n" % base)
            group_a(args.quick)
            group_b()
            group_c(base)
            group_d(base)
            group_e()
            group_fg()
            group_h()
            group_i()
            group_j(base)
            group_k()
            group_l()
            doc_case_count()
        except Exception as exc:
            # 自检框架自身异常也要明确失败，保留已执行结果而非输出假绿。
            aborted = True
            RESULTS.append({"case": "自检框架异常", "group": "harness", "ok": False,
                            "exit": "EXC", "detail": "%s: %s" % (type(exc).__name__, exc)})
            traceback.print_exc(file=sys.stderr)
        finally:
            if base is not None:
                shutil.rmtree(base, ignore_errors=True)

        report = summarize_cases(aborted=aborted)
        print()
        print("=" * 78)
        print("总计 %d 用例，失败 %d，通过 %d，跳过 %d" %
              (report["total"], report["failed"], report["passed"], report["skipped"]))
        if report["aborted"]:
            print("自检提前终止，以上仅为已记录的用例。")
        for f in report["cases"]:
            if f["status"] == "failed":
                print("  FAIL %-40s exit=%r %s" % (f["case"], f["exit"], f["detail"]))
        print("=" * 78)

    if args.json:
        # ASCII escapes keep JSON machine-readable even on non-UTF-8 consoles;
        # json.loads reconstructs the original Chinese strings.
        json.dump(report, sys.stdout, ensure_ascii=True, indent=2)
        sys.stdout.write("\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
