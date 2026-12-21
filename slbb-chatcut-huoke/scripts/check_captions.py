#!/usr/bin/env python3
"""Deterministic caption QA gate: full pagination, zero empty cards, no maxLines, safe area, hard glossary, cross-card split & script terms."""
import argparse
import json
from pathlib import Path
import re
import sys

_PLACEHOLDER_CONFUSABLES = {"-", "—", "–", "无", "none", "n/a"}
_SCRIPT_IGNORE_TOKENS = {
    "http", "https", "www", "com", "cn", "org", "net", "io",
    "mp4", "mov", "mp3", "wav", "jpg", "jpeg", "png", "txt", "md", "json", "py", "jsx",
    "ip", "xh",  # handled explicitly when uppercase in glossary; lowercase filenames ignored via extension filter
}


def weighted_char_width(text):
    total = 0.0
    for ch in text:
        if ch.isspace():
            total += 0.3
        elif ord(ch) < 128:
            total += 0.55
        else:
            total += 1.0
    return total


def parse_glossary(path):
    terms = []
    if not path:
        return terms
    lines = Path(path).expanduser().read_text(encoding="utf-8").splitlines()
    for line in lines:
        s = line.strip()
        if not s.startswith("|") or s.startswith("|---") or "标准写法" in s:
            continue
        cols = [c.strip() for c in s.strip("|").split("|")]
        if not cols or not cols[0] or cols[0].startswith("-"):
            continue
        standard = cols[0].strip("`'\"“”")
        confusables = []
        if len(cols) >= 2 and cols[1]:
            for token in re.split(r"[/,，、；;]+", cols[1]):
                tok = token.strip().strip("`'\"“”")
                if not tok or tok.lower() in _PLACEHOLDER_CONFUSABLES:
                    continue
                if tok.lower() != standard.lower() and len(tok) <= 24:
                    confusables.append(tok)
        terms.append((standard, confusables))
    return terms


def parse_script_terms(path, section=None):
    """Extract technical ASCII/mixed terms from a spoken script (.md/.txt).

    Returns (terms_list, single_scope_bool).
    When the script has <=1 '##' heading or --script-section matches a section,
    single_scope is True and missing terms are also reported for audio verification.
    """
    if not path:
        return [], False
    raw = Path(path).expanduser().read_text(encoding="utf-8")
    lines = raw.splitlines()

    # Split by level-2 markdown headings ('## ')
    sections = []
    cur_heading = None
    cur_lines = []
    for line in lines:
        if line.startswith("## "):
            if cur_heading is not None or cur_lines:
                sections.append((cur_heading, cur_lines))
            cur_heading = line[3:].strip()
            cur_lines = []
        else:
            cur_lines.append(line)
    if cur_heading is not None or cur_lines:
        sections.append((cur_heading, cur_lines))

    headed = [(h, ls) for h, ls in sections if h is not None]
    if section:
        matched = [(h, ls) for h, ls in headed if section.lower() in h.lower()]
        if not matched:
            raise ValueError(f"Script section not found matching: {section!r}")
        target_lines = [ln for _, ls in matched for ln in ls]
        single_scope = True
    elif len(headed) <= 1:
        target_lines = [ln for _, ls in sections for ln in ls]
        single_scope = True
    else:
        # Multi-clip script without section filter: use terms for case/split protection only
        target_lines = [ln for _, ls in headed for ln in ls]
        single_scope = False

    # Filter out metadata/blockquote/title lines and URLs
    body_lines = []
    for ln in target_lines:
        s = ln.strip()
        if not s or s.startswith(">") or s.startswith("#"):
            continue
        s = re.sub(r"https?://\S+", " ", s)
        body_lines.append(s)
    body = "\n".join(body_lines)

    seen = {}
    for m in re.finditer(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9+._-]*[A-Za-z0-9](?![A-Za-z0-9_])", body):
        tok = m.group(0).strip("._-")
        if len(tok) < 2:
            continue
        if tok.lower() in _SCRIPT_IGNORE_TOKENS and tok.islower():
            continue
        key = tok.lower()
        if key not in seen:
            seen[key] = tok
    return list(seen.values()), single_scope


def has_forbidden_key(obj, key="maxLines"):
    if isinstance(obj, dict):
        if key in obj:
            return True
        return any(has_forbidden_key(v, key) for v in obj.values())
    if isinstance(obj, list):
        return any(has_forbidden_key(v, key) for v in obj)
    return False


def _term_regex(term):
    if term.isascii():
        return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(term) + r"(?![A-Za-z0-9_])", re.I)
    return re.compile(re.escape(term))


def _spans_overlap(span, claimed):
    s, e = span
    return any(not (e <= cs or s >= ce) for cs, ce in claimed)


def _merge_terms(glossary_terms, script_terms):
    merged = {}
    order = []
    for std, confusables in (glossary_terms or []):
        key = std.lower()
        if key not in merged:
            merged[key] = [std, list(confusables)]
            order.append(key)
        else:
            existing = merged[key][1]
            for c in confusables:
                if c not in existing:
                    existing.append(c)
    for tok in (script_terms or []):
        key = tok.lower()
        if key not in merged:
            merged[key] = [tok, []]
            order.append(key)
    # Sort longest standard term first so 'SKILL.md' claims span before 'Skill', 'Claude Code' before 'Claude'
    items = [tuple(merged[k]) for k in order]
    items.sort(key=lambda pair: len(pair[0]), reverse=True)
    return items


