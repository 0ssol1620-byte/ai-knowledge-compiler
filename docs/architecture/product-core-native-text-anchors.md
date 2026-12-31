# Product-Core: native text source anchors (ADR PR3)

Design: `docs/adr/ADR-native-text-source-anchors.md` in the Product repository
(`tavonel-saas-foundation`). This note records the wire contract Core now accepts and emits.
Status: `IMPLEMENTED_NOT_PROVEN`. No Product sends it yet, and nothing ran on a live fixture.

## Request (`compile_request.v2`, additive)

| | PDF route (unchanged) | Native text route |
| --- | --- | --- |
| Document | `ocrObjectKey` + `pageCount` | `textManifestObjectKey`, no `pageCount` |
| Region | `pageIndex0` + `pageNumber1`, optional `bbox1000`, optional agreeing `anchor.kind=pdf_region` | `anchor.kind` = `text_lines` / `table_rows` / `json_pointer`; no page, no box |

A document takes exactly one route. A mix is a validation error.

## Response

- `units[]` and `canonicalDocuments[].blocks[].sourceRefs[]` carry `sourceAnchor` in place of the
  page. The unit field is `sourceAnchor` because `anchor` there is already the identity string.
- `rag/chunks.jsonl`: a native chunk has no `pageNumber1` or `bbox1000`; read `evidenceRefs[]`.
- `ontology/knowledge.jsonld`: native evidence has `sourceAnchor` instead of page and box.
- Evidence ids hash the anchor. Logical ids do not, so moving lines keeps a unit's identity.
- PDF output is byte-identical to the previous release for the pinned golden corpus.

## What Core does not check

Core receives the manifest's key, not the manifest or the text. It checks anchor shape only. It does
**not** check `lineEnd <= lineCount`, `rowEnd <= recordCount`, that a pointer resolves, or that
region text matches the anchored range. The ADR asks PR3 for the first three. They need a decision:
either the request carries the manifest counts (and something else resolves pointers), or Core gets
read access to the artifact.
