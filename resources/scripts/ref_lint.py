#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ref_lint.py — 参考文献编号一致性与条目质量核验器（citation-manager Skill 执行内核）

解决的问题：参考文献管理最怕的不是"格式不好看"，而是
  正文引用了列表里没有的编号、列表里有条目正文没引、
  编号跳号重号、同一文献重复出现、条目元数据残缺、格式风格不统一。
这些全部可以机械核对。

子命令：
  check      核验正文与参考文献列表 → ref_report.json + ref_report.md
  merge      对疑似重复条目给出归并建议（不自动删改）→ merge_suggestions.json
  placement  核验 result.json 的 citation_map：论断短引是否真在改稿里、
             证据短引是否真在文献库里、ref_id 是否可解析、锚点与匹配依据是否填写
             → placement_report.json + placement_report.md

输入约定（两种皆可）：
  A) 单文件：正文与参考文献在同一个 markdown/tex 文件里，列表位于 "References" 或 "参考文献" 之后
  B) 两文件：--body draft.md --refs references.md

正文引用识别： [1] / [1,3] / [1-4] / 上标 ^1^ / \\cite{key} / (Author, 2020)
列表条目识别： [1] xxx / 1. xxx / \\bibitem{key} xxx

检出类别：
  dangling_citation   正文引用了列表里不存在的编号
  uncited_entry       列表条目正文未引用
  numbering_gap       编号不连续（缺号）
  numbering_duplicate 编号重复（指参考文献列表内同一编号出现两条以上；正文多次引用同一编号不算重号，仅列在 repeated_citations 供参考）
  order_mismatch      首次引用顺序与列表编号顺序不一致（顺序编码制应一致）
  duplicate_entry     疑似同一文献出现多次
  metadata_missing    条目缺作者/年份/题名
  style_inconsistent  条目字段覆盖不一致（部分有 DOI/年份）
  cite_placement      引用疑似未紧跟论断（整段末尾堆引用）

用法：
  python3 ref_lint.py check --body draft.md --refs refs.md --out /app/work
  python3 ref_lint.py check --single manuscript.md --out /app/work
  python3 ref_lint.py placement --manuscript /app/output/manuscript_edited.md \
                                --result /app/output/result.json \
                                --refs /app/output/reference_list.md --out /app/work