def check_captions(
    data,
    *,
    glossary_terms=None,
    script_terms=None,
    script_single_scope=False,
    strict_glossary=True,
    canvas_w=1080,
    canvas_h=1920,
    max_chars_per_line=16,
):
    errors = []
    warnings = []
    if not isinstance(data, dict):
        raise ValueError("Captions payload must be a JSON object")

    page = data.get("page")
    if isinstance(page, dict) and page.get("hasMore") is True:
        errors.append("Pagination incomplete: page.hasMore is true; read all pages via nextOffset first")

    cards = data.get("cards")
    if not isinstance(cards, list):
        raise ValueError("Captions payload missing 'cards' list")

    visible_cards = [c for c in cards if not c.get("hidden")]
    safe_x_min, safe_x_max = 0.10 * canvas_w, 0.90 * canvas_w
    safe_y_min, safe_y_max = 0.05 * canvas_h, 0.80 * canvas_h

    effective_terms = _merge_terms(glossary_terms, script_terms)

    prev_end = None
    glossary_hits = []
    for idx, card in enumerate(visible_cards):
        cid = card.get("id", f"#{idx}")
        text = card.get("text", "")
        if not isinstance(text, str) or not text.strip():
            errors.append(f"Card {idx} ({cid}): empty/whitespace text (orphan-card hazard)")
            continue
        if has_forbidden_key(card.get("ownStyle", {}), "maxLines"):
            errors.append(f"Card {idx} ({cid}): forbidden 'maxLines' override detected")

        start = card.get("start")
        end = card.get("end")
        if start is not None and end is not None:
            start_i, end_i = int(start), int(end)
            if end_i <= start_i:
                errors.append(f"Card {idx} ({cid}): non-positive timing ({start_i}..{end_i})")
            if prev_end is not None and start_i < prev_end - 1000:
                errors.append(f"Card {idx} ({cid}): overlaps previous card ({start_i} < {prev_end})")
            prev_end = max(prev_end or end_i, end_i)

        # Safe-area numeric check if layout box is present
        layout = card.get("ownLayout") or card.get("effectiveLayout") or {}
        if isinstance(layout, dict) and all(isinstance(layout.get(k), (int, float)) for k in ("left", "top", "width", "height")):
            l, t, w, h = layout["left"], layout["top"], layout["width"], layout["height"]
            if l < safe_x_min - 1 or (l + w) > safe_x_max + 1 or t < safe_y_min - 1 or (t + h) > safe_y_max + 1:
                errors.append(
                    f"Card {idx} ({cid}): layout ({l},{t},{w}x{h}) outside safe area "
                    f"x=[{safe_x_min:.0f},{safe_x_max:.0f}] y=[{safe_y_min:.0f},{safe_y_max:.0f}]"
                )

        # Line-count width heuristic (>2 lines risk)
        explicit_lines = text.splitlines()
        if len(explicit_lines) > 2:
            errors.append(f"Card {idx} ({cid}): has {len(explicit_lines)} explicit lines (max 2)")
        elif weighted_char_width(text) > max_chars_per_line * 2.0:
            warnings.append(
                f"Card {idx} ({cid}): estimated >2 lines (width={weighted_char_width(text):.1f} > {max_chars_per_line*2}): {text[:40]}"
            )

        # Per-card glossary spelling/case drift scan (longest-first span claiming)
        claimed_spans = []
        for std, confusables in effective_terms:
            if std.isascii():
                pat = _term_regex(std)
                for m in pat.finditer(text):
                    if _spans_overlap(m.span(), claimed_spans):
                        continue
                    claimed_spans.append(m.span())
                    if m.group(0) != std:
                        glossary_hits.append({
                            "kind": "case_mismatch",
                            "card_index": idx,
                            "card_id": cid,
                            "found": m.group(0),
                            "expected": std,
                        })
            for wrong in confusables:
                if not wrong:
                    continue
                wpat = _term_regex(wrong)
                for m in wpat.finditer(text):
                    if _spans_overlap(m.span(), claimed_spans):
                        continue
                    claimed_spans.append(m.span())
                    glossary_hits.append({
                        "kind": "confusable",
                        "card_index": idx,
                        "card_id": cid,
                        "found": m.group(0),
                        "expected": std,
                    })

    # Cross-card adjacent boundary stitching scan (catches split terms like '沃克巴'+'利' or 'Work'+'Buddy')
    seen_cross = set()
    for idx in range(len(visible_cards) - 1):
        c1, c2 = visible_cards[idx], visible_cards[idx + 1]
        t1 = c1.get("text", "")
        t2 = c2.get("text", "")
        if not isinstance(t1, str) or not isinstance(t2, str):
            continue
        a_r, b_l = t1.rstrip(), t2.lstrip()
        if not a_r or not b_l:
            continue
        id1 = c1.get("id", f"#{idx}")
        id2 = c2.get("id", f"#{idx + 1}")
        joined = a_r + b_l
        seam = len(a_r)
        joined_sp = a_r + " " + b_l

        for std, confusables in effective_terms:
            # 1) Standard term split across adjacent cards (e.g. 'Work' | 'Buddy' or 'Claude' | 'Code')
            if len(std) >= 2:
                pat = _term_regex(std)
                for hay, seam_lo, seam_hi in ((joined, seam, seam), (joined_sp, seam, seam + 1)):
                    if hay is joined_sp and " " not in std:
                        continue
                    for m in pat.finditer(hay):
                        if m.start() < seam_lo and m.end() > seam_hi:
                            sig = (idx, idx + 1, "cross_card_split", std)
                            if sig not in seen_cross:
                                seen_cross.add(sig)
                                glossary_hits.append({
                                    "kind": "cross_card_split",
                                    "card_index": idx,
                                    "next_card_index": idx + 1,
                                    "card_id": id1,
                                    "next_card_id": id2,
                                    "found": f"{a_r[m.start():]} | {b_l[:m.end() - seam_hi]}",
                                    "expected": std,
                                })
            # 2) Confusable split across adjacent cards (e.g. '沃克巴' | '利')
            for wrong in confusables:
                if not wrong or len(wrong) < 2:
                    continue
                wpat = _term_regex(wrong)
                for hay, seam_lo, seam_hi in ((joined, seam, seam), (joined_sp, seam, seam + 1)):
                    if hay is joined_sp and " " not in wrong:
                        continue
                    for m in wpat.finditer(hay):
                        if m.start() < seam_lo and m.end() > seam_hi:
                            sig = (idx, idx + 1, "cross_card_confusable", std, m.group(0))
                            if sig not in seen_cross:
                                seen_cross.add(sig)
                                glossary_hits.append({
                                    "kind": "cross_card_confusable",
                                    "card_index": idx,
                                    "next_card_index": idx + 1,
                                    "card_id": id1,
                                    "next_card_id": id2,
                                    "found": f"{a_r[m.start():]} | {b_l[:m.end() - seam_hi]}",
                                    "expected": std,
                                })

    # Promote glossary/split hits to hard errors by default
    if glossary_hits:
        for h in glossary_hits:
            if h["kind"].startswith("cross_card"):
                msg = (
                    f"Cards {h['card_index']}->{h['next_card_index']} "
                    f"({h['card_id']}->{h['next_card_id']}): {h['kind']} "
                    f"{h['found']!r} -> expected intact {h['expected']!r}"
                )
            else:
                msg = (
                    f"Card {h['card_index']} ({h['card_id']}): glossary {h['kind']} "
                    f"{h['found']!r} -> expected {h['expected']!r}"
                )
            if strict_glossary:
                errors.append(msg)
            else:
                warnings.append(msg)

    # Single-clip script coverage check: flag script technical terms completely absent from captions
    script_missing_terms = []
    if script_terms and script_single_scope:
        full_text = "\n".join(c.get("text", "") for c in visible_cards if isinstance(c.get("text"), str))
        for tok in script_terms:
            if not _term_regex(tok).search(full_text):
                script_missing_terms.append(tok)
        if script_missing_terms:
            warnings.append(
                f"Script technical term(s) not found in captions (verify against audio): {', '.join(script_missing_terms)}"
            )

    return {
        "captions_pass": not errors,
        "total_cards": len(cards),
        "visible_cards": len(visible_cards),
        "errors": errors,
        "warnings": warnings,
        "glossary_hits": glossary_hits,
        "script_missing_terms": script_missing_terms,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("file", type=Path, help="Merged read_captions JSON file")
    ap.add_argument("--glossary", type=Path, help="Optional terminology.md glossary file")
    ap.add_argument("--script", type=Path, help="Optional spoken script (.md/.txt) to cross-check technical terms")
    ap.add_argument("--script-section", type=str, default=None, help="Optional '##' heading substring when --script contains multiple clips")
    ap.add_argument("--warn-only-glossary", action="store_true", help="Downgrade glossary/cross-card hits to warnings instead of hard errors")
    ap.add_argument("--canvas-width", type=int, default=1080)
    ap.add_argument("--canvas-height", type=int, default=1920)
    ap.add_argument("--max-chars-per-line", type=float, default=16.0)
    args = ap.parse_args()
    try:
        data = json.loads(args.file.expanduser().read_text(encoding="utf-8"))
        terms = parse_glossary(args.glossary) if args.glossary else []
        script_terms, single_scope = parse_script_terms(args.script, section=args.script_section) if args.script else ([], False)
        res = check_captions(
            data,
            glossary_terms=terms,
            script_terms=script_terms,
            script_single_scope=single_scope,
            strict_glossary=not args.warn_only_glossary,
            canvas_w=args.canvas_width,
            canvas_h=args.canvas_height,
            max_chars_per_line=args.max_chars_per_line,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["captions_pass"] else 1
    except (OSError, ValueError) as exc:
        print(json.dumps({"captions_pass": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
