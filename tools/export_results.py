#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
把 MRAgent 的结果目录打成 ZIP。

对应上游 `web_demo.py:create_download_button` 的下载能力 —— 上游只在
Streamlit 界面里提供，这里做成 CLI，方便 AI 跑完后直接产出可交付的压缩包。

用法：
  python export_results.py <output目录> [--out result.zip]
  python export_results.py ./mragent-runs/back_pain_O_xxx/output
"""

import argparse
import os
import stat
import sys
import tempfile
import zipfile
from datetime import datetime

from _common import parse_args_or_fail, emit, fail

TOOL = "mr-export"
# 这些是临时/日志类文件，不进交付包
EXCLUDE_SUFFIX = (".log", ".bak", ".tmp")
EXCLUDE_NAMES = {"test.R"}


def _within(root, path):
    try:
        return os.path.normcase(os.path.commonpath([root, path])) == os.path.normcase(root)
    except ValueError:  # 不同 Windows 盘符不能共享根路径
        return False


def _safe_stat(path, directory=False):
    info = os.lstat(path)
    reparse = (getattr(info, "st_file_attributes", 0) &
               getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    if stat.S_ISLNK(info.st_mode) or reparse:
        raise ValueError("拒绝符号链接或重解析点: %s" % path)
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("不是普通目录: %s" % path)
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
        raise ValueError("拒绝非普通文件或硬链接: %s" % path)
    return info


def _fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _source_stat(real_root, path, directory=False):
    if not _within(real_root, os.path.realpath(path)):
        raise ValueError("源路径越出所选目录: %s" % path)
    return _safe_stat(path, directory=directory)


def _destination_state(source, real_root, out):
    if not os.path.lexists(out):
        return None
    # 已存在于源目录中的任意文件都是输入，即使其扩展名本来会被跳过。
    if _within(source, out) or _within(real_root, os.path.realpath(out)):
        raise ValueError("输出路径与源目录中的已有文件冲突，拒绝覆盖: %s" % out)
    info = _safe_stat(out)
    if not zipfile.is_zipfile(out):
        raise ValueError("已有目标不是 ZIP，拒绝覆盖: %s" % out)
    return _fingerprint(info)


def _collect_sources(source, real_root, no_exclude):
    entries, skipped = [], []

    def walk_error(exc):
        raise exc  # 不要静默忽略读不到的目录后报告成功

    for root, dirs, files in os.walk(source, followlinks=False, onerror=walk_error):
        _source_stat(real_root, root, directory=True)
        dirs.sort()
        for dirname in dirs:
            _source_stat(real_root, os.path.join(root, dirname), directory=True)
        for name in sorted(files):
            path = os.path.join(root, name)
            info = _source_stat(real_root, path)
            if not no_exclude and (name in EXCLUDE_NAMES or name.endswith(EXCLUDE_SUFFIX)):
                skipped.append(name)
                continue
            rel = os.path.relpath(path, os.path.dirname(source))
            if os.sep != "\\" and "\\" in rel:
                raise ValueError("归档路径含反斜杠，拒绝跨平台歧义: %s" % path)
            rel = rel.replace(os.sep, "/")
            if any(part in ("", ".", "..") or ":" in part for part in rel.split("/")):
                raise ValueError("归档路径不安全: %s" % path)
            entries.append((path, rel, _fingerprint(info), info.st_size))
    return entries, skipped


def main():
    ap = argparse.ArgumentParser(description="打包 MRAgent 结果目录为 ZIP")
    ap.add_argument("directory", help="output 目录（或其上层 run 目录）")
    ap.add_argument("--out", help="输出 zip 路径；默认 <directory>/../MRAgent_results_<时间戳>.zip")
    ap.add_argument("--no-exclude", action="store_true", help="连日志/临时文件也打进去")
    args = parse_args_or_fail(ap, TOOL)

    d = os.path.abspath(args.directory)
    if not os.path.isdir(d):
        fail(TOOL, "目录不存在: %s" % d, exit_code=2)

    out = args.out
    if not out:
        parent = os.path.dirname(d)
        out = os.path.join(parent, "MRAgent_results_%s.zip" % datetime.now().strftime("%Y%m%d_%H%M%S"))
    out = os.path.abspath(out)
    parent = os.path.dirname(out) or "."
    staged = None
    published_size = None
    try:
        _safe_stat(d, directory=True)
        real_root = os.path.realpath(d)
        before = _destination_state(d, real_root, out)
        entries, skipped = _collect_sources(d, real_root, args.no_exclude)

        # 先完成所有输入预检，再创建同目录独占临时 ZIP；即使写入中断，
        # 旧目标归档与原始结果文件都不应被截断。
        os.makedirs(parent, exist_ok=True)
        _safe_stat(parent, directory=True)
        with tempfile.NamedTemporaryFile(mode="w+b", dir=parent,
                                         prefix=".mr-export-", suffix=".tmp",
                                         delete=False) as temp:
            staged = temp.name
            packed, total_bytes = [], 0
            with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as zf:
                for path, rel, expected, size in entries:
                    if _fingerprint(_source_stat(real_root, path)) != expected:
                        raise ValueError("打包前源文件已改变: %s" % path)
                    zf.write(path, rel)
                    if _fingerprint(_source_stat(real_root, path)) != expected:
                        raise ValueError("打包期间源文件已改变: %s" % path)
                    packed.append(rel)
                    total_bytes += size
            temp.flush()
            os.fsync(temp.fileno())
            temp.seek(0)
            with zipfile.ZipFile(temp, "r") as zf:
                bad = zf.testzip()
                if bad is not None:
                    raise ValueError("临时 ZIP 校验失败: %s" % bad)
            published_size = os.fstat(temp.fileno()).st_size

        # 目标在预检后出现/改变时同样拒绝发布，避免覆盖新的文件。
        if (os.path.realpath(d) != real_root or
                _destination_state(d, real_root, out) != before):
            raise ValueError("打包期间源目录或目标路径已改变，拒绝发布")
        _safe_stat(parent, directory=True)
        os.replace(staged, out)
        staged = None
    except ValueError as exc:
        fail(TOOL, "打包边界校验失败: %s" % exc, exit_code=2)
    except Exception as exc:
        fail(TOOL, "打包失败: %s: %s" % (type(exc).__name__, exc))
    finally:
        if staged is not None:
            try:
                os.unlink(staged)
            except FileNotFoundError:
                pass
            except OSError as exc:
                sys.stderr.write("清理临时 ZIP 失败，请人工检查 %s: %s\n" % (staged, exc))

    by_ext = {}
    for p in packed:
        ext = os.path.splitext(p)[1].lower() or "(无扩展名)"
        by_ext[ext] = by_ext.get(ext, 0) + 1

    emit({
        "tool": TOOL, "ok": True,
        "source": d, "zip": out,
        "zip_size_mb": round(published_size / 1024 / 1024, 3),
        "file_count": len(packed),
        "raw_bytes": total_bytes,
        "by_ext": by_ext,
        "skipped": sorted(set(skipped)),
        "files": packed[:200],
        "note": ("未发现 PDF —— 仅凭压缩包不能确认 step9 是否完成"
                 if not any(p.lower().endswith(".pdf") for p in packed) else ""),
    })


if __name__ == "__main__":
    main()
