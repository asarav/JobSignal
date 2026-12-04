"""Keyword extraction and normalization (spec sec 12)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_TAXONOMY_PATH = Path(__file__).resolve().parents[3] / "data" / "taxonomy" / "v2.json"


def load_taxonomy(path: Path | None = None) -> dict[str, Any]:
    p = path or _TAXONOMY_PATH
    return json.loads(p.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def normalize_token(tok: str) -> str:
    return tok.strip().lower()


def _match_key(value: str) -> str:
    """How a surface spelling (and an alias) is compared.

    Hyphens and runs of whitespace are equivalent, so ``spring-boot``,
    ``Spring Boot`` and ``spring  boot`` all reach the same skill.
    """
    return re.sub(r"[\s\-]+", " ", value.lower()).strip()


def _alias_variant(alias: str) -> str:
    """Regex for one alias: literal, but words may be joined by space/hyphen."""
    return re.escape(alias).replace(r"\ ", r"[\s\-]+")


def _compile_aliases(
    alias_map: dict[str, str],
) -> tuple[re.Pattern[str], dict[str, str]]:
    """One alternation for the whole taxonomy.

    Scanning 600+ aliases one at a time over every posting is quadratic in the
    taxonomy size; one regex keeps extraction linear in the text.  Longest
    aliases come first so ``react native`` wins over ``react``.
    """
    lookup: dict[str, str] = {}
    variants: list[str] = []
    for alias in sorted(alias_map, key=len, reverse=True):
        lookup[_match_key(alias)] = alias_map[alias]
        variants.append(_alias_variant(alias))
    if not variants:
        return re.compile(r"(?!)"), lookup
    pattern = re.compile(
        r"(?<![a-z0-9])(?:" + "|".join(variants) + r")(?![a-z0-9])",
        re.IGNORECASE,
    )
    return pattern, lookup


class KeywordNormalizer:
    def __init__(self, taxonomy: dict[str, Any] | None = None) -> None:
        self.taxonomy: dict[str, Any] = taxonomy or load_taxonomy()
        self._by_id: dict[str, dict[str, Any]] = {s["id"]: s for s in self.taxonomy["skills"]}
        self._alias_map: dict[str, str] = {}
        for s in self.taxonomy["skills"]:
            # A product name that is also an ordinary word (Chef, Workday,
            # Windows) only matches through a qualified alias.
            if s.get("match_canonical", True):
                self._alias_map[s["canonical"].lower()] = s["id"]
            for a in s.get("aliases", []):
                self._alias_map[a.lower()] = s["id"]
        self._pattern, self._lookup = _compile_aliases(self._alias_map)

    def normalize(self, mention: str) -> str | None:
        key = mention.strip().lower()
        return self._alias_map.get(key)

    def taxonomy_version(self) -> str:
        return str(self.taxonomy.get("version", "taxonomy.v1"))

    def implications(self) -> list[tuple[str, str, float]]:
        out: list[tuple[str, str, float]] = []
        for i in self.taxonomy.get("implications", []):
            out.append((str(i["from"]), str(i["to"]), float(i["strength"])))
        return out


def normalize_skill_ids(values: object) -> list[str]:
    """Normalize user-entered skill names to canonical taxonomy IDs."""
    if not isinstance(values, list):
        return []
    normalizer = KeywordNormalizer()
    out: list[str] = []
    for value in values:
        key = normalizer.normalize(str(value)) or str(value).strip().lower()
        if key and key not in out:
            out.append(key)
    return out


class KeywordExtractor:
    def __init__(self, normalizer: KeywordNormalizer | None = None) -> None:
        self.normalizer = normalizer or KeywordNormalizer()

    def mentions(self, text: str) -> list[str]:
        """Skill IDs written in the text itself, without taxonomy implications."""
        return sorted({sid for sid, _start, _end in self.mentions_with_spans(text)})

    def mentions_with_spans(self, text: str) -> list[tuple[str, int, int]]:
        """Skill mentions with character offsets, for evidence refs (spec sec 10.3)."""
        body = text or ""
        lowered = body.lower()
        found: list[tuple[str, int, int]] = []
        for match in self.normalizer._pattern.finditer(body):
            sid = self.normalizer._lookup.get(_match_key(match.group(0)))
            if sid is None:
                continue
            if sid == "go" and _is_english_go(
                lowered, match.start(), match.end()
            ):
                continue
            if sid == "swift" and _is_prose_swift(
                lowered, match.start(), match.end()
            ):
                continue
            if sid == "ms_excel" and _is_prose_excel(
                lowered, match.start(), match.end()
            ):
                continue
            found.append((sid, match.start(), match.end()))
        found.sort(key=lambda item: (item[1], -(item[2] - item[1])))
        # One ref per span: the longest alias wins where aliases overlap.
        deduped: list[tuple[str, int, int]] = []
        for item in found:
            if deduped and item[1] < deduped[-1][2]:
                continue
            deduped.append(item)
        return deduped

    def extract(self, text: str) -> list[str]:
        found = set(self.mentions(text))
        # implications
        for frm, to, strength in self.normalizer.implications():
            if frm in found and strength >= 0.5:
                found.add(to)
        return sorted(found)


#: Words that follow the verb "go" far more often than the language name:
#: "go the extra mile", "go live", "go further together".
_GO_PROSE_TAIL = re.compile(
    r"\s+(?:the|above|beyond|live|back|ahead|up|down|through|green|forward|"
    r"on|off|out|away|home|big|global|getter|to|into|without|further|together|"
    r"great|better|anywhere|somewhere|viral|public|fast|slow|deep|hard|easy|"
    r"longer|farther|smoothly|unnoticed|unpunished|unanswered|unchallenged|"
    r"unchecked|wrong|right|missing|bad|good|well)\b"
)
#: Words before ``go`` that make it a verb ("want to go", "we go").
_GO_PROSE_HEAD = re.compile(
    r"(?:\b(?:to|can|could|will|would|should|may|might|must|we|they|you|i|"
    r"let's|lets|just|never|always|please|don't|doesn't|didn't|cannot|"
    r"wanna|gonna|where|when|how|who)\s+)$"
)


#: Contexts that make a bare "swift" the Apple language rather than prose or
#: the singer: an iOS/macOS posting names at least one of these.
_SWIFT_CONTEXT = re.compile(
    r"(?<![a-z0-9])(?:ios|ipados|macos|watchos|tvos|xcode|swiftui|uikit|"
    r"objective-c|app store)(?![a-z0-9])"
)


#: Contexts that make a bare "excel" the spreadsheet tool rather than the
#: verb ("you will excel in a fast-paced environment") or a generic
#: office-suite aside ("Word, Outlook, and Excel").
_EXCEL_CONTEXT = re.compile(
    r"(?<![a-z0-9])(?:spreadsheets?|pivot\s+tables?|pivot\s+charts?|"
    r"vlookup|xlookup|formulas?|worksheets?|workbooks?|google\s+sheets|"
    r"ms\s+office|microsoft\s+office|data\s+entry|macros?)(?![a-z0-9])"
)


def _is_prose_excel(text: str, start: int, end: int) -> bool:
    """Whether a bare ``excel`` is ordinary prose, not the spreadsheet tool.

    ``Excel`` is also a verb ("you will excel here") and a name in an
    office-suite list ("Word, Outlook, and Excel") that names the product
    without stating a spreadsheet capability.  Specificity gate: only the
    bare word is guarded; qualified aliases such as ``ms excel`` and
    ``excel spreadsheets`` bypass this guard.  Context gate: the bare word
    counts only when its sentence carries an explicit spreadsheet cue.
    """
    if _match_key(text[start:end]) != "excel":
        return False
    sentence_start = max(
        text.rfind(".", 0, start),
        text.rfind("\n", 0, start),
        text.rfind(";", 0, start),
    ) + 1
    tail = text[end:]
    cuts = [
        index for index in (tail.find("."), tail.find("\n"), tail.find(";"))
        if index >= 0
    ]
    sentence_end = end + (min(cuts) if cuts else len(tail))
    return _EXCEL_CONTEXT.search(text[sentence_start:sentence_end]) is None


def _is_prose_swift(text: str, start: int, end: int) -> bool:
    """Whether a bare ``swift`` is ordinary prose instead of the language.

    ``Swift`` is also an adjective ("a swift response") and a surname.  Count
    it only when the posting carries Apple-platform context; qualified aliases
    such as ``swift language`` bypass this guard.
    """
    if _match_key(text[start:end]) != "swift":
        return False
    # A requirements bullet that is only the word "Swift" is the language;
    # prose never uses it as a whole sentence.
    if text.strip().strip(".:;,").lower() == "swift":
        return False
    return _SWIFT_CONTEXT.search(text) is None


def _is_english_go(text: str, start: int, end: int) -> bool:
    """Whether ``go`` is ordinary prose ("go-to-market") rather than the language.

    The language is written in skill contexts ("Python, Go and Java", "using
    Go", "Go services").  Prose uses it as a verb, which the surrounding words
    reveal: "go further", "Go into training", "want to go".  A domain such as
    ``GO.gov`` is not the language either.
    """
    if (start and text[start - 1] == "-") or (end < len(text) and text[end] == "-"):
        return True
    if re.match(r"\.[a-z]", text[end:]):
        return True
    if _GO_PROSE_TAIL.match(text[end:]):
        return True
    return bool(_GO_PROSE_HEAD.search(text[max(0, start - 12) : start]))