"""

import argparse
import json
import re
import sys
from difflib import SequenceMatcher
from pathlib import Path


def _as_outfile(p, default_name):
    """--out 兼容层：传目录则写入目录下 default_name，传文件名则直接写该文件。"""
    path = Path(p)
    if path.is_dir() or not path.suffix:
        path = path / default_name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _as_outdir(p):
    """--out 兼容层：传的是文件名时取其父目录，避免把文件路径当目录用而崩溃。"""
    path = Path(p)
    if path.suffix.lower() in (".json", ".md", ".txt", ".yaml", ".yml", ".csv", ".tex", ".bib"):
        path = path.parent if str(path.parent) not in ("", ".") else Path(".")
    path.mkdir(parents=True, exist_ok=True)
    return path

CITE_NUM = re.compile(r"\[(\d{1,3}(?:\s*[,\-–—]\s*\d{1,3})*)\]")
CITE_TEX = re.compile(r"\\cite[a-z]*\{([^}]+)\}")
CITE_SUP = re.compile(r"\^\{?([\d,\-–]+)\}?\^|\\textsuperscript\{([\d,\-–]+)\}")
ENTRY_NUM = re.compile(r"^\s*\[?(\d{1,3})\]?[\.\)]?\s+(.{10,})$")
BIBITEM = re.compile(r"\\bibitem(?:\[[^\]]*\])?\{([^}]+)\}\s*(.+)")

ASSERT_HINT = ["提出", "表明", "显示", "证明", "优于", "显著", "发现", "认为",
               "propose", "show", "demonstrate", "report", "suggest", "find", "argue"]
REF_HEAD = re.compile(r"^\s*(#{1,4}\s*)?(references?|bibliography|参考文献|引用文献)\s*$", re.I)


def read(p):
    try:
        return Path(p).read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


def split_single(text):
    """把单文件拆成 (正文, 列表文本)"""
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        if REF_HEAD.match(ln.strip()):
            return "\n".join(lines[:i]), "\n".join(lines[i + 1:])
    return text, ""


def expand(spec):
    out = []
    for part in re.split(r"[,\s]+", spec.strip()):
        if not part:
            continue
        m = re.match(r"^(\d{1,3})\s*[\-–—]\s*(\d{1,3})$", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if 0 <= b - a <= 80:
                out.extend(range(a, b + 1))
            continue
        if part.isdigit():
            out.append(int(part))
    return out


def parse_body(body):
    """返回 (有序引用序列 [(num, line, snippet)], 引用所在句)"""
    seq = []
    for i, line in enumerate(body.splitlines(), 1):
        for m in CITE_NUM.finditer(line):
            for n in expand(m.group(1)):
                seq.append((n, i, line.strip()[:180]))
        for m in CITE_SUP.finditer(line):
            g = m.group(1) or m.group(2) or ""
            for n in expand(g):
                seq.append((n, i, line.strip()[:180]))
    return seq


def parse_tex_cites(body):
    keys = []
    for i, line in enumerate(body.splitlines(), 1):
        for m in CITE_TEX.finditer(line):
            for k in m.group(1).split(","):
                k = k.strip()
                if k:
                    keys.append((k, i, line.strip()[:180]))
    return keys


def parse_entries(refs_text):
    """返回 ({编号或key: {raw, authors, year, title, has_doi}}, mode, dup_list)

    dup_list 只统计**参考文献列表内部**同一编号/key 出现多次（如两条都标 [2]）。
    正文多次引用同一编号属于正常学术写法，不计为重号。
    """
    entries = {}
    counter = {}
    # bibitem
    for m in BIBITEM.finditer(refs_text):
        key, rest = m.group(1), re.sub(r"\s+", " ", m.group(2)).strip()
        counter[key] = counter.get(key, 0) + 1
        entries[key] = mk_entry(rest)
    if entries:
        dup_list = [{"num": k, "times": c} for k, c in counter.items() if c > 1]
        return entries, "tex", dup_list
    cur_num, buf = None, []
    counter = {}
    for line in refs_text.splitlines():
        m = ENTRY_NUM.match(line)
        if m:
            if cur_num is not None:
                entries[str(cur_num)] = mk_entry(" ".join(buf))
                counter[cur_num] = counter.get(cur_num, 0) + 1
            cur_num, buf = int(m.group(1)), [m.group(2).strip()]
        elif line.strip() and cur_num is not None:
            buf.append(line.strip())
    if cur_num is not None:
        entries[str(cur_num)] = mk_entry(" ".join(buf))
        counter[cur_num] = counter.get(cur_num, 0) + 1
    dup_list = [{"num": k, "times": c} for k, c in sorted(counter.items()) if c > 1]
    return entries, "numeric", dup_list


def mk_entry(raw):
    raw = re.sub(r"\s+", " ", raw).strip()
    ym = re.search(r"\(?((?:19|20)\d{2})[a-z]?\)?", raw)
    # 作者：开头到第一个句点/括号前
    am = re.match(r"^([A-Z][^.]{2,80}?)[\.\(]", raw)
    return {
        "raw": raw,
        "authors": (am.group(1).strip() if am else "")[:120],
        "year": ym.group(1) if ym else "",
        "title": raw[:200],
        "has_doi": bool(re.search(r"10\.\d{4,9}/|doi[:\s]", raw, re.I)),
    }


def norm(s):
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(s or "").lower())


def similar(a, b):
    return SequenceMatcher(None, norm(a)[:180], norm(b)[:180]).ratio()


def cmd_check(args):
    if args.single:
        text = read(args.single)
        body, refs_text = split_single(text)
    else:
        body, refs_text = read(args.body), read(args.refs)
    if not body.strip():
        print(json.dumps({"ok": False, "error": "正文为空或路径不存在"}, ensure_ascii=False))
        return 1
    if not refs_text.strip():
        print(json.dumps({"ok": False, "error": "未找到参考文献列表（含 References/参考文献 标题或 --refs 文件）"}, ensure_ascii=False))
        return 1

    entries, mode, list_dups = parse_entries(refs_text)
    if not entries:
        print(json.dumps({"ok": False, "error": "参考文献列表未解析出条目"}, ensure_ascii=False))
        return 1

    if mode == "tex":
        cites = parse_tex_cites(body)
        cited_keys = [c[0] for c in cites]
        dangling = [{"key": k, "line": ln, "snippet": sn, "reason": "列表无此 bibitem"}
                    for k, ln, sn in cites if k not in entries]
        uncited = [{"key": k, "title": v["title"][:100]} for k, v in entries.items() if k not in set(cited_keys)]
        numbering_gap, order_mismatch = [], []
        numbering_dup = list(list_dups)
        repeated_citations = []
        first_order = []
        for k, _, _ in cites:
            if k not in first_order:
                first_order.append(k)
    else:
        seq = parse_body(body)
        cited = [s[0] for s in seq]
        nums = sorted(int(k) for k in entries if str(k).isdigit())
        dangling = [{"num": n, "line": ln, "snippet": sn, "reason": "列表无此编号"}
                    for n, ln, sn in seq if str(n) not in entries]
        cited_set = set(cited)
        uncited = [{"num": k, "title": v["title"][:100]} for k, v in entries.items()
                   if str(k).isdigit() and int(k) not in cited_set]
        numbering_gap = []
        if nums:
            for n in range(min(nums), max(nums) + 1):
                if n not in nums:
                    numbering_gap.append({"missing": n})
        # 重号只看参考文献列表内部（两条都标 [2]）；正文多次引用同一编号属正常写法，
        # 仅作为提示性信息 repeated_citations 输出，不计入问题数。
        numbering_dup = list(list_dups)
        counter = {}
        for n in cited:
            counter[n] = counter.get(n, 0) + 1
        repeated_citations = [{"num": n, "times": c} for n, c in sorted(counter.items()) if c > 1]
        # 首次引用顺序
        first_order = []
        for n in cited:
            if n not in first_order:
                first_order.append(n)
        order_mismatch = []
        listed_order = sorted(nums)
        if len(first_order) <= len(listed_order) and first_order != listed_order[:len(first_order)]:
            for idx, n in enumerate(first_order):
                if idx < len(listed_order) and listed_order[idx] != n:
                    order_mismatch.append({"position": idx + 1, "cited_first": n,
                                           "listed": listed_order[idx]})
                    break

    # 重复条目（标题相似度）
    keys = list(entries.keys())
    dup_groups, used = [], set()
    for i in range(len(keys)):
        if keys[i] in used:
            continue
        group = [keys[i]]
        for j in range(i + 1, len(keys)):
            if keys[j] in used:
                continue
            r = similar(entries[keys[i]]["title"], entries[keys[j]]["title"])
            same_author = norm(entries[keys[i]]["authors"])[:20] == norm(entries[keys[j]]["authors"])[:20] \
                and entries[keys[i]]["authors"]
            if r >= 0.86 or (same_author and entries[keys[i]]["year"] == entries[keys[j]]["year"] and r >= 0.5):
                group.append(keys[j])
                used.add(keys[j])
        if len(group) > 1:
            used.add(keys[i])
            dup_groups.append({"keys": group,
                               "titles": [entries[k]["title"][:80] for k in group],
                               "similarity": round(similar(entries[group[0]]["title"], entries[group[1]]["title"]), 3)})

    # 元数据
    meta_missing = []
    for k, v in entries.items():
        miss = []
        if not v["authors"]:
            miss.append("authors")
        if not v["year"]:
            miss.append("year")
        if miss:
            meta_missing.append({"key": k, "missing": miss, "title": v["title"][:100]})

    # 风格一致性：年份与 DOI 覆盖
    n = len(entries)
    year_cover = sum(1 for v in entries.values() if v["year"]) / n
    doi_cover = sum(1 for v in entries.values() if v["has_doi"]) / n
    style_inconsistent = []
    if 0 < year_cover < 1:
        style_inconsistent.append({"field": "year", "coverage": round(year_cover, 3),
                                   "missing": [k for k, v in entries.items() if not v["year"]][:15]})
    if 0 < doi_cover < 1:
        style_inconsistent.append({"field": "doi", "coverage": round(doi_cover, 3),
                                   "missing": [k for k, v in entries.items() if not v["has_doi"]][:15]})

    # 引用位置：句中含有多个引用且句长很短（堆叠）或引用出现在段末且段内有多个论断
    cite_placement = []
    if mode == "numeric":
        by_line = {}
        for n_, ln, sn in seq:
            by_line.setdefault(ln, []).append(n_)
        for ln, ns in by_line.items():
            if len(ns) >= 4:
                cite_placement.append({"line": ln, "citations": ns,
                                       "note": "同一处堆叠 4 个以上引用，确认是否每个论断都有对应来源"})

    # 计数
    total_cites = len(first_order)
    dangling_n = len(dangling)
    report = {
        "ok": True, "mode": mode, "body": str(args.body or args.single),
        "entry_count": len(entries), "distinct_cited": total_cites,
        "dangling_count": dangling_n, "uncited_count": len(uncited),
        "numbering_gap_count": len(numbering_gap), "numbering_duplicate_count": len(numbering_dup),
        "order_mismatch_count": len(order_mismatch), "duplicate_group_count": len(dup_groups),
        "metadata_missing_count": len(meta_missing), "style_issue_count": len(style_inconsistent),
        "cite_placement_issue_count": len(cite_placement),
        "dangling": dangling[:40], "uncited": uncited[:40],
        "numbering_gaps": numbering_gap[:30], "numbering_duplicates": numbering_dup[:30],
        "repeated_citations": repeated_citations[:30],
        "order_mismatch": order_mismatch[:10], "duplicate_entries": dup_groups[:20],
        "metadata_missing": meta_missing[:40], "style_inconsistent": style_inconsistent,
        "cite_placement": cite_placement[:20],
        "verification_hint": {
            "citation_resolvability": f"可解析引用 {total_cites - dangling_n} / {total_cites}（悬空 {dangling_n} 必须为 0）",
            "numbering_consistency": f"缺号 {len(numbering_gap)}；重号 {len(numbering_dup)}；顺序不符 {len(order_mismatch)}",
            "reference_coverage": f"已引 {total_cites} / 列表 {len(entries)}（未引 {len(uncited)}）",
            "dedup_clean": f"疑似重复条目组 {len(dup_groups)}（应为 0）",
            "metadata_accuracy": f"元数据齐全 {len(entries) - len(meta_missing)} / {len(entries)}",
        },
    }
    outdir = _as_outdir(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / "ref_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md = ["# 参考文献核验报告", "",
          f"- 模式：{mode}｜列表条目 {len(entries)}｜正文引用 {total_cites}", ""]
    for label, items in [("悬空引用（编号不存在，必须修）", dangling),
                         ("未引用条目（评估是否补引或删除）", uncited),
                         ("编号缺号", numbering_gap),
                         ("编号重复", numbering_dup),
                         ("首次引用顺序与列表不符", order_mismatch),
                         ("疑似重复条目（应合并）", dup_groups),
                         ("元数据缺失", meta_missing),
                         ("格式风格不一致", style_inconsistent),
                         ("引用堆叠（确认是否逐句有据）", cite_placement)]:
        if items:
            md += [f"## {label}（{len(items)}）", ""]
            for it in items[:20]:
                md.append(f"- {json.dumps(it, ensure_ascii=False)[:220]}")
            md.append("")
    md += ["## 自检口径建议", ""] + [f"- `{k}`：{v}" for k, v in report["verification_hint"].items()]
    (outdir / "ref_report.md").write_text("\n".join(md), encoding="utf-8")
    print(json.dumps({k: report[k] for k in ["mode", "entry_count", "distinct_cited",
                                            "dangling_count", "uncited_count",
                                            "numbering_gap_count", "numbering_duplicate_count",
                                            "order_mismatch_count", "duplicate_group_count",
                                            "metadata_missing_count"]}, ensure_ascii=False))
    return 0


def cmd_placement(args):
    """核验 citation_map 的论断/证据/编号/锚点是否真的可回查。

    这是"挂得对、对得上"的机械底线：check 只保证编号自洽，
    无法发现 citation_map 里 claim 不在稿件里、evidence 不在文献库里、
    ref_id 指向不存在的条目这类致命但没有语法错误的结论。
    """
    result_text = read(args.result)
    try:
        data = json.loads(result_text)
    except Exception as e:
        print(json.dumps({"ok": False, "error": "result.json 无法解析", "detail": str(e)[:120]},
                         ensure_ascii=False))
        return 1
    cmap = data.get("citation_map") if isinstance(data, dict) else None
    if not isinstance(cmap, list) or not cmap:
        print(json.dumps({"ok": False, "error": "result.json 缺少非空 citation_map 数组"},
                         ensure_ascii=False))
        return 1
    manuscript = read(args.manuscript)
    refs_text = read(args.refs) if args.refs else ""
    ref_list = data.get("reference_list") if isinstance(data.get("reference_list"), list) else []
    ref_ids = {str(x.get("ref_id")) for x in ref_list if isinstance(x, dict) and x.get("ref_id") is not None}
    for x in ref_list:
        if isinstance(x, dict):
            refs_text += " " + " ".join(str(v) for v in x.values() if isinstance(v, (str, int)))
    man_norm = norm(manuscript)
    refs_norm = norm(refs_text)
    if not man_norm:
        print(json.dumps({"ok": False, "error": "稿件为空或路径不存在"}, ensure_ascii=False))
        return 1
    if not refs_norm:
        print(json.dumps({"ok": False, "error": "文献库为空或路径不存在"}, ensure_ascii=False))
        return 1

    issues = []
    seen_ids = set()
    for i, item in enumerate(cmap, 1):
        if not isinstance(item, dict):
            issues.append({"index": i, "problem": "entry_not_object"})
            continue
        cid = str(item.get("citation_id") or i)
        if cid in seen_ids:
            issues.append({"index": i, "citation_id": cid, "problem": "duplicate_citation_id"})
        seen_ids.add(cid)
        claim = norm(item.get("claim"))
        if len(claim) < 4 or claim not in man_norm:
            issues.append({"index": i, "citation_id": cid, "problem": "claim_not_found_in_manuscript",
                           "claim": str(item.get("claim") or "")[:100]})
        evidence = norm(item.get("evidence"))
        if len(evidence) < 4 or evidence not in refs_norm:
            issues.append({"index": i, "citation_id": cid, "problem": "evidence_not_found_in_references",
                           "evidence": str(item.get("evidence") or "")[:100]})
        rid = str(item.get("ref_id") or "").strip()
        if not rid or (rid not in ref_ids and norm(rid) not in refs_norm and rid not in refs_text):
            issues.append({"index": i, "citation_id": cid, "problem": "ref_id_unresolved", "ref_id": rid})
        anchor = str(item.get("position") or "").strip()
        if not anchor or anchor.upper() in ("N/A", "NA", "示例") or "示例" in anchor:
            issues.append({"index": i, "citation_id": cid, "problem": "anchor_missing_or_placeholder"})
        basis = norm(item.get("match_basis"))
        if len(basis) < 6:
            issues.append({"index": i, "citation_id": cid, "problem": "match_basis_missing"})
        conf = str(item.get("confidence") or "").strip().lower()
        if conf not in ("high", "medium", "low"):
            issues.append({"index": i, "citation_id": cid, "problem": "confidence_invalid", "confidence": conf})

    problems = {}
    for x in issues:
        problems[x["problem"]] = problems.get(x["problem"], 0) + 1
    report = {
        "ok": True, "citation_map_count": len(cmap),
        "claim_found_count": len(cmap) - problems.get("claim_not_found_in_manuscript", 0),
        "evidence_found_count": len(cmap) - problems.get("evidence_not_found_in_references", 0),
        "ref_resolved_count": len(cmap) - problems.get("ref_id_unresolved", 0),
        "anchor_ok_count": len(cmap) - problems.get("anchor_missing_or_placeholder", 0),
        "basis_ok_count": len(cmap) - problems.get("match_basis_missing", 0),
        "issue_count": len(issues), "issues_by_type": problems, "issues": issues[:60],
        "verification_hint": {
            "placement_precision": f"论断短引命中 {len(cmap) - problems.get('claim_not_found_in_manuscript', 0)}/{len(cmap)}；锚点有效 {len(cmap) - problems.get('anchor_missing_or_placeholder', 0)}/{len(cmap)}；应为全数",
            "claim_ref_match": f"证据短引命中 {len(cmap) - problems.get('evidence_not_found_in_references', 0)}/{len(cmap)}；ref_id 可解析 {len(cmap) - problems.get('ref_id_unresolved', 0)}/{len(cmap)}；匹配依据已填 {len(cmap) - problems.get('match_basis_missing', 0)}/{len(cmap)}",
        },
    }
    outdir = _as_outdir(args.out)
    (outdir / "placement_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md = ["# 引用定位回查报告", "",
          f"- citation_map 条目：{len(cmap)}｜问题：{len(issues)}",
          f"- {report['verification_hint']['placement_precision']}",
          f"- {report['verification_hint']['claim_ref_match']}", ""]
    if issues:
        md += ["## 问题清单", ""]
        md += [f"- {json.dumps(x, ensure_ascii=False)[:240]}" for x in issues[:40]]
    else:
        md += ["机械检查全部通过；仍需人工判断论断与文献主题是否真的匹配。"]
    (outdir / "placement_report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(json.dumps({"ok": True, "citation_map_count": len(cmap), "issue_count": len(issues),
                      "by_type": problems}, ensure_ascii=False))
    return 0


def cmd_merge(args):
    if args.single:
        _, refs_text = split_single(read(args.single))
    else:
        refs_text = read(args.refs)
    entries, mode, list_dups = parse_entries(refs_text)
    if not entries:
        print(json.dumps({"ok": False, "error": "未解析出条目"}, ensure_ascii=False))
        return 1
    keys = list(entries.keys())
    groups = []
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            r = similar(entries[keys[i]]["title"], entries[keys[j]]["title"])
            if r >= 0.80:
                groups.append({"a": keys[i], "b": keys[j], "similarity": round(r, 3),
                               "title_a": entries[keys[i]]["title"][:100],
                               "title_b": entries[keys[j]]["title"][:100],
                               "basis": "题名相似度 ≥0.80"})
    out = {"ok": True, "mode": mode, "candidates": sorted(groups, key=lambda x: -x["similarity"]),
           "note": "仅给候选，不自动合并。合并前须人工确认为同一文献（预印本/正式版/中英文题名需看 DOI 与卷期）。"}
    _d = _as_outdir(args.out)
    (_d / "merge_suggestions.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"ok": True, "candidates": len(groups), "top": out["candidates"][:5]}, ensure_ascii=False))
    return 0


# ---------------- 格式转换：GB/T 7714-2015 与 APA 7 ----------------
# "六类动作"里的 format 此前只有规则文档、没有执行实现，Agent 只能凭记忆手写条目。
# 这里提供可跑的渲染器：从 .bib 取结构化字段，按目标规范生成条目，并把缺字段如实列出。

CJK = re.compile(r"[\u4e00-\u9fff]")


def _has_cjk(s):
    return bool(CJK.search(str(s or "")))


def _bib_entries(text):
    """花括号配平解析 .bib（支持嵌套花括号、双引号值与单行条目）。"""
    out, i, n = [], 0, len(text)
    while True:
        at = text.find("@", i)
        if at < 0:
            break
        m = re.match(r"@(\w+)\s*\{\s*([^,\s}]+)\s*,", text[at:])
        if not m:
            i = at + 1
            continue
        etype, key = m.group(1).lower(), m.group(2)
        j, fields = at + m.end(), {}
        while j < n:
            fm = re.match(r"\s*(\w+)\s*=\s*", text[j:])
            if not fm:
                break
            fname = fm.group(1).lower()
            j += fm.end()
            if j < n and text[j] == "{":
                depth, k = 0, j
                while k < n:
                    if text[k] == "{":
                        depth += 1
                    elif text[k] == "}":
                        depth -= 1
                        if depth == 0:
                            break
                    k += 1
                val, j = text[j + 1:k], k + 1
            elif j < n and text[j] == '"':
                k = text.find('"', j + 1)
                k = n if k < 0 else k
                val, j = text[j + 1:k], k + 1
            else:
                fm2 = re.match(r"([^,\n}]+)", text[j:])
                val = fm2.group(1) if fm2 else ""
                j += len(val)
            fields[fname] = re.sub(r"\s+", " ", val.replace("\n", " ")).strip()
            while j < n and text[j] in " \t\r\n,":
                j += 1
        out.append({"key": key, "type": etype, "fields": fields})
        i = max(j, at + 1)
    return out


def _split_authors(s):
    return [a.strip() for a in re.split(r"\s+and\s+|；|;", str(s or "").strip()) if a.strip()]


def _gbt_author(a):
    a = a.strip()
    if _has_cjk(a):
        return a.replace(" ", "")
    if "," in a:
        last, first = [x.strip() for x in a.split(",", 1)]
        ini = " ".join(w[0].upper() for w in re.split(r"[\s.\-]+", first) if w)
        return ("%s %s" % (last.upper(), ini)).strip()
    return a.upper()


def _apa_author(a):
    a = a.strip()
    if _has_cjk(a):
        return a
    if "," in a:
        last, first = [x.strip() for x in a.split(",", 1)]
    else:
        ws = a.split()
        last, first = (ws[-1], " ".join(ws[:-1])) if len(ws) > 1 else (a, "")
    ini = " ".join((w[0].upper() + ".") for w in re.split(r"[\s.\-]+", first) if w)
    return ("%s, %s" % (last, ini)).strip().rstrip(",")


TYPE_MARK = {"article": "J", "inproceedings": "C", "conference": "C", "book": "M",
             "inbook": "M", "phdthesis": "D", "mastersthesis": "D", "techreport": "R",
             "misc": "Z", "online": "EB/OL", "patent": "P", "standard": "S"}

REQUIRED = ("author", "title", "year")
NEED_VENUE = ("article", "inproceedings", "conference", "inbook", "book")


def _venue(f):
    return f.get("journal") or f.get("booktitle") or f.get("publisher") or ""


def render_gbt(e):
    f = e["fields"]
    au = _split_authors(f.get("author"))
    if au:
        authors = ", ".join(_gbt_author(a) for a in au[:3])
        if len(au) > 3:
            authors += ", 等" if _has_cjk(authors) else ", et al"
    else:
        authors = ""
    title = str(f.get("title", "")).rstrip(".")
    mark = TYPE_MARK.get(e["type"], "Z")
    venue, year = _venue(f), str(f.get("year", ""))
    vol, num = str(f.get("volume", "")), str(f.get("number", ""))
    pages = str(f.get("pages", "")).replace("--", "-")
    doi = str(f.get("doi", ""))
    parts = []
    if authors:
        parts.append(authors + ".")
    parts.append("%s[%s]." % (title, mark))
    tail = ""
    if venue:
        tail += " " + venue
    if year:
        tail += (", " if tail else " ") + year
    if vol:
        tail += ", " + vol
    if num:
        tail += "(%s)" % num
    if pages:
        tail += ": " + pages
    s = " ".join(parts) + tail + "."
    if doi:
        s += " DOI: %s." % doi
    return re.sub(r"\s+", " ", s).strip()


def render_apa(e):
    f = e["fields"]
    au = _split_authors(f.get("author"))
    names = [_apa_author(a) for a in au]
    if not names:
        authors = ""
    elif len(names) == 1:
        authors = names[0]
    elif len(names) == 2:
        authors = "%s, & %s" % (names[0], names[1])
    else:
        authors = ", ".join(names[:-1]) + ", & " + names[-1]
    year = str(f.get("year", "n.d.")) or "n.d."
    title = str(f.get("title", "")).rstrip(".")
    venue, vol = _venue(f), str(f.get("volume", ""))
    num, pages = str(f.get("number", "")), str(f.get("pages", "")).replace("--", "-")
    doi = str(f.get("doi", ""))
    if authors and not authors.endswith("."):
        authors += "."
    s = ("%s (%s). %s." % (authors, year, title)) if authors else ("%s. %s." % (year, title))
    if venue:
        s += " " + venue
        if vol:
            s += ", " + vol
        if num:
            s += "(%s)" % num
        if pages:
            s += ", " + pages
        s = s.rstrip(".") + "."
    if doi:
        s += " https://doi.org/%s" % doi
    return re.sub(r"\s+", " ", s).strip()


def _missing(e):
    f = e["fields"]
    miss = [k for k in REQUIRED if not str(f.get(k, "")).strip()]
    if e["type"] in NEED_VENUE and not _venue(f):
        miss.append("journal/booktitle")
    if not str(f.get("pages", "")).strip():
        miss.append("pages")
    if not str(f.get("doi", "")).strip():
        miss.append("doi")
    return miss


def cmd_format(args):
    src = Path(args.refs)
    try:
        text = src.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        print(json.dumps({"ok": False, "error": "读取文献文件失败: %s" % e}, ensure_ascii=False))
        return 1

    entries = _bib_entries(text) if "@" in text else []
    mode = "bib"
    if not entries:
        # 退回编号/键式列表：只能拿到整条原文，结构化字段需人工补齐
        ents, mode = parse_entries(text)
        entries = [{"key": str(k), "type": "misc",
                    "fields": {"title": v.get("title", ""), "author": "",
                               "year": v.get("year", ""), "note": v.get("raw", "")}}
                   for k, v in sorted(ents.items())]
    if not entries:
        print(json.dumps({"ok": False, "error": "未从 %s 解析出条目" % args.refs}, ensure_ascii=False))
        return 1

    styles = {"gbt7714": render_gbt, "apa": render_apa}
    want = [s.strip() for s in str(args.style).split(",") if s.strip() in styles] or ["gbt7714", "apa"]

    rows, counter = [], {}
    for idx, e in enumerate(entries, 1):
        miss = _missing(e)
        for k in miss:
            counter[k] = counter.get(k, 0) + 1
        rows.append({"order": idx, "key": e["key"], "type": e["type"],
                     "missing": miss,
                     "rendered": {s: styles[s](e) for s in want}})

    total = len(rows)
    complete = sum(1 for r in rows if not r["missing"])
    out = {"ok": True, "source": str(args.refs), "mode": mode, "style": want,
           "entry_count": total, "complete_count": complete,
           "format_completeness": round(complete / total, 4) if total else 0.0,
           "missing_field_counts": counter, "entries": rows,
           "note": "格式转换只做机械渲染；缺字段清单要回落原文补齐，补不出则在 uncertainties 标注，不得编造卷期页或 DOI。"}

    d = _as_outdir(args.out)
    (d / "format_report.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    md = ["# 参考文献格式转换", "", "来源：`%s`（%s，%d 条）" % (src.name, mode, total), ""]
    for s in want:
        md.append("## %s" % ("GB/T 7714—2015" if s == "gbt7714" else "APA 7"))
        md.append("")
        for r in rows:
            md.append("%d. %s" % (r["order"], r["rendered"][s]))
        md.append("")
    bad = [r for r in rows if r["missing"]]
    if bad:
        md.append("## 待补齐字段")
        md.append("")
        for r in bad:
            md.append("- 第 %d 条（%s）：缺 %s" % (r["order"], r["key"], "、".join(r["missing"])))
        md.append("")
    (d / "reference_list_formatted.md").write_text("\n".join(md), encoding="utf-8")
    print(json.dumps({"ok": True, "entries": total, "complete": complete,
                      "completeness": out["format_completeness"],
                      "out": str(d / "reference_list_formatted.md")}, ensure_ascii=False))
    return 0



def main():
    ap = argparse.ArgumentParser(description="参考文献编号一致性与条目质量核验器")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--body"); c.add_argument("--refs"); c.add_argument("--single")
    c.add_argument("--out", required=True)
    m = sub.add_parser("merge")
    m.add_argument("--single"); m.add_argument("--refs"); m.add_argument("--out", required=True)
    fm = sub.add_parser("format")
    fm.add_argument("--refs", required=True)
    fm.add_argument("--style", default="gbt7714,apa")
    fm.add_argument("--out", required=True)
    pl = sub.add_parser("placement")
    pl.add_argument("--manuscript", required=True)
    pl.add_argument("--result", required=True)
    pl.add_argument("--refs")
    pl.add_argument("--out", required=True)
    a = ap.parse_args()
    return {"check": cmd_check, "merge": cmd_merge, "placement": cmd_placement,
            "format": cmd_format}[a.cmd](a) or 0


if __name__ == "__main__":
    sys.exit(main())
