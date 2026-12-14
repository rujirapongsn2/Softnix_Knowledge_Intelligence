"""Query-focused passage selection without dropping short clauses or their exceptions."""
from collections import Counter
from collections.abc import Iterable
from difflib import SequenceMatcher
import math
import re
import unicodedata

PASSAGE_CHARS = 6000
ANSWER_CONTEXT_CHARS = 36000
_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")


def context_budgets(lengths: list[int]) -> list[int]:
    """Share context fairly: retain short clauses, and never omit later sources."""
    budgets = [0] * len(lengths)
    pending = set(range(len(lengths)))
    remaining = ANSWER_CONTEXT_CHARS
    while pending:
        share = min(PASSAGE_CHARS, remaining // len(pending))
        short = {i for i in pending if lengths[i] <= share}
        if not short:
            for i in pending:
                budgets[i] = share
            break
        for i in short:
            budgets[i] = lengths[i]
            remaining -= lengths[i]
        pending -= short
    return budgets


def normalized_text(value: str) -> str:
    return re.sub(r"[^\w\u0e00-\u0e7f]", "", unicodedata.normalize("NFKC", value).translate(_DIGITS).casefold().replace("_", ""))


def passage_query(query: str, title: str) -> str:
    """Remove literal title phrases so boilerplate cannot outrank the requested facts."""
    value = normalized_text(query)
    blocks = SequenceMatcher(None, value, normalized_text(title), autojunk=False).get_matching_blocks()
    for block in reversed(blocks):
        if block.size >= 12:
            value = value[:block.a] + " " + value[block.a + block.size:]
    return value if len(value.replace(" ", "")) >= 12 else query


def rank_passages(query: str, passages: list[str]) -> list[int]:
    """Rank Thai substrings as well as space-delimited text, with corpus-local IDF."""
    value = normalized_text(query)
    terms = {value[i:i + 4] for i in range(max(0, len(value) - 3))}
    texts = [normalized_text(p) for p in passages]
    frequencies = Counter(term for term in terms for p in texts if term in p)
    weights = {term: math.log(1 + (len(texts) + 1) / (count + 1)) for term, count in frequencies.items()}
    scores = [sum(weight for term, weight in weights.items() if term in p) / math.sqrt(1 + len(p) / 1000)
              for p in texts]
    return sorted(range(len(passages)), key=lambda i: (-scores[i], i))


def select_passage(query: str, content: str, max_chars: int = PASSAGE_CHARS) -> str:
    if len(content) <= max_chars:
        return content
    # Overlapping windows preserve local context. Prefer paragraph boundaries
    # where possible and retain source order in the selected output.
    # Each window starts inside the previous one, so a paragraph cut cannot leave unreachable text.
    width = min(1800, max_chars)
    windows = []
    start = 0
    while True:
        end = min(len(content), start + width)
        boundary = content.rfind("\n\n", start + width // 2, end)
        if boundary > start and end < len(content):
            end = boundary
        windows.append((start, end))
        if end >= len(content):
            break
        start = max(start + 1, end - 400)
    order = rank_passages(query, [content[a:b] for a, b in windows])
    selected = []
    for index in order:
        start, end = windows[index]
        spans = sorted(selected + [(start, end)])
        merged = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
            else:
                merged.append((a, b))
        if sum(b - a for a, b in merged) + 5 * max(0, len(merged) - 1) <= max_chars:
            selected = merged
    return "\n[…]\n".join(content[a:b] for a, b in selected)


def named_document_ids(query: str, identities: list[tuple[str, str, str]]) -> list[str] | None:
    """Resolve an explicitly named provincial instrument, without guessing a version.

    identities contain (id, title/filename, opening text). Publication-year
    filenames may differ from the instrument year printed in the opening.
    Multiple provinces and weak/ambiguous title matches retain normal search.
    """
    provinces = re.findall(r"จังหวัด([ก-๙]+)", query)
    if len(set(provinces)) != 1:
        return None
    if re.search(r"เปรียบเทียบ|เทียบกับ|ระหว่าง|ต่างกัน|แตกต่าง|compare|versus", query, re.IGNORECASE):
        return None
    value = normalized_text(query)
    years = set(re.findall(r"พศ(\d{4})", value))
    if len(years) != 1 or not any(normalized_text(word) in value for word in ("ข้อกำหนด", "ข้อบังคับ", "ประกาศ", "ระเบียบ")):
        return None
    versions = set(re.findall(r"ฉบับที่[\s_-]*(\d+)", query.translate(_DIGITS)))
    if len(versions) > 1:
        return None
    province = normalized_text("จังหวัด" + provinces[0])
    matches = []
    for doc_id, title, opening in identities:
        name = normalized_text(title)
        identity = name + normalized_text(opening)
        if province not in name or not years.issubset(set(re.findall(r"พศ(\d{4})", identity))):
            continue
        doc_versions = set(re.findall(r"ฉบับที่[\s_-]*(\d+)", title.translate(_DIGITS)))
        if versions != doc_versions:
            continue
        longest = SequenceMatcher(None, value, name, autojunk=False).find_longest_match().size
        if longest >= 24:
            matches.append((longest, doc_id))
    if not matches:
        return None
    best = max(score for score, _ in matches)
    selected = [doc_id for score, doc_id in matches if score == best]
    return selected if len(selected) <= 5 else None


def explicit_title_ids(query: str, identities: Iterable[tuple[str, str | None, str]]) -> set[str]:
    """Accept a whole, distinctive title or an explicit version suffix, never a fuzzy best hit."""
    if re.search(r"เปรียบเทียบ|เทียบกับ|ระหว่าง|ต่างกัน|แตกต่าง|\b(compare|versus|vs)\b", query, re.I):
        return set()

    def canonical(value: str) -> str:
        return " ".join(value.translate(_DIGITS).casefold().split())

    value = canonical(query)
    matches, versions = set(), set()
    qualifiers = set(re.findall(r"\(([^()]{3,})\)", value))
    for doc_id, title, filename in identities:
        for label in (title, filename):
            name = canonical(label or "")
            if not name:
                continue
            quoted = f'"{name}"' in value or f'“{name}”' in value
            if name in value and (quoted or len(name) >= 12):
                # A shared title stem followed by a version qualifier is not an exact match.
                left = r"(?<![a-z0-9])" if re.match("[a-z0-9]", name) else ""
                right = r"(?![a-z0-9])" if re.search("[a-z0-9]$", name) else ""
                if re.search(left + re.escape(name) + right + r"(?!\s*\()", value):
                    matches.add(doc_id)
            if not qualifiers:
                continue
            suffix = re.search(r"\(([^()]+)\)(?:\.\w+)?$", name)
            if suffix and suffix[1] in qualifiers:
                # Require a shared subject. A generic "(final)" alone may identify an unrelated file.
                subject = name[:suffix.start()].strip()
                prefix = value.split(f"({suffix[1]})", 1)[0].rstrip()
                if any(subject.startswith(prefix[i:]) for i in range(max(0, len(prefix) - len(subject)), len(prefix) - 3)
                       if i == 0 or prefix[i-1].isspace()):
                    versions.add(doc_id)
    return matches or versions


def distinct_passages(sources: list[dict]) -> list[dict]:
    """Prefer a local chunk locator over an equivalent remote excerpt."""
    unique = {}
    for source in sources:
        text = " ".join((source.get("excerpt") or "").split())
        key = (source["document_id"], text, None if text else source.get("chunk_id"))
        previous = unique.get(key)
        if previous is None or (previous.get("chunk_index") is None and source.get("chunk_index") is not None):
            unique[key] = source
    return [{**item, "citation_id": f"S{i}"} for i, item in enumerate(unique.values(), 1)]


def conflicting_terms(sources: list[dict]) -> set[str]:
    """Flag potential differences across documents on the same provision, without deciding validity."""
    groups = {}
    for source in sources:
        if not source.get("section_number"):
            continue
        key = (source.get("section_kind"), str(source["section_number"]).translate(_DIGITS).strip())
        text = " ".join((source.get("excerpt") or "").translate(_DIGITS).casefold().split())
        terms = re.findall(
            r"ไม่น้อยกว่า|ไม่เกิน|อย่างน้อย|อย่างมาก|ภายใน|(?:นับแต่|เว้นแต่|หาก|ในกรณีที่|เมื่อ)[^,.;\n]{1,35}|"
            r"ห้าม|ต้อง|อาจ|ไม่นานกว่า|at least|no more than|within|unless|"
            r"(?:(?:ศูนย์|หนึ่ง|สอง|สาม|สี่|ห้า|หก|เจ็ด|แปด|เก้า|สิบ|ร้อย|พัน|หมื่น|แสน|ล้าน|ยี่|เอ็ด)+|[0-9]+(?:[.,][0-9]+)*)\s*(?:วัน|เดือน|ปี|บาท|ชั่วโมง|%|days?|years?)|"
            r"[0-9]+(?:[.,][0-9]+)*", text)
        groups.setdefault(key, {}).setdefault(source["document_id"], []).extend(terms)
    return {doc_id for group in groups.values() if len({tuple(v) for v in group.values()}) > 1
            for doc_id in group}
