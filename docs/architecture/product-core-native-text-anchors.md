# Product-Core: native text source anchors (ADR PR3)

Design: `docs/adr/ADR-native-text-source-anchors.md` in the Product repository
(`tavonel-saas-foundation`). This note records the wire contract Core now accepts and emits.
Status: `IMPLEMENTED_NOT_PROVEN`. No Product sends it yet, and nothing ran on a live fixture.

## Request (`compile_request.v2`, additive)

| | PDF route (unchanged) | Native text route |
| --- | --- | --- |
| Document | `ocrObjectKey` + `pageCount` | `textManifestObjectKey` + `lineCount` (+ `recordCount`), no `pageCount` |
| Region | `pageIndex0` + `pageNumber1`, optional `bbox1000`, optional agreeing `anchor.kind=pdf_region` | `anchor.kind` = `text_lines` / `table_rows` / `json_pointer`; no page, no box |

A document takes exactly one route. A mix is a validation error.

## Response

- `units[]` and `canonicalDocuments[].blocks[].sourceRefs[]` carry `sourceAnchor` in place of the
  page. The unit field is `sourceAnchor` because `anchor` there is already the identity string.
- `rag/chunks.jsonl`: a native chunk has no `pageNumber1` or `bbox1000`; read `evidenceRefs[]`.
- `ontology/knowledge.jsonld`: native evidence has `sourceAnchor` instead of page and box.
- Evidence ids hash the anchor. Logical ids do not, so moving lines keeps a unit's identity.
- PDF output is byte-identical to the previous release for the pinned golden corpus.

## Range checks

The request carries the counts from `text-manifest.json`, so Core needs no storage read permission.
A violation refuses the whole request.

| Field | Required | Check |
| --- | --- | --- |
| `lineCount` | every native text document | `lineEnd <= lineCount` for `text_lines` and `json_pointer` |
| `recordCount` | a document with a `table_rows` anchor | `rowEnd <= recordCount` (header record is row 1) |

Both are refused on the PDF route. `recordCount` is omitted or null where the manifest has none.

## What Core does not check

Core receives the manifest's key and two counts, not the manifest or the text. The counts are
**caller-asserted**: Core does not check them against the manifest, so the Product must copy them
from the manifest it verified. Core also does **not** check that a pointer resolves (the ADR asks
PR3 for this), that `charStart`/`charEnd` fit their lines, or that region text matches the anchored
range. Those need the text.
