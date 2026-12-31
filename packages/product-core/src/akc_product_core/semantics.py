"""Deterministic, evidence-bound semantic projection for Product-Core v2.

The projection deliberately separates extraction from adjudication. Rule-derived
entities and relations remain warning-level knowledge, while contradiction
candidates always require review instead of becoming asserted truth.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from .supply_chain import (
    MAX_SUPPLY_RELATIONS_PER_PAGE,
    MAX_SUPPLY_RELATIONS_PER_SOURCE,
    SUPPLY_AUTHORITY,
    EntityResolver,
    Publisher,
    SupplyHit,
    extract_supply_hits,
    resolve_publisher,
)

Language = Literal["en", "ko", "ja", "zh", "mixed", "und"]
Polarity = Literal["positive", "negative"]
Modality = Literal["asserted", "normative", "uncertain", "reported"]

_SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?。\uff01\uff1f])\s+|[\r\n]+")
_TOKEN = re.compile(
    r"[A-Za-z][A-Za-z0-9._+-]*|[가-힣]{2,}|[\u3040-\u30ff]{2,}|[\u4e00-\u9fff]{2,}|\d+(?:[.,]\d+)*"
)
_NUMBER = re.compile(
    r"(?<![A-Za-z])[-+]?\d+(?:[.,]\d+)*(?:\s?(?:%|원|억원|만원|달러|USD|KRW|million|billion))?",
    re.IGNORECASE,
)
_LEGAL_ABBREVIATION_END = re.compile(r"\b(?:Inc|Ltd|Co|Corp|LLC|L\.P|S\.A|N\.V|Bros)\.$")
_QUESTION_END = re.compile(r"[?\uff1f]\s*$")
_ENGLISH_PREDICATE = re.compile(
    r"\b(?:is|are|was|were|be|been|has|have|had|does|do|did|will|would|shall|"
    r"should|must|approved|published|reported|shows?|demonstrates?|requires?|"
    r"prohibits?|contains?|uses?|achieves?|supports?|causes?|improves?|reduces?|"
    r"increased|decreased|"
    # Supply-chain and customer statements ("We utilize foundries ...", "Our customers
    # include ..."). Only verbs that are rarely nouns: source, supply, license, ship and
    # partner are read in the first person only (_FIRST_PERSON_PREDICATE).
    r"utili[sz](?:e|es|ed)|rel(?:y|ies|ied)|depend(?:s|ed)?|purchas(?:e|es|ed)|"
    r"manufactur(?:e|es|ed)|produc(?:e|es|ed)|procur(?:e|es|ed)|obtain(?:s|ed)?|"
    r"outsourc(?:e|es|ed)|fabricat(?:e|es|ed)|assembl(?:e|es|ed)|provid(?:e|es|ed)|"
    r"deliver(?:s|ed)?|includ(?:e|es|ed)|sell|sells|sold|distribut(?:e|es|ed)|"
    r"collaborat(?:e|es|ed)|serv(?:e|es|ed)|accounted|accounts?\s+for)\b",
    re.IGNORECASE,
)
_FIRST_PERSON_PREDICATE = re.compile(
    r"\b(?:we|the\s+company)\b(?:\s+[A-Za-z']+){0,3}?\s+"
    r"(?:sourc(?:e|es|ed)|suppl(?:y|ies|ied)|ship(?:s|ped)?|licen[sc](?:e|es|ed)|"
    r"partner(?:s|ed)?|buy|buys|bought)\b",
    re.IGNORECASE,
)
_CJK_PREDICATE_ENDING = re.compile(
    r"(?:이다|입니다|있다|없다|한다|했다|된다|됐다|하였다|보였다|나타났다|"
    r"발표했다|증가했다|감소했다|해야|다|する|した|である|です|ます|"
    r"是|为|有|无|显示|表明|增长|下降|必须|应当)$"
)
_METADATA_FRAGMENT = re.compile(
    r"^\s*[\"'{[(]*\s*(?:page|pages|page_number|pageno|bbox|bbox1000|x|y|"
    r"width|height|section|table|figure|fig)\s*[\"']*\s*[:=#]?\s*"
    r"[-+]?\d+(?:[.,]\d+)*(?:\s*[,}\])]+)?\s*$",
    re.IGNORECASE,
)
_NON_CONTRADICTION_TOPICS = frozenset(
    {
        "page",
        "pages",
        "page number",
        "pageno",
        "section",
        "table",
        "figure",
        "fig",
        "chapter",
        "appendix",
        "index",
        "version",
        "revision",
    }
)
_DATE_PATTERNS = (
    re.compile(r"\b(?:19|20)\d{2}[-/.](?:0?[1-9]|1[0-2])[-/.](?:0?[1-9]|[12]\d|3[01])\b"),
    re.compile(r"\b(?:19|20)\d{2}[-/.](?:0?[1-9]|1[0-2])\b"),
    re.compile(r"\b(?:19|20)\d{2}\b"),
    re.compile(r"(?:19|20)\d{2}년\s*(?:1[0-2]|0?[1-9])?월?\s*(?:3[01]|[12]\d|0?[1-9])?일?"),
)
_TITLE_ENTITY = re.compile(
    r"\b(?:[A-Z][A-Za-z0-9&.-]{1,})(?:\s+(?:[A-Z][A-Za-z0-9&.-]{1,})){1,4}\b"
)
_ACRONYM = re.compile(r"\b[A-Z][A-Z0-9-]{1,11}\b")
_KOREAN_ORGANIZATION = re.compile(
    r"(?:[가-힣A-Za-z0-9]+(?:주식회사|대학교|연구원|위원회|법원|은행|공사|재단|협회|부|청))"
)
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "were",
        "with",
        "및",
        "그",
        "그리고",
        "대한",
        "되는",
        "에서",
        "으로",
        "은",
        "는",
        "이",
        "가",
        "을",
        "를",
        "と",
        "の",
        "は",
        "が",
        "を",
        "に",
        "で",
        "了",
        "的",
        "是",
        "在",
        "和",
    }
)
_KOREAN_PARTICLES = (
    "으로",
    "에서",
    "에게",
    "까지",
    "부터",
    "처럼",
    "보다",
    "은",
    "는",
    "이",
    "가",
    "을",
    "를",
    "와",
    "과",
    "의",
    "에",
    "도",
    "만",
)
_NEGATION = (
    " not ",
    " no ",
    " never ",
    "without",
    "cannot",
    "can't",
    "doesn't",
    "didn't",
    "아니다",
    "않",
    "없",
    "못",
    "禁止",
    "ない",
    "不是",
    "没有",
    "不得",
)
_NORMATIVE = (
    " must ",
    " shall ",
    " required",
    "prohibited",
    "해야",
    "하여야",
    "금지",
    "필수",
    "なければなら",
    "禁止",
    "必须",
    "应当",
    "不得",
)
_UNCERTAIN = (
    " may ",
    " might ",
    " could ",
    "likely",
    "estimate",
    "forecast",
    "possible",
    "가능",
    "추정",
    "예상",
    "전망",
    "수 있다",
    "可能",
    "预计",
    "推定",
)
_REPORTED = (
    "according to",
    "reported",
    "announced",
    "stated",
    "밝혔",
    "보고",
    "발표",
    "によると",
    "発表",
    "据",
    "报告",
    "宣布",
)
_AUTHORITY_TIERS: tuple[tuple[frozenset[str], str, float], ...] = (
    (
        frozenset(
            {"regulatory_filing", "statute", "court_record", "official", "authority_verified"}
        ),
        "official",
        1.0,
    ),
    (frozenset({"peer_reviewed", "academic", "standard"}), "reviewed", 0.85),
    (frozenset({"contract", "policy", "internal_approved"}), "controlled", 0.7),
    (frozenset({"informal", "web", "user_supplied"}), "informal", 0.4),
    (frozenset({"unclassified"}), "unclassified", 0.0),
)
_DOMAIN_KEYWORDS: dict[str, tuple[str, ...]] = {
    "finance": (
        "revenue",
        "income",
        "asset",
        "liability",
        "filing",
        "매출",
        "영업이익",
        "재무",
        "공시",
        "資産",
        "收入",
    ),
    "legal": (
        "agreement",
        "contract",
        "clause",
        "party",
        "liability",
        "계약",
        "조항",
        "당사자",
        "의무",
        "契約",
        "合同",
    ),
    "research": (
        "abstract",
        "method",
        "dataset",
        "experiment",
        "citation",
        "초록",
        "방법론",
        "실험",
        "연구",
        "論文",
        "研究",
    ),
    "technical": (
        "api",
        "architecture",
        "component",
        "procedure",
        "requirement",
        "오류",
        "아키텍처",
        "구성요소",
        "기술",
        "仕様",
        "接口",
    ),
    "course": (
        "lecture",
        "syllabus",
        "assignment",
        "lesson",
        "강의",
        "교재",
        "과제",
        "講義",
        "课程",
    ),
    "personal": (
        "meeting note",
        "diary",
        "journal",
        "memo",
        "회의록",
        "일기",
        "메모",
        "日記",
        "备忘",
    ),
}
_DOMAIN_OBJECT_TYPES: dict[str, tuple[str, ...]] = {
    "finance": ("company", "filing", "statement", "metric", "risk"),
    "legal": ("contract", "party", "clause", "obligation", "date"),
    "research": ("paper", "author", "method", "dataset", "finding"),
    "technical": ("product", "component", "procedure", "requirement", "issue"),
    "course": ("course", "module", "concept", "assignment", "resource"),
    "personal": ("note", "person", "topic", "task", "event"),
    "mixed": ("document", "note", "entity", "relation", "claim"),
}
# Bounds on contradiction candidates (D0 2026-11-09). IMPLEMENTED_NOT_PROVEN, uncalibrated: the
# values come from measured output bytes, not from contradiction precision/recall on any corpus.
#
# Pairing is quadratic in a topic group. A 12-page scan of 216 lines that differ only in their
# numbers ("Line 07 on page 3: ...") formed one group and 23,220 pairs: 168.8 MB of Core
# response, against the 32 MiB OUTPUT_BUDGET_BYTES. Against the same scan with its pairs
# withheld, one pair cost 7,049 B of response and 4,716 B of package.
#
# Per compile: 1,024 pairs. A synthetic input at that bound (three groups, 1,020 pairs, 72
# claims) measured 8.8 MB of response and 5.7 MB of package, about a quarter of the budget, so
# the contradiction path alone can no longer push a compile over it. Per group: C(32, 2) = 496,
# a group of 32 claims; the largest group in every existing fixture is 30 claims and 435 pairs,
# so no output below these bounds changes. A group past a bound emits no pair at all (a partial
# subset would be arbitrary and would look complete) and is named in a review reason with its
# claim and pair counts instead. Nothing is dropped silently.
MAX_CONTRADICTION_PAIRS_PER_GROUP = 496
MAX_CONTRADICTION_PAIRS_PER_COMPILE = 1_024


def _stable_id(prefix: str, *parts: str) -> str:
    payload = "\x1f".join(f"{len(part)}:{part}" for part in parts)
    return f"{prefix}_{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


def _normalized_space(value: str) -> str:
    return " ".join(value.split())


def detect_language(value: str) -> Language:
    counts = {
        "en": len(re.findall(r"[A-Za-z]", value)),
        "ko": len(re.findall(r"[가-힣]", value)),
        "ja": len(re.findall(r"[\u3040-\u30ff]", value)),
        "zh": len(re.findall(r"[\u4e00-\u9fff]", value)),
    }
    nonzero = sorted(
        ((count, language) for language, count in counts.items() if count), reverse=True
    )
    if not nonzero:
        return "und"
    total = sum(count for count, _ in nonzero)
    if len(nonzero) > 1 and nonzero[1][0] / total >= 0.2:
        return "mixed"
    return nonzero[0][1]  # type: ignore[return-value]


def _split_sentences(value: str) -> list[str]:
    """Split at sentence boundaries, but not inside `Micron Technology, Inc. and ...`.

    A space-only boundary after a legal-form abbreviation (Inc. Ltd. Co. Corp.) is not a
    sentence end when the next piece starts lowercase or with a parenthesis: that split cut a
    10-K supplier list in half and lost every name after the first abbreviation.
    """
    pieces: list[tuple[str, str]] = []
    last = 0
    for match in _SENTENCE_BOUNDARY.finditer(value):
        pieces.append((value[last : match.start()], match.group(0)))
        last = match.end()
    pieces.append((value[last:], ""))
    parts: list[str] = []
    current = ""
    for index, (text, separator) in enumerate(pieces):
        current = f"{current}{text}"
        following = pieces[index + 1][0].lstrip() if index + 1 < len(pieces) else ""
        if (
            separator
            and not separator.strip()
            and "\n" not in separator
            and _LEGAL_ABBREVIATION_END.search(current)
            and following[:1]
            and (following[0].islower() or following[0] == "(")
        ):
            current = f"{current} "
            continue
        parts.append(current)
        current = ""
    return parts


def _sentences(value: str) -> tuple[str, ...]:
    rows = tuple(
        sentence
        for sentence in (
            _normalized_space(item).strip("-•· \t") for item in _split_sentences(value)
        )
        if len(sentence) >= 3 and any(character.isalnum() for character in sentence)
    )
    return rows or ((_normalized_space(value),) if value.strip() else ())


def _is_semantic_claim_candidate(value: str) -> bool:
    """Keep OCR provenance intact while rejecting index-like semantic projections."""

    normalized = _normalized_space(value).strip()
    if sum(character.isalpha() for character in normalized) < 2:
        return False
    if re.match(r"[a-z]", normalized):
        return False
    if _METADATA_FRAGMENT.fullmatch(normalized):
        return False
    if re.fullmatch(r"https?://\S+", normalized, re.IGNORECASE):
        return False
    if _QUESTION_END.search(normalized):
        return False
    if _ENGLISH_PREDICATE.search(normalized) or _FIRST_PERSON_PREDICATE.search(normalized):
        return True
    # Unfinished OCR lines remain available as evidence-bound retrieval chunks. They
    # do not become asserted graph claims merely because they are long.
    return bool(_CJK_PREDICATE_ENDING.search(normalized.rstrip(".!?\u3002\uff01\uff1f")))


def _tokens(value: str) -> tuple[str, ...]:
    normalized: list[str] = []
    for raw in _TOKEN.findall(value):
        token = raw.casefold()
        if re.fullmatch(r"[가-힣]{3,}", token):
            for particle in _KOREAN_PARTICLES:
                if token.endswith(particle) and len(token) - len(particle) >= 2:
                    token = token[: -len(particle)]
                    break
        normalized.append(token)
    return tuple(normalized)


def semantic_tokens(value: str) -> tuple[str, ...]:
    """Return the versioned script-aware lexical units used by semantic retrieval."""

    return tuple(token for token in _tokens(value) if token not in _STOPWORDS)


def _temporal_refs(value: str) -> tuple[str, ...]:
    found: list[str] = []
    for pattern in _DATE_PATTERNS:
        found.extend(_normalized_space(match.group(0)) for match in pattern.finditer(value))
    return tuple(dict.fromkeys(found))


def _modality(value: str) -> Modality:
    lowered = f" {value.casefold()} "
    if any(marker in lowered for marker in _NORMATIVE):
        return "normative"
    if any(marker in lowered for marker in _UNCERTAIN):
        return "uncertain"
    if any(marker in lowered for marker in _REPORTED):
        return "reported"
    return "asserted"


def _polarity(value: str) -> Polarity:
    lowered = f" {value.casefold()} "
    return "negative" if any(marker in lowered for marker in _NEGATION) else "positive"


def authority_tier(authority: str) -> tuple[str, float]:
    normalized = authority.casefold().strip()
    for aliases, tier, score in _AUTHORITY_TIERS:
        if normalized in aliases:
            return tier, score
    return "informal", 0.25


def _entity_candidates(value: str) -> tuple[tuple[str, str], ...]:
    rows: list[tuple[str, str]] = []
    rows.extend((match.group(0), "organization") for match in _KOREAN_ORGANIZATION.finditer(value))
    rows.extend((match.group(0), "named_entity") for match in _TITLE_ENTITY.finditer(value))
    rows.extend((match.group(0), "acronym") for match in _ACRONYM.finditer(value))
    deduplicated: dict[str, tuple[str, str]] = {}
    for label, entity_type in rows:
        canonical = _normalized_space(label).strip(".,;:()[]{}")
        if len(canonical) < 2:
            continue
        deduplicated.setdefault(canonical.casefold(), (canonical, entity_type))
    return tuple(deduplicated[key] for key in sorted(deduplicated))


def _topic_key(value: str) -> str:
    without_dates = value
    for pattern in _DATE_PATTERNS:
        without_dates = pattern.sub(" ", without_dates)
    without_numbers = _NUMBER.sub(" ", without_dates)
    tokens = [token for token in _tokens(without_numbers) if token not in _STOPWORDS]
    return " ".join(tokens[:12])


@dataclass(frozen=True, slots=True)
class SemanticSource:
    logical_id: str
    source_id: str
    source_version_id: str
    evidence_id: str
    text: str
    authority: str
    # None for native text: no page, so the per-page relation cap does not apply.
    page_number1: int | None = 0


@dataclass(frozen=True, slots=True)
class SemanticEntity:
    entity_id: str
    canonical_name: str
    entity_type: str
    claim_ids: tuple[str, ...]
    evidence_ids: tuple[str, ...]

    def as_record(self) -> dict[str, object]:
        return {
            "entityId": self.entity_id,
            "canonicalName": self.canonical_name,
            "entityType": self.entity_type,
            "claimIds": list(self.claim_ids),
            "evidenceIds": list(self.evidence_ids),
        }


@dataclass(frozen=True, slots=True)
class SemanticClaim:
    claim_id: str
    logical_id: str
    source_id: str
    source_version_id: str
    evidence_id: str
    text: str
    language: Language
    polarity: Polarity
    modality: Modality
    authority: str
    authority_tier: str
    authority_score: float
    temporal_refs: tuple[str, ...]
    numeric_values: tuple[str, ...]
    entity_ids: tuple[str, ...]
    topic_key: str
    retrieval_terms: tuple[str, ...]

    def as_record(self) -> dict[str, object]:
        return {
            "claimId": self.claim_id,
            "logicalId": self.logical_id,
            "sourceId": self.source_id,
            "sourceVersionId": self.source_version_id,
            "evidenceId": self.evidence_id,
            "text": self.text,
            "language": self.language,
            "polarity": self.polarity,
            "modality": self.modality,
            "authority": self.authority,
            "authorityTier": self.authority_tier,
            "authorityScore": self.authority_score,
            "temporalRefs": list(self.temporal_refs),
            "numericValues": list(self.numeric_values),
            "entityIds": list(self.entity_ids),
            "topicKey": self.topic_key,
            "retrievalTerms": list(self.retrieval_terms),
        }


@dataclass(frozen=True, slots=True)
class SemanticRelation:
    """An edge between two graph nodes, bound to the evidence it was read in.

    `mentions` is claim -> entity. `supplies` and `purchases_from` are entity -> entity
    (supply_chain.py): subject and object are entity IDs, `claim_id` names the sentence they
    were read in, and `publisher_evidence_id` the evidence that established who "we" is.
    """

    relation_id: str
    subject_id: str
    predicate: Literal["mentions", "supplies", "purchases_from"]
    object_id: str
    evidence_id: str
    claim_id: str | None = None
    rule: str | None = None
    publisher_evidence_id: str | None = None

    def as_record(self) -> dict[str, str]:
        record = {
            "relationId": self.relation_id,
            "subjectId": self.subject_id,
            "predicate": self.predicate,
            "objectId": self.object_id,
            "evidenceId": self.evidence_id,
        }
        if self.predicate != "mentions":
            record["authority"] = SUPPLY_AUTHORITY
            record["claimId"] = self.claim_id or ""
            record["rule"] = self.rule or ""
            record["publisherEvidenceId"] = self.publisher_evidence_id or ""
        return record


@dataclass(frozen=True, slots=True)
class ContradictionCandidate:
    contradiction_id: str
    claim_ids: tuple[str, str]
    topic_key: str
    reason: Literal["numeric_disagreement", "polarity_disagreement"]
    temporal_refs: tuple[str, ...]

    def as_record(self) -> dict[str, object]:
        return {
            "contradictionId": self.contradiction_id,
            "claimIds": list(self.claim_ids),
            "topicKey": self.topic_key,
            "reason": self.reason,
            "temporalRefs": list(self.temporal_refs),
            "adjudication": "human_review_required",
        }


@dataclass(frozen=True, slots=True)
class ContradictionGroupOverflow:
    """A topic group whose candidate pairs were not emitted because a bound was reached."""

    group_id: str
    topic_key: str
    temporal_refs: tuple[str, ...]
    claim_count: int
    candidate_pairs: int
    cause: Literal["group", "compile"]

    def review_reason(self) -> str:
        code = (
            "CONTRADICTION_GROUP_TOO_LARGE"
            if self.cause == "group"
            else "CONTRADICTION_PAIR_BUDGET_EXCEEDED"
        )
        return f"{code}:{self.group_id}:claims={self.claim_count}:pairs={self.candidate_pairs}"


@dataclass(frozen=True, slots=True)
class SemanticCompilation:
    domain: str
    object_types: tuple[str, ...]
    languages: tuple[tuple[str, int], ...]
    temporal_structure: str
    claims: tuple[SemanticClaim, ...]
    entities: tuple[SemanticEntity, ...]
    relations: tuple[SemanticRelation, ...]
    contradictions: tuple[ContradictionCandidate, ...]
    retrieval_profile: dict[str, object]
    contradiction_overflow: tuple[ContradictionGroupOverflow, ...] = ()
    # Coverage notes for the supply-chain edges (unresolved publisher, bound hit). Informational:
    # nothing here is a review reason, because a person cannot resolve it and the consumer blocks
    # activation on any reason it does not know. Empty when there is nothing to report.
    supply_coverage: dict[str, object] = field(default_factory=dict)

    def profile_record(self) -> dict[str, object]:
        record: dict[str, object] = {
            "schemaVersion": "tavonel.semantic_profile.v1",
            "domain": self.domain,
            "objectTypes": list(self.object_types),
            "languages": dict(self.languages),
            "temporalStructure": self.temporal_structure,
            "claimCount": len(self.claims),
            "entityCount": len(self.entities),
            "relationCount": len(self.relations),
            "contradictionCandidateCount": len(self.contradictions),
            "retrieval": self.retrieval_profile,
        }
        if self.supply_coverage:
            record["supplyChain"] = self.supply_coverage
        return record


def _domain(sources: tuple[SemanticSource, ...]) -> str:
    corpus = " ".join(source.text.casefold() for source in sources)
    scores = {
        domain: sum(corpus.count(keyword.casefold()) for keyword in keywords)
        for domain, keywords in _DOMAIN_KEYWORDS.items()
    }
    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    if not ranked or ranked[0][1] == 0:
        return "mixed"
    if len(ranked) > 1 and ranked[1][1] > 0 and ranked[1][1] >= ranked[0][1] * 0.7:
        return "mixed"
    return ranked[0][0]


def _retrieval_profile(
    *,
    claims: tuple[SemanticClaim, ...],
    entities: tuple[SemanticEntity, ...],
    languages: Counter[str],
) -> dict[str, object]:
    multilingual = (
        len([language for language, count in languages.items() if count and language != "und"]) > 1
    )
    graph_density = len(entities) / max(1, len(claims))
    lexical = 0.40 if multilingual else 0.35
    graph = 0.20 if graph_density >= 0.5 else 0.15
    authority = 0.10
    vector = round(1.0 - lexical - graph - authority, 2)
    return {
        "schemaVersion": "tavonel.adaptive_hybrid_profile.v1",
        "weights": {
            "vector": vector,
            "lexical": lexical,
            "graph": graph,
            "authority": authority,
        },
        "vectorMaterialization": "external_embedding_provider_required",
        "materializedSignals": ["multilingual_lexical", "entity_graph", "authority_prior"],
        "tokenization": "unicode-script-aware-v1",
        "candidateK": 40 if multilingual else 30,
        "topK": 8,
    }


def _candidate_pair_count(group: list[SemanticClaim]) -> int:
    """The pairs the pairwise loop would flag, counted in O(n) instead of enumerated.

    A pair is quiet when both claims share a polarity and their numbers do not disagree (one
    side has none, or both have the same values); every other pair is a candidate.
    """

    quiet = 0
    for polarity in ("positive", "negative"):
        same = [claim for claim in group if claim.polarity == polarity]
        valued = Counter(claim.numeric_values for claim in same if claim.numeric_values)
        empty = len(same) - sum(valued.values())
        quiet += empty * (empty - 1) // 2 + empty * (len(same) - empty)
        quiet += sum(count * (count - 1) // 2 for count in valued.values())
    return len(group) * (len(group) - 1) // 2 - quiet


def company_boundaries(publishers: Mapping[str, Publisher | None]) -> dict[str, str]:
    """The company each source speaks as, as a contradiction group key.

    A source whose publisher was not established maps to the empty string: nothing in its
    text says which organization it is about, so its claims keep grouping together exactly
    as they did before this boundary existed. Two established, different companies are the
    case this function exists for: "the Company's revenue was ..." reads the same for both,
    and pairing the two is a false contradiction. Spellings that differ ("Globex Corp" vs
    "Globex Corporation") stay separate keys; folding them is the entity resolver's job and
    a false merge of two companies would be worse than a missed pair.
    """

    return {
        source_id: f"company:{_normalized_space(publisher.form).casefold()}"
        if publisher is not None
        else ""
        for source_id, publisher in publishers.items()
    }


def contradiction_candidates(
    claims: tuple[SemanticClaim, ...],
    *,
    companies: Mapping[str, str] | None = None,
) -> tuple[tuple[ContradictionCandidate, ...], tuple[ContradictionGroupOverflow, ...]]:
    """Pair claims on one topic and time that disagree, sorted by contradiction ID.

    Also returns the groups past a bound (sorted by group ID), whose pairs are not emitted.
    Groups are admitted smallest first, so the compile bound keeps the most specific
    disagreements. Shared by `compile_semantics` and `corpus_reduce`, which recomputes both
    over the union of part claims so that nothing across a part seam is lost.

    `companies` is `company_boundaries(publishers)` and becomes part of the group key, so a
    group never mixes two companies' documents. Without it, the grouping is the pre-boundary
    one (topic and time only).
    """

    grouped: defaultdict[tuple[str, str, tuple[str, ...]], list[SemanticClaim]] = defaultdict(list)
    for claim in claims:
        if claim.topic_key and claim.topic_key not in _NON_CONTRADICTION_TOPICS:
            company = companies.get(claim.source_id, "") if companies is not None else ""
            grouped[(company, claim.topic_key, claim.temporal_refs)].append(claim)
    sized = sorted(
        ((_candidate_pair_count(group), key, group) for key, group in grouped.items()),
        key=lambda row: (row[0], row[1]),
    )
    remaining = MAX_CONTRADICTION_PAIRS_PER_COMPILE
    overflow: list[ContradictionGroupOverflow] = []
    contradiction_rows: dict[str, ContradictionCandidate] = {}
    for pairs, (company, topic_key, temporal_refs), group in sized:
        if pairs == 0:
            continue
        cause: Literal["group", "compile"] | None = None
        if pairs > MAX_CONTRADICTION_PAIRS_PER_GROUP:
            cause = "group"
        elif pairs > remaining:
            cause = "compile"
        if cause is not None:
            overflow.append(
                ContradictionGroupOverflow(
                    group_id=_stable_id(
                        "contradiction_group",
                        *(
                            (company, topic_key, *temporal_refs)
                            if company
                            else (topic_key, *temporal_refs)
                        ),
                    ),
                    topic_key=topic_key,
                    temporal_refs=temporal_refs,
                    claim_count=len(group),
                    candidate_pairs=pairs,
                    cause=cause,
                )
            )
            continue
        remaining -= pairs
        for left_index, left in enumerate(group):
            for right in group[left_index + 1 :]:
                reason: Literal["numeric_disagreement", "polarity_disagreement"] | None = None
                if (
                    left.numeric_values
                    and right.numeric_values
                    and left.numeric_values != right.numeric_values
                ):
                    reason = "numeric_disagreement"
                elif left.polarity != right.polarity:
                    reason = "polarity_disagreement"
                if reason is None:
                    continue
                claim_ids = (
                    min(left.claim_id, right.claim_id),
                    max(left.claim_id, right.claim_id),
                )
                contradiction_id = _stable_id("contradiction", *claim_ids, reason)
                contradiction_rows[contradiction_id] = ContradictionCandidate(
                    contradiction_id=contradiction_id,
                    claim_ids=claim_ids,
                    topic_key=topic_key,
                    reason=reason,
                    temporal_refs=temporal_refs,
                )
    return (
        tuple(contradiction_rows[key] for key in sorted(contradiction_rows)),
        tuple(sorted(overflow, key=lambda item: item.group_id)),
    )


def _supply_relations(
    pending: list[_Pending],
    publishers: dict[str, Publisher | None],
    resolver: EntityResolver | None,
    unresolved: Counter[str],
) -> tuple[tuple[SemanticRelation, ...], dict[str, object]]:
    """`supplies` / `purchases_from` edges in claim order, within the per-page/source bounds.

    Past a bound the later edges are not emitted and the coverage record says where and how
    many, so nothing is dropped silently. Every edge names the claim it was read in and its
    evidence.
    """
    relations: list[SemanticRelation] = []
    kept_on_page: Counter[tuple[str, int | None]] = Counter()
    kept_in_source: Counter[str] = Counter()
    dropped_on_page: Counter[tuple[str, int | None]] = Counter()
    dropped_in_source: Counter[str] = Counter()
    for waiting in pending:
        publisher = publishers[waiting.source.source_id]
        if not waiting.hits or publisher is None or resolver is None:
            continue
        subject = resolver.canonical(publisher.form)
        if subject is None:
            continue
        subject_id = _stable_id("entity", subject.casefold())
        claim_id = str(waiting.row["claim_id"])
        found: dict[str, SemanticRelation] = {}
        for hit in waiting.hits:
            for named in hit.items:
                counterparty = resolver.canonical(named.form)
                if counterparty is None:
                    continue
                object_id = _stable_id("entity", counterparty.casefold())
                if object_id == subject_id:
                    continue
                relation_id = _stable_id("relation", claim_id, hit.predicate, subject_id, object_id)
                found.setdefault(
                    relation_id,
                    SemanticRelation(
                        relation_id=relation_id,
                        subject_id=subject_id,
                        predicate=hit.predicate,
                        object_id=object_id,
                        evidence_id=str(waiting.row["evidence_id"]),
                        claim_id=claim_id,
                        rule=hit.rule,
                        publisher_evidence_id=publisher.evidence_id,
                    ),
                )
        source_id = waiting.source.source_id
        page_key = (source_id, waiting.source.page_number1)
        for relation_id in sorted(found):
            if page_key[1] is not None and kept_on_page[page_key] >= MAX_SUPPLY_RELATIONS_PER_PAGE:
                dropped_on_page[page_key] += 1
            elif kept_in_source[source_id] >= MAX_SUPPLY_RELATIONS_PER_SOURCE:
                dropped_in_source[source_id] += 1
            else:
                kept_on_page[page_key] += 1
                kept_in_source[source_id] += 1
                relations.append(found[relation_id])
    coverage: dict[str, object] = {}
    if unresolved:
        coverage["publisherUnresolved"] = [
            {"sourceId": source_id, "sentences": count}
            for source_id, count in sorted(unresolved.items())
        ]
    capped = [
        {
            "scope": "page",
            "id": f"{source_id}#{page}",
            "kept": kept_on_page[(source_id, page)],
            "dropped": count,
        }
        for (source_id, page), count in dropped_on_page.items()
    ]
    capped.extend(
        {"scope": "source", "id": source_id, "kept": kept_in_source[source_id], "dropped": count}
        for source_id, count in dropped_in_source.items()
    )
    if capped:
        coverage["capExceeded"] = sorted(capped, key=lambda row: (row["scope"], str(row["id"])))
    return tuple(relations), coverage


@dataclass(slots=True)
class _Pending:
    """A claim whose entities wait for the corpus-wide entity resolution."""

    row: dict[str, object]
    source: SemanticSource
    generic: tuple[tuple[str, str], ...]
    hits: tuple[SupplyHit, ...]


def _supply_hits(sentence: str) -> tuple[SupplyHit, ...]:
    """Supply statements are read only from asserted, positive sentences (nothing hedged)."""
    if _polarity(sentence) != "positive" or _modality(sentence) != "asserted":
        return ()
    return extract_supply_hits(sentence)


def compile_semantics(sources: tuple[SemanticSource, ...]) -> SemanticCompilation:
    texts_by_source: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
    for source in sources:
        texts_by_source[source.source_id].append((source.evidence_id, source.text))
    publishers = {source_id: resolve_publisher(rows) for source_id, rows in texts_by_source.items()}
    pending: list[_Pending] = []
    unresolved: Counter[str] = Counter()
    languages: Counter[str] = Counter()
    for source in sources:
        tier, authority_score = authority_tier(source.authority)
        for index, sentence in enumerate(_sentences(source.text)):
            if not _is_semantic_claim_candidate(sentence):
                continue
            language = detect_language(sentence)
            languages[language] += 1
            claim_id = _stable_id("claim", source.logical_id, str(index), sentence.casefold())
            hits = _supply_hits(sentence)
            if hits and publishers[source.source_id] is None:
                # The sentence stays a claim; no edge is guessed without a publisher.
                unresolved[source.source_id] += 1
                hits = ()
            pending.append(
                _Pending(
                    row={
                        "claim_id": claim_id,
                        "logical_id": source.logical_id,
                        "source_id": source.source_id,
                        "source_version_id": source.source_version_id,
                        "evidence_id": source.evidence_id,
                        "text": sentence,
                        "language": language,
                        "polarity": _polarity(sentence),
                        "modality": _modality(sentence),
                        "authority": source.authority,
                        "authority_tier": tier,
                        "authority_score": authority_score,
                        "temporal_refs": _temporal_refs(sentence),
                        "numeric_values": tuple(
                            match.group(0).strip() for match in _NUMBER.finditer(sentence)
                        ),
                        "topic_key": _topic_key(sentence),
                        "retrieval_terms": tuple(
                            dict.fromkeys(
                                token for token in _tokens(sentence) if token not in _STOPWORDS
                            )
                        ),
                    },
                    source=source,
                    generic=_entity_candidates(sentence),
                    hits=hits,
                )
            )

    declarations = [
        (publisher.form, publisher.aliases) for publisher in publishers.values() if publisher
    ]
    declarations.extend(
        (named.form, named.aliases)
        for waiting in pending
        for hit in waiting.hits
        for named in hit.items
    )
    resolver = EntityResolver(declarations) if declarations else None

    entity_mentions: defaultdict[str, list[tuple[str, str, str]]] = defaultdict(list)
    claim_rows: list[dict[str, object]] = []
    for item in pending:
        claim_id = str(item.row["claim_id"])
        named: dict[str, tuple[str, str]] = {}
        spellings = tuple(spelling.casefold() for hit in item.hits for spelling in hit.spellings())
        for label, entity_type in item.generic:
            if any(label.casefold() in spelling for spelling in spellings):
                continue  # the counterparty mention already carries it
            canonical = resolver.canonical(label) if resolver else None
            name = canonical or label
            named.setdefault(
                _stable_id("entity", name.casefold()),
                (name, "organization" if canonical else entity_type),
            )
        publisher = publishers[item.source.source_id]
        if item.hits and publisher and resolver:
            for member in (
                resolver.canonical(publisher.form),
                *(resolver.canonical(entity.form) for hit in item.hits for entity in hit.items),
            ):
                if member:
                    named.setdefault(
                        _stable_id("entity", member.casefold()), (member, "organization")
                    )
        entity_ids = tuple(
            sorted(named, key=lambda entity_id: (named[entity_id][0].casefold(), entity_id))
        )
        for entity_id in entity_ids:
            name, entity_type = named[entity_id]
            entity_mentions[entity_id].append((name, entity_type, claim_id))
        claim_rows.append({**item.row, "entity_ids": entity_ids})
    claims = tuple(SemanticClaim(**row) for row in claim_rows)  # type: ignore[arg-type]
    claim_by_id = {claim.claim_id: claim for claim in claims}
    semantic_entities = tuple(
        SemanticEntity(
            entity_id=entity_id,
            canonical_name=mentions[0][0],
            entity_type=mentions[0][1],
            claim_ids=tuple(dict.fromkeys(item[2] for item in mentions)),
            evidence_ids=tuple(
                dict.fromkeys(claim_by_id[item[2]].evidence_id for item in mentions)
            ),
        )
        for entity_id, mentions in sorted(entity_mentions.items())
    )
    mention_relations = tuple(
        SemanticRelation(
            relation_id=_stable_id("relation", claim.claim_id, "mentions", entity_id),
            subject_id=claim.claim_id,
            predicate="mentions",
            object_id=entity_id,
            evidence_id=claim.evidence_id,
        )
        for claim in claims
        for entity_id in claim.entity_ids
    )
    supply_relations, supply_coverage = _supply_relations(pending, publishers, resolver, unresolved)
    relations = (*mention_relations, *supply_relations)
    domain = _domain(sources)
    contradictions, contradiction_overflow = contradiction_candidates(
        claims, companies=company_boundaries(publishers)
    )
    return SemanticCompilation(
        domain=domain,
        object_types=_DOMAIN_OBJECT_TYPES[domain],
        languages=tuple(sorted(languages.items())),
        temporal_structure=(
            "explicit" if any(claim.temporal_refs for claim in claims) else "undated"
        ),
        claims=claims,
        entities=semantic_entities,
        relations=relations,
        contradictions=contradictions,
        retrieval_profile=_retrieval_profile(
            claims=claims,
            entities=semantic_entities,
            languages=languages,
        ),
        contradiction_overflow=contradiction_overflow,
        supply_coverage=supply_coverage,
    )


__all__ = [
    "MAX_CONTRADICTION_PAIRS_PER_COMPILE",
    "MAX_CONTRADICTION_PAIRS_PER_GROUP",
    "ContradictionCandidate",
    "ContradictionGroupOverflow",
    "SemanticClaim",
    "SemanticCompilation",
    "SemanticEntity",
    "SemanticRelation",
    "SemanticSource",
    "authority_tier",
    "company_boundaries",
    "compile_semantics",
    "contradiction_candidates",
    "detect_language",
    "semantic_tokens",
]
