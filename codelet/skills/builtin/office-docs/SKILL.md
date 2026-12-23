---
name: office-docs
description: "Read, edit, validate, and polish Word (.docx), Excel (.xlsx), and PDF (.pdf) documents reliably without regex-corrupting XML or breaking existing styles and TOC bookmarks."
---

# Office Documents SOP (.docx / .xlsx / .pdf)

## 1. Reading Documents
- **Always call `read_file` directly** on `.docx`, `.xlsx`, and `.pdf` files first. `read_file` natively extracts structured paragraphs, Markdown tables, hyperlinks, comments, and multi-sheet workbooks without writing ad-hoc unzip scripts.
- Use `offset` and `limit` to paginate long documents.

## 2. Editing Existing `.docx` Files Safely (Idempotent XML Workflow)
When editing an existing `.docx` (especially client deliverables with TOC bookmarks, custom numbering, or WPS/Word styles):

1. **Keep a clean backup first**: copy the original `.docx` to a backup path inside the workspace scratch area (e.g. `.codelet/tmp/backup.docx`), and always unpack from that clean backup so every script rerun is 100% idempotent.
2. **Inspect exact boundaries with `xml.etree.ElementTree`** (never regex `<w:t[^>]*>` which accidentally matches `<w:tab/>`!):
   - Locate exact heading paragraphs by `w14:paraId` or full paragraph text.
   - Preserve original heading paragraphs (which hold `_Toc*` bookmarks so Word's table of contents still works).
3. **Typography & Table Polish**:
   - Match the document's existing table total width (inspect `<w:tblGrid>` / `<w:gridCol w:w="..."/>`).
   - Add `<w:tblHeader/>` on the header `<w:trPr>` so multi-page tables repeat headers automatically.
   - Add `<w:cantSplit/>` on every data row `<w:trPr>` so rows never break awkwardly across pages.
   - Add `<w:keepNext/>` on headings and subheadings so no orphan heading sits alone at the bottom of a page.
   - For clickable external hyperlinks, register each unique URL in `word/_rels/document.xml.rels` with `TargetMode="External"` and reference its `rId` via `<w:hyperlink r:id="...">`.
4. **Always Validate the Output `.docx`**:
   - Verify `zipfile.ZipFile(out).testzip() is None` and zero empty directory entries.
   - Parse every `.xml` and `.rels` member with `xml.etree.ElementTree.fromstring`.
   - Confirm every `r:id` referenced in `word/document.xml` exists in `word/_rels/document.xml.rels`.
   - If LibreOffice (`soffice`) is installed, convert to PDF/images to visually check page breaks, margins, and orphan lines.

## 3. Researching External Facts & Links for Reports
- Use **`web_search`** (batching independent queries in parallel) to verify official document numbers, dates, figures, and authoritative URLs.
- Use **`web_fetch`** only on specific target URLs returned by `web_search` — never scrape search-engine HTML pages with `web_fetch` or `bash curl`.
- Never fabricate legal citations, document numbers, or URLs; mark unverified items clearly.
