"""Deterministic supply-chain and customer relations between named organizations.

`semantics.py` only ever linked a claim to an entity it mentions. This module adds the first
entity-to-entity edges, under two closed predicates and one narrow rule family: a sentence
the *document's own publisher* writes in the first person.

    supplies        subject = supplier, object = customer.   "We sell to / our customers include X"
    purchases_from  subject = buyer,    object = supplier.   "We rely on / purchase from X"

Interpretation rules (IMPLEMENTED_NOT_PROVEN; no threshold here is calibrated):

* The subject is always the document publisher, resolved from the document's own text (a
  definition such as `NVIDIA Corporation ("NVIDIA", "we", "our")`, or a cover-page registrant
  name). A document whose publisher cannot be established yields no edge: the sentence stays a
  claim and the miss is counted in the profile (`supplyChain`), never guessed.
* The counterparty must be a proper noun the sentence names. A common noun ("suppliers",
  "customers", "our largest customer") never becomes an edge, and neither does a negated,
  hedged or reported sentence (the caller filters polarity and modality).
* A bare list after "such as" counts only behind a role noun (foundries, suppliers, customers,
  ...), so "technologies such as CoWoS" is not a supplier.
* A business segment or market (Gaming, Data Center, Automotive, Cloud) is not an organization:
  "We depend on Gaming for revenue" is not a purchase. A name that merely contains a segment
  word (Google Cloud) is still a name.
* The edge is exactly what the sentence says, in the publisher's direction. The inverse is never
  derived: nothing here is inferred.

No network, no model, no clock: the same text gives the same edges.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

SupplyPredicate = Literal["supplies", "purchases_from"]
SUPPLY_PREDICATES: tuple[SupplyPredicate, ...] = ("supplies", "purchases_from")
SUPPLY_AUTHORITY = "source_explicit"

# Output bounds. Measured on the NVIDIA manufacturing fixture (8 supply edges): the compile grew
# by 6.1 KB of package and 8.4 KB of response per edge, an upper bound because it also carries
# the new entities and claim mentions (docs/evidence/supply-chain-relation-budget-2026-12-10.md).
# At the bounds one document adds at most 64 x 8.4 KB = 538 KB, against OUTPUT_BUDGET_BYTES of
# 192 MiB; an output that exceeds the budget anyway is refused by name by CoreOutputTooLargeError,
# never truncated. Both bounds are per document, so a corpus reduced from parts keeps the same
# set. Past a bound the later edges are not emitted and the profile (`supplyChain`) names the
# scope and the counts; the claims and entities they came from stay. IMPLEMENTED_NOT_PROVEN,
# uncalibrated.
MAX_SUPPLY_RELATIONS_PER_PAGE = 8
MAX_SUPPLY_RELATIONS_PER_SOURCE = 64

_LEGAL_FORMS = frozenset(
    {
        "inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited",
        "llc", "plc", "gmbh", "ag", "sa", "nv", "bv", "lp", "llp",
    }
)  # fmt: skip
_ABBREVIATIONS = frozenset({"inc", "corp", "co", "ltd", "llc", "s.a", "n.v", "l.p", "bros"})
_NOT_ORGANIZATIONS = frozenset(
    {
        # generic industry nouns and acronyms that follow the same cues as company names
        "oem", "odm", "osat", "ems", "idm", "asic", "gpu", "cpu", "dram", "nand", "hbm", "pcb",
        "ic", "soc", "ai", "ip", "api", "cowos",
        # places
        "taiwan", "china", "korea", "japan", "asia", "europe", "america", "singapore", "india",
        "israel", "vietnam", "malaysia", "mexico", "germany", "usa", "us", "u.s", "united",
        # legal and accounting references that follow "rely on" / "depend on"
        "section", "item", "note", "article", "rule", "regulation", "act", "code", "gaap",
        "ifrs", "sec", "congress", "law", "laws", "exhibit", "part", "table", "figure",
    }
)  # fmt: skip
# Business segments and markets as filings name them ("our Gaming segment", "Data Center
# revenue"). A run made only of these words is a market, never a counterparty, so "We depend on
# Gaming for revenue" is not a purchase. A run with any other word survives (Google Cloud,
# Samsung Electronics), because `_read_name` rejects only an all-segment run. Deliberately absent:
# words that are themselves company names in this domain.
_BUSINESS_SEGMENTS = frozenset(
    {
        "gaming", "cloud", "automotive", "mobile", "graphics", "compute", "networking",
        "datacenter", "data", "center", "consumer", "enterprise", "software", "hardware",
        "services", "service", "professional", "visualization", "workstation", "embedded",
        "iot", "robotics", "healthcare", "financial", "retail", "energy", "media",
        "entertainment", "education",
    }
)  # fmt: skip
_CAPITAL_STOPWORDS = frozenset(
    {
        "we", "our", "the", "this", "these", "those", "such", "their", "its", "it", "in", "on",
        "as", "at", "for", "if", "and", "or", "but", "many", "some", "other", "certain", "any",
        "all", "each", "both", "also", "then", "additionally", "however",
    }
)  # fmt: skip
_LOWER_LINKS = frozenset({"of", "de", "du", "la", "van", "von", "der"})

_TOKEN = re.compile("[\u201c\u201d\"()]|[,;]|&|[A-Za-z0-9][A-Za-z0-9\u2019'./\\-]*")
_QUOTES = frozenset({"“", "”", '"'})

# Role nouns that license a "such as" list. Supplier side and customer side are separate sets.
_ROLE_BUY = (
    r"(?:foundr(?:y|ies)|subcontractors?|(?:contract\s+)?manufacturers?|suppliers?|vendors?|"
    r"providers?|distributors?|partners?|contractors?|assemblers?|makers?|integrators?|parties|"
    r"fabs?|odms?|osats?)"
)
_ROLE_SELL = (
    r"(?:customers?|clients?|distributors?|resellers?|partners?|oems?|odms?|integrators?|"
    r"licensees?|retailers?)"
)
_SUCH_AS = r"(?:such\s+as|including|namely|e\.g\.,?)"
_CLAUSE_END = re.compile(
    r";|\s(?:to|in order to|so that|because|while|whereas|but|although|which|that|who)\s+[a-z]"
)
_SELL_CLAUSE_END = re.compile(
    r";|\s(?:in order to|so that|because|while|whereas|but|although|which|that|who)\s+[a-z]"
)
_SUBJECT = re.compile(
    r"^(?:[^,.;]{0,40},\s+)?(?:we|the\s+company)\b(?P<rest>.*)$", re.IGNORECASE | re.DOTALL
)
_CUSTOMER_SUBJECT = re.compile(
    r"^(?:our|its|the\s+company[\u2019']s)\b[^.;]{0,80}?\b(?:customers?|clients?|distributors?|"
    r"resellers?|channel\s+partners?)\b[^.;]{0,40}?\b(?:include|includes|included|including|"
    r"such\s+as|namely)\b(?P<tail>.*)$",
    re.IGNORECASE | re.DOTALL,
)
_BUY_VERB = re.compile(
    r"\b(?P<verb>utili[sz](?:e|es|ed)|use|uses|used|outsourc(?:e|es|ed)|purchas(?:e|es|ed)|"
    r"sourc(?:e|es|ed)|procur(?:e|es|ed)|buy|buys|bought|"
    r"rel(?:y|ies|ied)\s+(?:on|upon)|depend(?:s|ed)?\s+(?:on|upon)|contract(?:s|ed)?\s+with)\b",
    re.IGNORECASE,
)
_SELL_VERB = re.compile(
    r"\b(?:sell|sells|sold|suppl(?:y|ies|ied)|ship|ships|shipped|deliver(?:s|ed)?|"
    r"provid(?:e|es|ed)|licen[sc](?:e|es|ed)|distribut(?:e|es|ed))\b",
    re.IGNORECASE,
)
_DIRECT_OBJECT_VERB = re.compile(r"(?:rel(?:y|ies|ied)|depend(?:s|ed)?|contract)", re.IGNORECASE)
# "from <Name>" names a supplier only behind these verbs: "use/obtain data from Bloomberg" and
# "obtain approval from the FDA" are not purchases.
_FROM_VERB = re.compile(r"(?:purchas|sourc|procur|buy|bought|outsourc)", re.IGNORECASE)
_FOR_OR_ROLE = re.compile(rf"\bfor\b|\b{_ROLE_BUY}\b", re.IGNORECASE)
_ALIAS_PHRASE = (("also", "known", "as"), ("also", "referred", "to", "as"))
_FIRST_PERSON = frozenset({"we", "us", "our"})
_GENERIC_ALIASES = frozenset({"company", "corporation", "registrant", "group", "inc", "ltd"})
_REGISTRANT = re.compile(r"exact\s+name\s+of\s+(?:the\s+)?registrant", re.IGNORECASE)


def _bare(token: str) -> str:
    """A token without a trailing sentence dot unless the dot belongs to an abbreviation."""
    stripped = token.rstrip(".")
    if stripped != token and stripped.casefold() in _ABBREVIATIONS:
        return token
    return stripped


def _is_legal(token: str) -> bool:
    return token.casefold().replace(".", "").replace(",", "") in _LEGAL_FORMS


def _is_name_token(token: str) -> bool:
    bare = _bare(token)
    return (
        len(bare) >= 2
        and bare[0].isupper()
        and any(character.isalpha() for character in bare)
        and bare.casefold() not in _CAPITAL_STOPWORDS
    )


def name_tokens(form: str) -> tuple[str, ...]:
    """The casefolded words of an organization name, commas and bare dots removed."""
    return tuple(
        _bare(token).casefold().strip(".")
        for token in _TOKEN.findall(form)
        if token not in {",", ";", "(", ")", "&", *_QUOTES}
    )


def normalized_name(form: str) -> tuple[str, ...]:
    """`name_tokens` without trailing legal-form words (Inc., Ltd., Co., ...)."""
    words = list(name_tokens(form))
    while len(words) > 1 and words[-1].replace(".", "") in _LEGAL_FORMS:
        words.pop()
    return tuple(words)


def _initial_variants(form: str) -> frozenset[str]:
    """Initials of the name with 0..n trailing legal-form words dropped (TSMC, TSM, TSMCL)."""
    words = list(name_tokens(form))
    variants = {"".join(word[0] for word in words).upper()} if words else set()
    while len(words) > 1 and words[-1].replace(".", "") in _LEGAL_FORMS:
        words.pop()
        variants.add("".join(word[0] for word in words).upper())
    return frozenset(variants)


def _is_acronym(form: str) -> bool:
    bare = form.strip()
    return 2 <= len(bare) <= 8 and bare.isalnum() and bare.isupper()


def alias_like(long_form: str, short_form: str) -> bool:
    """Whether `short_form` can be the same organization as `long_form` by form alone.

    Equal after dropping legal forms, a whole-word prefix, or the acronym of its initials.
    """
    long_words, short_words = normalized_name(long_form), normalized_name(short_form)
    if not long_words or not short_words:
        return False
    if long_words[: len(short_words)] == short_words:
        return True
    return _is_acronym(short_form) and short_form.upper() in _initial_variants(long_form)


def _join(tokens: Iterable[str]) -> str:
    return " ".join(tokens).replace(" ,", ",")


def _not_an_organization(word: str) -> bool:
    """An industry acronym (also as a plural: OEMs), a place or a business segment (Gaming, Data
    Center): never a counterparty alone."""
    folded = word.casefold().rstrip(".")
    excluded = _NOT_ORGANIZATIONS | _BUSINESS_SEGMENTS
    return folded in excluded or (folded.endswith("s") and folded[:-1] in excluded)


def _read_name(tokens: list[str], start: int) -> tuple[str, int] | None:
    """A proper-noun phrase starting at `start`, and the index after it."""
    run: list[str] = []
    index = start
    while index < len(tokens):
        word = tokens[index]
        following = tokens[index + 1] if index + 1 < len(tokens) else ""
        if _is_name_token(word):
            run.append(_bare(word))
        elif run and (
            (word == "&" and _is_name_token(following))
            or (word.casefold() in _LOWER_LINKS and _is_name_token(following))
            or (word == "," and _is_legal(following))
        ):
            run.append(word)
        else:
            break
        index += 1
    while run and run[-1] == ",":
        run.pop()
    if not run or all(_not_an_organization(word) for word in run):
        return None
    return _join(run), index


@dataclass(frozen=True, slots=True)
class NameItem:
    """One named organization in a sentence, with the aliases the sentence itself declares."""

    form: str
    aliases: tuple[str, ...] = ()

    def spellings(self) -> tuple[str, ...]:
        return (self.form, *self.aliases)


def _skip_quotes(tokens: list[str], index: int) -> int:
    while index < len(tokens) and tokens[index] in _QUOTES:
        index += 1
    return index


def _alias_in_parentheses(tokens: list[str], index: int) -> tuple[str | None, int] | None:
    """`( "Foxconn" )` after a name: its alias, and the index after the closing parenthesis."""
    if index >= len(tokens) or tokens[index] != "(":
        return None
    try:
        close = tokens.index(")", index)
    except ValueError:
        return None
    inner = _skip_quotes(tokens, index + 1)
    name = _read_name(tokens[:close], inner)
    return (name[0] if name else None), close + 1


def _match_words(tokens: list[str], index: int, words: tuple[str, ...]) -> int | None:
    window = [token.casefold() for token in tokens[index : index + len(words)]]
    return index + len(words) if tuple(window) == words else None


def _read_items(tokens: list[str], start: int) -> list[NameItem]:
    """A comma/and/or list of named organizations, with declared aliases folded into an item."""
    items: list[NameItem] = []
    index = start
    while True:
        read = _read_name(tokens, index)
        if read is None:
            break
        form, index = read
        aliases: list[str] = []
        while True:
            parenthetical = _alias_in_parentheses(tokens, index)
            if parenthetical is not None:
                if parenthetical[0]:
                    aliases.append(parenthetical[0])
                index = parenthetical[1]
                continue
            comma = index + 1 if index < len(tokens) and tokens[index] == "," else index
            declared = next(
                (end for words in _ALIAS_PHRASE if (end := _match_words(tokens, comma, words))),
                None,
            )
            alias_read = _read_name(tokens, declared) if declared is not None else None
            if declared is not None and alias_read is not None:
                aliases.append(alias_read[0])
                index = alias_read[1]
                continue
            or_end = _match_words(tokens, comma, ("or",))
            alias_read = _read_name(tokens, or_end) if or_end is not None else None
            if alias_read is not None and alias_like(form, alias_read[0]):
                aliases.append(alias_read[0])
                index = alias_read[1]
                continue
            break
        items.append(NameItem(form, tuple(dict.fromkeys(aliases))))
        separator = index + 1 if index < len(tokens) and tokens[index] == "," else index
        for word in ("and", "or"):
            joined = _match_words(tokens, separator, (word,))
            if joined is not None:
                separator = joined
                break
        if separator == index:
            break
        index = separator
    return items


def _role_gated_cues(text: str, role: str) -> list[int]:
    """Offsets just after a "such as" that directly follows a role noun."""
    pattern = re.compile(rf"\b{role}\s*,?\s*{_SUCH_AS}\s*", re.IGNORECASE)
    return [match.end() for match in pattern.finditer(text)]


@dataclass(frozen=True, slots=True)
class SupplyHit:
    predicate: SupplyPredicate
    rule: str
    items: tuple[NameItem, ...]

    def spellings(self) -> tuple[str, ...]:
        return tuple(spelling for item in self.items for spelling in item.spellings())


def _items_after(text: str, offsets: Iterable[int]) -> tuple[NameItem, ...]:
    found: dict[str, NameItem] = {}
    for offset in sorted(set(offsets)):
        for item in _read_items(_TOKEN.findall(text[offset:]), 0):
            found.setdefault(item.form.casefold(), item)
    return tuple(found.values())


def _clause(text: str) -> str:
    cut = _CLAUSE_END.search(text)
    return text[: cut.start()] if cut else text


def extract_supply_hits(sentence: str) -> tuple[SupplyHit, ...]:
    """The explicit first-person supply/customer statements in one sentence.

    The caller has already discarded questions, negated, hedged and reported sentences.
    """
    hits: list[SupplyHit] = []
    subject = _SUBJECT.match(sentence)
    if subject is not None:
        rest = subject.group("rest")
        buy = _BUY_VERB.search(rest)
        if buy is not None:
            tail = _clause(rest[buy.end() :])
            verb = buy.group("verb")
            offsets = _role_gated_cues(tail, _ROLE_BUY)
            # "rely on Section 232" is not a supplier: a direct object needs a "for ..." or a
            # supplier role noun in the clause.
            if _DIRECT_OBJECT_VERB.match(verb) and _FOR_OR_ROLE.search(tail):
                offsets.append(0)
            if _FROM_VERB.match(verb):
                offsets.extend(match.end() for match in re.finditer(r"\bfrom\s+", tail))
                if "outsourc" in verb.casefold():
                    offsets.extend(match.end() for match in re.finditer(r"\bto\s+(?=[A-Z])", tail))
            items = _items_after(tail, offsets)
            if items:
                hits.append(SupplyHit("purchases_from", "buyer_voice_first_person", items))
        sell = _SELL_VERB.search(rest)
        if sell is not None:
            tail = _clause_for_sell(rest[sell.end() :])
            offsets = _role_gated_cues(tail, _ROLE_SELL)
            offsets.extend(match.end() for match in re.finditer(r"\bto\s+(?=[A-Z])", tail))
            items = _items_after(tail, offsets)
            if items:
                hits.append(SupplyHit("supplies", "supplier_voice_first_person", items))
    customers = _CUSTOMER_SUBJECT.match(sentence)
    if customers is not None:
        items = _items_after(_clause(customers.group("tail")), [0])
        if items:
            hits.append(SupplyHit("supplies", "customer_list_first_person", items))
    merged: dict[tuple[str, str], SupplyHit] = {}
    for hit in hits:
        merged.setdefault((hit.predicate, hit.rule), hit)
    return tuple(merged.values())


def _clause_for_sell(text: str) -> str:
    """Like `_clause`, but " to <Name>" is the cue here, not the end of the clause."""
    cut = _SELL_CLAUSE_END.search(text)
    return text[: cut.start()] if cut else text


@dataclass(frozen=True, slots=True)
class Publisher:
    form: str
    aliases: tuple[str, ...]
    evidence_id: str

    def spellings(self) -> tuple[str, ...]:
        return (self.form, *self.aliases)


def _skip_subsidiaries(tokens: list[str], index: int) -> int | None:
    words = [token.casefold() for token in tokens[index : index + 5]]
    for shape in (
        ("and", "its", "subsidiaries"),
        ("and", "its", "consolidated", "subsidiaries"),
        ("and", "its", "wholly-owned", "subsidiaries"),
    ):
        if tuple(words[: len(shape)]) == shape:
            return index + len(shape)
    return None


def _definition_candidates(sentence: str) -> list[tuple[str, tuple[str, ...]]]:
    """`Name ("Alias", "we", "our")` -- a name defined in the first person."""
    if "(" not in sentence:
        return []
    tokens = _TOKEN.findall(sentence)
    found: list[tuple[str, tuple[str, ...]]] = []
    for start in range(len(tokens)):
        read = _read_name(tokens, start)
        if read is None:
            continue
        opening = read[1]
        # "X and its (consolidated) subsidiaries (\u201cwe\u201d)"
        subsidiaries = _skip_subsidiaries(tokens, opening)
        if subsidiaries is not None:
            opening = subsidiaries
        if opening >= len(tokens) or tokens[opening] != "(":
            continue
        try:
            close = tokens.index(")", opening)
        except ValueError:
            continue
        inner = tokens[opening + 1 : close]
        lowered = [token.casefold() for token in inner]
        quoted_company = any(
            token.casefold() == "company" and index > 0 and inner[index - 1] in _QUOTES
            for index, token in enumerate(inner)
        )
        if not (_FIRST_PERSON & set(lowered) or quoted_company):
            continue
        aliases: list[str] = []
        position = 0
        while position < len(inner):
            name = _read_name(inner, position)
            if name is None:
                position += 1
                continue
            if name[0].casefold() not in _GENERIC_ALIASES:
                aliases.append(name[0])
            position = name[1]
        found.append((read[0], tuple(dict.fromkeys(aliases))))
        break
    return found


def resolve_publisher(units: Iterable[tuple[str, str]]) -> Publisher | None:
    """The one organization this document speaks as, or None when it is not established.

    `units` are (evidence_id, text) in document order. Candidates are a first-person definition
    in a sentence, or the registrant name on a filing cover. Candidates that cannot be the same
    organization make the publisher ambiguous, which is the same as unknown.
    """
    rows = list(units)
    candidates: list[tuple[str, tuple[str, ...], str]] = []
    for index, (evidence_id, text) in enumerate(rows):
        registrant = _REGISTRANT.search(text)
        if registrant is not None:
            before = text[: registrant.start()].strip(" (\t\r\n-")
            if not before and index > 0:
                before = rows[index - 1][1].strip()
            tokens = [word for word in before.split() if word]
            if 1 <= len(tokens) <= 8 and not any(char in before for char in ".;:"):
                candidates.append((" ".join(tokens), (), evidence_id))
        for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z“\"])", text):
            for form, aliases in _definition_candidates(sentence):
                candidates.append((form, aliases, evidence_id))
    if not candidates:
        return None
    primary_form, aliases, evidence_id = candidates[0]
    for form, more, _ in candidates[1:]:
        same = any(
            alias_like(known, form) or alias_like(form, known) for known in (primary_form, *aliases)
        )
        if not same:
            return None
        aliases = tuple(dict.fromkeys((*aliases, form, *more)))
    return Publisher(primary_form, aliases, evidence_id)


class EntityResolver:
    """Folds the spellings of one organization into a single entity.

    Spellings are merged only when the text says so (a declared alias), or by form: equal once
    legal-form words are dropped, a whole-word prefix that fits exactly one organization, or an
    acronym that is the initials of exactly one. An ambiguous short form stays separate.
    Only names that already appear as a counterparty or a publisher take part, so
    "New York" is never merged into some unrelated "New York Stock Exchange".
    """

    def __init__(self, declarations: Iterable[tuple[str, tuple[str, ...]]]) -> None:
        spellings: dict[str, str] = {}
        links: list[tuple[str, str]] = []

        def remember(spelling: str) -> None:
            # A cover page prints the registrant in capitals; keep the mixed-case spelling.
            known = spellings.get(spelling.casefold())
            if known is None or (known.isupper() and not spelling.isupper()):
                spellings[spelling.casefold()] = spelling

        for form, aliases in declarations:
            remember(form)
            for alias in aliases:
                remember(alias)
                links.append((form.casefold(), alias.casefold()))
        self._parent = {key: key for key in spellings}
        self._spelling = spellings
        for left, right in links:
            self._union(left, right)
        by_normal: dict[tuple[str, ...], list[str]] = {}
        for key, spelling in sorted(spellings.items()):
            by_normal.setdefault(normalized_name(spelling), []).append(key)
        for keys in by_normal.values():
            for key in keys[1:]:
                self._union(keys[0], key)
        snapshot = {key: self._find(key) for key in self._parent}
        merges: list[tuple[str, str]] = []
        for key, spelling in sorted(spellings.items()):
            short = normalized_name(spelling)
            longer = {
                snapshot[other]
                for other, other_spelling in spellings.items()
                if len(normalized_name(other_spelling)) > len(short)
                and normalized_name(other_spelling)[: len(short)] == short
            }
            if len(longer) == 1:
                merges.append((key, next(iter(longer))))
            elif not longer and _is_acronym(spelling):
                owners = {
                    snapshot[other]
                    for other, other_spelling in spellings.items()
                    if spelling.upper() in _initial_variants(other_spelling)
                    and snapshot[other] != snapshot[key]
                }
                if len(owners) == 1:
                    merges.append((key, next(iter(owners))))
        for left, right in merges:
            self._union(left, right)
        members: dict[str, list[str]] = {}
        for key in self._parent:
            members.setdefault(self._find(key), []).append(key)
        self._canonical = {
            root: max(
                (self._spelling[key] for key in keys),
                key=lambda text: (len(name_tokens(text)), len(text), text.casefold()),
            )
            for root, keys in members.items()
        }
        self._group_of = {key: self._find(key) for key in self._parent}
        self._by_normal = {
            normalized_name(self._spelling[key]): self._group_of[key] for key in self._parent
        }

    def _find(self, key: str) -> str:
        while self._parent[key] != key:
            self._parent[key] = self._parent[self._parent[key]]
            key = self._parent[key]
        return key

    def _union(self, left: str, right: str) -> None:
        roots = sorted((self._find(left), self._find(right)))
        self._parent[roots[1]] = roots[0]

    def canonical(self, spelling: str) -> str | None:
        """The canonical name of the organization `spelling` belongs to, or None if unknown."""
        key = spelling.casefold()
        if key in self._group_of:
            return self._canonical[self._group_of[key]]
        words = normalized_name(spelling)
        if words in self._by_normal:
            return self._canonical[self._by_normal[words]]
        if len(words) >= 2:
            owners = {
                group
                for known, group in self._by_normal.items()
                if len(known) > len(words) and known[: len(words)] == words
            }
            if len(owners) == 1:
                return self._canonical[next(iter(owners))]
        if _is_acronym(spelling):
            owners = {
                self._group_of[other]
                for other in self._parent
                if spelling.upper() in _initial_variants(self._spelling[other])
            }
            if len(owners) == 1:
                return self._canonical[next(iter(owners))]
        return None
