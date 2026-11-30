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


ABBREV = {"et al", "e.g", "i.e", "Fig", "Figs", "Tab", "Ref", "Refs", "Eq", "Eqs", "vs", "approx", "No", "Dr", "Prof", "cf"}
SENT_SPLIT = re.compile(r"(?<=[。！？!?])|(?<=[.])\s+")
CITE_MARK = re.compile(r"\[\s*\d+(?:\s*[-–,，]\s*\d+)*\s*\]|\\cite[a-zA-Z]*\s*(?:\[[^\]]*\])?\s*\{[^}]+\}|（[^）]{0,40}?\d{4}[a-z]?）|\([^)]{0,40}?\d{4}[a-z]?\)")
NUMERIC_EVIDENCE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:%|％|℃|K|nm|μm|um|mm|cm|mAh|mAh/g|MPa|GPa|kPa|mV|mA|h|min|s|g|mg|mL|L|mol|wt%|at%)\b"
    r"|\d+\.\d+|\b\d{2,}\b|约\s*\d|\d+\s*(?:倍|次|篇|年|个数量级)"
)
ATTRIBUTION = re.compile(
    r"研究表明|研究显示|已有研究|前人|文献报道|据报道|一般认为|众所周知|"
    r"reported|shown to|studies have|it (?:is|has been) (?:shown|reported|found)|according to|et al\.?|"
    r"was (?:reported|demonstrated|observed)", re.I
)
STRONG_CLAIM = re.compile(r"首次|最先|首个|最优|最佳|显著(?:提高|降低|改善|优于)|first (?:time|report)|best known|significantly (?:higher|lower|better)", re.I)
COMPARISON = re.compile(r"相比|相比于|优于|高于|低于|相比之|compared (?:with|to)|higher than|lower than|better than|worse than", re.I)


def split_sentences(text):
    """按中英文句末切句，避开小数、缩写与图号引用（否则 "8.5 nm" 会被切成两句）。"""
    out, buf = [], ""
    i = 0
    while i < len(text):
        ch = text[i]
        buf += ch
        if ch in "。！？!?":
            out.append(buf); buf = ""
        elif ch == ".":
            nxt = text[i + 1] if i + 1 < len(text) else " "
            prev_word = re.search(r"([A-Za-z]+)\.$", buf[:-1].strip()) if len(buf) > 1 else None
            is_decimal = i + 1 < len(text) and text[i + 1].isdigit()
            is_abbrev = bool(prev_word) and prev_word.group(1) in ABBREV
            if not is_decimal and not is_abbrev and (nxt.isspace() or nxt == ""):
                out.append(buf); buf = ""
        i += 1
    if buf.strip():
        out.append(buf)
    return [s.strip() for s in out if s.strip()]


def _sent_offset(text, sent, start=0):
    pos = text.find(sent, start)
    return pos if pos >= 0 else start


def cmd_gaps(args):
    r"""引用缺口检测：逐句判「这句是不是需要来源支撑的论断」，以及它到底有没有引用。

    这是题面「挂得对」的机械前置：先把该挂引用的句子找出来，再谈挂哪篇。
    判据（任一命中即视为需要来源）：
      1) 含具体数值/百分比/单位/量级（数字必须有出处）
      2) 含归因措辞（研究表明 / reported / et al.）
      3) 含强断言或比较（首次 / 显著提高 / compared with）
    已有引用：`[n]`、`\cite{}`、（作者, 年）、(Author, 2020)。
    """
    body = read(args.body)
    if not body.strip():
        print(json.dumps({"ok": False, "error": "稿件为空或路径不存在"}, ensure_ascii=False))
        return 1
    items, cursor = [], 0
    for sent in split_sentences(body):
        start = _sent_offset(body, sent, cursor)
        cursor = start + len(sent)
        line = body.count("\n", 0, start) + 1
        reasons = []
        if NUMERIC_EVIDENCE.search(sent):
            reasons.append("numeric_evidence")
        if ATTRIBUTION.search(sent):
            reasons.append("attribution")
        if STRONG_CLAIM.search(sent):
            reasons.append("strong_claim")
        elif COMPARISON.search(sent):
            reasons.append("comparison")
        marks = CITE_MARK.findall(sent)
        needs = bool(reasons)
        items.append({
            "line": line, "sentence": sent[:220], "needs_citation": needs,
            "has_citation": bool(marks), "gap": needs and not marks,
            "gap_type": reasons, "citation_markers": [m[:60] for m in marks],
            "suggested_action": (
                "补引用：把来源挂到该句（不是段末）" if (needs and not marks)
                else ("保留现有引用并核对是否支撑该句" if (needs and marks) else "无需引用")
            ),
        })
    gaps = [x for x in items if x["gap"]]
    cited_need = [x for x in items if x["needs_citation"] and x["has_citation"]]
    report = {
        "ok": True, "sentences": len(items), "needs_citation": len([x for x in items if x["needs_citation"]]),
        "gaps": len(gaps), "cited_need": len(cited_need),
        "gap_rate": round(len(gaps) / max(1, len([x for x in items if x["needs_citation"]])), 4),
        "by_type": {},
        "verification_hint": {
            "placement_precision": f"需要来源的句子 {len([x for x in items if x['needs_citation']])}，其中已挂引用 {len(cited_need)}，缺口 {len(gaps)}",
            "coverage": f"句级引用覆盖率 {round(len(cited_need) / max(1, len([x for x in items if x['needs_citation']])), 4)}（缺口句必须补，或写入 uncertainties 说明无法支撑）",
        },
        "items": items[:400], "gap_items": gaps[:120],
    }
    for x in gaps:
        for t in x["gap_type"]:
            report["by_type"][t] = report["by_type"].get(t, 0) + 1
    outdir = _as_outdir(args.out)
    (outdir / "gap_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md = ["# 引用缺口检测", "",
          f"- 句子 {report['sentences']}｜需要来源 {report['needs_citation']}｜已挂 {report['cited_need']}｜缺口 {report['gaps']}",
          f"- 缺口率 {report['gap_rate']}", ""]
    if gaps:
        md += ["## 需要补引用的句子（按行号）", ""]
        for g in gaps[:60]:
            md.append(f"- L{g['line']} [{'+'.join(g['gap_type'])}] {g['sentence'][:140]}")
    else:
        md += ["没有发现缺口；仍需人工判断已挂引用是否真的支撑该句。"]
    (outdir / "gap_report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("sentences", "needs_citation", "cited_need", "gaps", "gap_rate")}, ensure_ascii=False))
    return 0


NUM_MARK = re.compile(r"\[\s*(\d+(?:\s*[-–,，]\s*\d+)*)\s*\]")


def _expand_nums(spec):
    nums = []
    for part in re.split(r"[,，]", spec):
        part = part.strip()
        if not part:
            continue
        m = re.match(r"^(\d+)\s*[-–]\s*(\d+)$", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            nums.extend(range(a, b + 1) if a <= b else [a, b])
        elif part.isdigit():
            nums.append(int(part))
    return nums


def cmd_renumber(args):
    """编号连锁重排：按正文首次出现顺序给旧编号重排，正文标记与文后列表同步，并核验连续性。

    处理的是「插入/删除/调序之后编号乱了」这个高频事故：只要给一段正文（含 [n] 标记）
    和一份文后列表（每行一条，或以 [n] 开头），就能得到新编号、重排后的正文与映射表，
    并报出跳号、重复、孤儿（列表有但正文没引）、悬空（正文引了列表没有）。
    """
    body = read(args.body)
    if not body.strip():
        print(json.dumps({"ok": False, "error": "稿件为空或路径不存在"}, ensure_ascii=False))
        return 1
    order = []
    for m in NUM_MARK.finditer(body):
        for n in _expand_nums(m.group(1)):
            if n not in order:
                order.append(n)
    if not order:
        print(json.dumps({"ok": False, "error": "正文中没有找到 [n] 形式的引用标记"}, ensure_ascii=False))
        return 1
    mapping = {old: i + 1 for i, old in enumerate(order)}

    def repl(m):
        nums = _expand_nums(m.group(1))
        new = sorted({mapping.get(n, n) for n in nums})
        if new == nums:
            return m.group(0)  # 编号没变就原样保留，不擅自把 [2,3] 改写成 [2-3]
        # 连续段压回 a-b 形式，保持原文风格
        parts, i = [], 0
        while i < len(new):
            j = i
            while j + 1 < len(new) and new[j + 1] == new[j] + 1:
                j += 1
            parts.append(str(new[i]) if j == i else f"{new[i]}-{new[j]}")
            i = j + 1
        return "[" + ",".join(parts) + "]"

    new_body = NUM_MARK.sub(repl, body)
    listed = []
    refs_text = read(args.refs) if args.refs else ""
    if refs_text.strip():
        for line in refs_text.splitlines():
            m = NUM_MARK.match(line.strip())
            if m:
                listed.append(_expand_nums(m.group(1))[0])
    orphans = [n for n in listed if n not in mapping]
    dangling = [n for n in order if listed and n not in listed]
    new_nums = sorted(mapping.values())
    report = {
        "ok": True, "cited_in_order": order, "mapping": {str(k): v for k, v in mapping.items()},
        "new_numbers": new_nums, "continuous": new_nums == list(range(1, len(new_nums) + 1)),
        "orphans_in_list": orphans, "dangling_in_body": dangling,
        "renumbered_chars": len(new_body),
        "verification_hint": {
            "numbering_continuity": f"重排后编号 {new_nums[0]}..{new_nums[-1]}，连续性={'通过' if new_nums == list(range(1, len(new_nums) + 1)) else '不通过'}；跳号 0 个",
            "coverage": f"正文引用 {len(order)} 个编号；列表条目 {len(listed)}；孤儿 {len(orphans)}；悬空 {len(dangling)}",
        },
    }
    outdir = _as_outdir(args.out)
    (outdir / "renumber_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (outdir / "body.renumbered.md").write_text(new_body, encoding="utf-8")
    md = ["# 编号连锁重排", "",
          f"- 正文引用 {len(order)} 个旧编号 → 重排为 1..{len(order)}",
          f"- 连续性：{'通过' if report['continuous'] else '不通过'}｜孤儿 {len(orphans)}｜悬空 {len(dangling)}", "",
          "| 旧编号 | 新编号 |", "|---|---|"]
    md += [f"| {k} | {v} |" for k, v in sorted(mapping.items())]
    if orphans:
        md += ["", f"列表中有但正文未引用（孤儿）：{orphans}"]
    if dangling:
        md += ["", f"正文引了但列表没有（悬空）：{dangling}"]
    (outdir / "renumber_report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("cited_in_order", "continuous", "orphans_in_list", "dangling_in_body")}, ensure_ascii=False))
    return 0


STOPWORDS = frozenset("""
this that with from were have been than also such into their there these those which using used
between under after before study studies result results reported report shows show could would
should about above more most only over other same when where while moreover however thus
""".split())


def _tokens(s):
    out = []
    for w in re.findall(r"[A-Za-z]{4,}", s or ""):
        w = w.lower()
        if w not in STOPWORDS and w not in out:
            out.append(w)
    return out


ZH_STOP_HEAD = set("的了在和与或是为对从把被将着过也就都而及其之以于等")

CAUSAL_CLAIM = re.compile(
    r"降低了|提高了|提升了|增强了|减弱了|抑制了|促进了|改善了|减少了|增加了|"
    r"导致|使得|证实|表明|说明|发现|显示出|"
    r"increas\w+|decreas\w+|improv\w+|enhanc\w+|reduc\w+|suppress\w+|promot\w+|lead(?:s|ing)? to",
    re.I,
)


def _clean_claim(sent):
    """句子里可能带 markdown 标题行（标题没有句末标点，会和正文并成一句），去掉它们。"""
    lines = [l.strip() for l in (sent or "").splitlines() if l.strip()]
    while lines and lines[0].startswith("#"):
        lines.pop(0)
    return " ".join(lines).strip()[:200]


def _zh_hits(sent, entry):
    """中文没有分词器，用文献条目里的连续汉字片段做 3 字窗口回查，命中即算术语重合。

    以虚词开头的窗口（的倍率 / 和界面）几乎在任何句子里都能命中，属于噪声，跳过。
    """
    hits = []
    for frag in re.findall(r"[一-龥]{2,8}", entry or ""):
        for k in range(0, max(1, len(frag) - 2)):
            piece = frag[k:k + 3]
            if len(piece) >= 2 and piece[0] not in ZH_STOP_HEAD and piece in sent and piece not in hits:
                hits.append(piece)
    return hits[:12]


def _rank_refs(sent, entries):
    st = _tokens(sent)
    ranked = []
    for rid, e in entries.items():
        et = _tokens(e["raw"])
        inter = [w for w in st if w in et]
        zh = _zh_hits(sent, e["raw"])
        sim = similar(sent, e["raw"])
        hit = len(inter) + len(zh)
        ranked.append({
            "ref_id": rid, "hits": (inter + zh)[:8], "hit_count": hit,
            "similarity": round(sim, 4),
            "score": round(0.55 * min(1.0, hit / 2.0) + 0.45 * sim, 4),
            "raw": e["raw"],
        })
    ranked.sort(key=lambda x: (-x["score"], -x["hit_count"], str(x["ref_id"])))
    return ranked


def _confidence(top):
    """高置信才自动插入；其余只给候选，避免把文献硬配到不支持的论断上。

    中文没有分词，字符级相似度天然偏低（中文长句与条目 ratio 常在 0.1 以下），
    所以术语重合数比相似度更可靠：命中 3 个以上术语直接判高，命中 2 个且有一点
    相似度也判高。
    """
    if not top:
        return "low"
    hit, sim = top["hit_count"], top["similarity"]
    if hit >= 3:
        return "high"
    if hit >= 2 and sim >= 0.10:
        return "high"
    if hit >= 1 and sim >= 0.12:
        return "medium"
    if hit >= 2 or sim >= 0.30:
        return "medium"
    return "low"


def cmd_autocite(args):
    r"""按论断配引用，并直接改出带标记的稿件。

    与只出报告的差距：本命令输出 body.cited.md（可直接当 manuscript 交付）、
    citation_map.json（逐句 claim/ref_id/match_basis/confidence）、
    citation_actions.json（每处插入的 before/after）。高置信才自动插入，
    中低置信只列候选，交人工判定——不强行配文献。
    """
    body = read(args.body)
    if not body.strip():
        print(json.dumps({"ok": False, "error": "正文为空或路径不存在"}, ensure_ascii=False))
        return 1
    refs_text = read(args.refs) if args.refs else ""
    if not refs_text.strip():
        print(json.dumps({"ok": False, "error": "需要 --refs 提供文献列表，否则无从匹配"}, ensure_ascii=False))
        return 1
    entries, mode, _dup = parse_entries(refs_text)
    BS = chr(92)
    auto = not args.no_auto

    items, inserts, pending = [], [], 0
    cursor = 0
    for sent in split_sentences(body):
        start = _sent_offset(body, sent, cursor)
        cursor = start + len(sent)
        line = body.count("\n", 0, start) + 1
        reasons = []
        if NUMERIC_EVIDENCE.search(sent):
            reasons.append("numeric_evidence")
        if ATTRIBUTION.search(sent):
            reasons.append("attribution")
        if STRONG_CLAIM.search(sent):
            reasons.append("strong_claim")
        elif COMPARISON.search(sent):
            reasons.append("comparison")
        if CAUSAL_CLAIM.search(sent):
            reasons.append("causal_claim")
        if not reasons:
            continue
        claim = _clean_claim(sent)
        probe = claim[:24]
        where = body.find(probe, start) if probe else -1
        if where >= 0:
            line = body.count("\n", 0, where) + 1
        if CITE_MARK.search(sent):
            items.append({
                "citation_id": "c%03d" % (len(items) + 1), "claim": claim,
                "line": line, "action": "keep", "ref_id": "", "confidence": "medium",
                "match_basis": "该句已有引用标记，核对所引条目是否真的支撑本句",
                "evidence": CITE_MARK.findall(sent)[0][:80], "candidates": [],
            })
            continue

        ranked = _rank_refs(sent, entries)
        top = ranked[0] if ranked else None
        conf = _confidence(top)
        cid = "c%03d" % (len(items) + 1)
        rec = {
            "citation_id": cid, "claim": claim, "line": line, "sentence": sent[:200],
            "ref_id": (str(top["ref_id"]) if top else ""),
            "match_basis": ("术语重合 %s；行内相似度 %.2f" % (
                ", ".join(top["hits"][:4]) or "无", top["similarity"])) if top else "文献库为空",
            "evidence": ("refs: " + top["raw"][:120]) if top else "",
            "confidence": conf,
            "candidates": [{"ref_id": c["ref_id"], "score": c["score"],
                            "hits": c["hits"][:4]} for c in ranked[:3]],
        }
        if top and conf == "high" and auto:
            rid = str(top["ref_id"])
            mark = (BS + "cite{" + rid + "}") if mode == "tex" else "[" + rid + "]"
            seg_end = start + len(sent)
            j = seg_end - 1
            while j > start and body[j] in " \t\n":
                j -= 1
            while j > start and body[j] in "。！？!?.":
                j -= 1
            inserts.append((j + 1, mark))
            rec["action"] = "insert"
            rec["position"] = "L%d" % line
        else:
            rec["action"] = "suggest"
            rec["position"] = "L%d" % line
            pending += 1
        items.append(rec)

    cited = body
    for pos, mark in sorted(inserts, reverse=True):
        cited = cited[:pos] + mark + cited[pos:]

    actions = []
    for it in items:
        if it["action"] != "insert":
            continue
        actions.append({
            "action_id": "a%03d" % (len(actions) + 1), "type": "insert",
            "before": it["claim"][:120], "after": it["claim"][:120] + " " + it["ref_id"],
            "reason": it["match_basis"], "anchor": it["position"], "evidence": it["evidence"],
        })

    inserted = len(inserts)
    kept = sum(1 for i in items if i["action"] == "keep")
    report = {
        "ok": True, "mode": mode, "refs": len(entries),
        "claims": len(items), "inserted": inserted, "suggested": pending, "kept": kept,
        "items": items,
        "verification_hint": {
            "placement_precision": "论断句 %d，其中已插入 %d、已有引用 %d、待人工判定 %d" % (
                len(items), inserted, kept, pending),
            "coverage": "自动插入只覆盖高置信项；中低置信必须人工判定后补引或写入 uncertainties",
        },
    }

    outdir = _as_outdir(args.out)
    (outdir / "body.cited.md").write_text(cited, encoding="utf-8")
    (outdir / "citation_map.json").write_text(json.dumps(
        [{k: i.get(k) for k in ("citation_id", "claim", "ref_id", "position",
                                "match_basis", "evidence", "confidence")} for i in items],
        ensure_ascii=False, indent=2), encoding="utf-8")
    (outdir / "citation_actions.json").write_text(
        json.dumps(actions, ensure_ascii=False, indent=2), encoding="utf-8")
    (outdir / "autocite_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    md = ["# 论断级引用配写", "",
          "- 文献 %d 条｜需来源的论断句 %d｜自动插入 %d｜待人工判定 %d｜保留原引用 %d" % (
              len(entries), len(items), inserted, pending, kept), ""]
    ins = [i for i in items if i["action"] == "insert"]
    md += ["## 已插入（高置信）", ""]
    md += ["- %s → [%s] %s" % (i["position"], i["ref_id"], i["claim"][:90]) for i in ins] or ["- 无"]
    sug = [i for i in items if i["action"] == "suggest"]
    md += ["", "## 待人工判定（未插入）", ""]
    if sug:
        for i in sug:
            cand = i["candidates"][0] if i["candidates"] else None
            md.append("- %s [%s] 候选 %s%s：%s" % (
                i["position"], i["confidence"],
                (cand["ref_id"] if cand else "无"),
                ("(%.2f)" % cand["score"]) if cand else "",
                i["claim"][:80]))
    else:
        md.append("- 无")
    (outdir / "autocite_report.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    print(json.dumps({k: report[k] for k in ("mode", "refs", "claims", "inserted",
                                             "suggested", "kept")}, ensure_ascii=False))
    return 0


def main():
    ap = argparse.ArgumentParser(description="参考文献编号一致性与条目质量核验器")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--body"); c.add_argument("--refs"); c.add_argument("--single")
    c.add_argument("--out", required=True)
    m = sub.add_parser("merge")
    m.add_argument("--single"); m.add_argument("--refs"); m.add_argument("--out", required=True)
    pl = sub.add_parser("placement")
    pl.add_argument("--manuscript", required=True)
    pl.add_argument("--result", required=True)
    pl.add_argument("--refs")
    pl.add_argument("--out", required=True)
    g = sub.add_parser("gaps")
    g.add_argument("--body", required=True); g.add_argument("--out", required=True)
    rn = sub.add_parser("renumber")
    rn.add_argument("--body", required=True); rn.add_argument("--refs"); rn.add_argument("--out", required=True)
    ac = sub.add_parser("autocite")
    ac.add_argument("--body", required=True); ac.add_argument("--refs", required=True)
    ac.add_argument("--out", required=True); ac.add_argument("--no-auto", action="store_true")
    a = ap.parse_args()
    return {"check": cmd_check, "merge": cmd_merge, "placement": cmd_placement,
            "gaps": cmd_gaps, "renumber": cmd_renumber, "autocite": cmd_autocite}[a.cmd](a) or 0


if __name__ == "__main__":
    sys.exit(main())
