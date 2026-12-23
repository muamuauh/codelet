"""FileRead tool -- UTF-8 safe text reader with native Office (.docx/.xlsx) and PDF support."""
from __future__ import annotations

from .. import workspace as _ws

import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from .base import Tool, ToolResult

MAX_FILE_SIZE = 2 * 1024 * 1024          # 2 MB for plain text files
MAX_DOC_FILE_SIZE = 20 * 1024 * 1024     # 20 MB for .docx / .xlsx / .pdf
DEFAULT_READ_LINES = 350
MAX_LINE_CHARS = 2_000
_DOC_EXTENSIONS = frozenset({".docx", ".xlsx", ".pdf"})

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_W = f"{{{_W_NS}}}"
_R = f"{{{_R_NS}}}"
_S_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_S = f"{{{_S_NS}}}"


def _read_text_utf8_first(filepath: Path) -> str:
    """Decode text as UTF-8 (stripping BOM if present) first so Chinese files on
    Windows never turn into GBK mojibake; fall back to local encoding only if
    the file contains invalid UTF-8 byte sequences."""
    raw = filepath.read_bytes()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_docx_lines(filepath: Path) -> list[str]:
    """Extract clean structured Markdown lines from a .docx using stdlib only."""
    with zipfile.ZipFile(filepath, "r") as z:
        names = set(z.namelist())
        if "word/document.xml" not in names:
            raise ValueError("missing word/document.xml")

        # Resolve external hyperlinks from document.xml.rels
        rel_urls: dict[str, str] = {}
        if "word/_rels/document.xml.rels" in names:
            try:
                rels_root = ET.fromstring(z.read("word/_rels/document.xml.rels"))
                for rel in rels_root:
                    rid = rel.attrib.get("Id", "")
                    target = rel.attrib.get("Target", "")
                    if rid and target and rel.attrib.get("TargetMode") == "External":
                        rel_urls[rid] = target
            except ET.ParseError:
                pass

        root = ET.fromstring(z.read("word/document.xml"))
        body = root.find(f"{_W}body")
        if body is None:
            return ["(empty docx body)"]

        def _para_text(p_el: ET.Element) -> str:
            chunks: list[str] = []
            for child in p_el:
                tag = child.tag
                if tag == f"{_W}hyperlink":
                    rid = child.attrib.get(f"{_R}id", "")
                    label = "".join(t.text or "" for t in child.iter(f"{_W}t")).strip()
                    url = rel_urls.get(rid, "")
                    if label and url and label != url:
                        chunks.append(f"[{label}]({url})")
                    elif url:
                        chunks.append(url)
                    elif label:
                        chunks.append(label)
                elif tag in (f"{_W}r", f"{_W}ins", f"{_W}smartTag", f"{_W}sdt"):
                    for sub in child.iter():
                        if sub.tag == f"{_W}t":
                            chunks.append(sub.text or "")
                        elif sub.tag == f"{_W}tab":
                            chunks.append("\t")
                        elif sub.tag == f"{_W}br":
                            chunks.append("\n")
            return "".join(chunks).strip()

        def _heading_prefix(p_el: ET.Element) -> str:
            ppr = p_el.find(f"{_W}pPr")
            if ppr is None:
                return ""
            pstyle = ppr.find(f"{_W}pStyle")
            if pstyle is not None:
                val = (pstyle.attrib.get(f"{_W}val") or "").lower()
                m = re.match(r"heading\s*([1-6])", val)
                if m:
                    return "#" * int(m.group(1)) + " "
            return ""

        out: list[str] = [f"[DOCX: {filepath.name}]"]
        has_ins = root.find(f".//{_W}ins") is not None
        has_del = root.find(f".//{_W}del") is not None
        has_comments = "word/comments.xml" in names
        meta_flags: list[str] = []
        if has_ins or has_del:
            meta_flags.append(f"tracked_changes(ins={has_ins}, del={has_del})")
        if has_comments:
            meta_flags.append("has_comments=True")
        if meta_flags:
            out.append(f"[meta: {', '.join(meta_flags)}]")
        out.append("")

        table_idx = 0
        for block in body:
            if block.tag == f"{_W}p":
                txt = _para_text(block)
                if txt:
                    prefix = _heading_prefix(block)
                    for sub_line in txt.splitlines():
                        out.append(f"{prefix}{sub_line}")
                        prefix = ""
            elif block.tag == f"{_W}tbl":
                table_idx += 1
                rows = block.findall(f"{_W}tr")
                out.append(f"<!-- Table {table_idx} ({len(rows)} rows) -->")
                for r_idx, tr in enumerate(rows):
                    cells: list[str] = []
                    for tc in tr.findall(f"{_W}tc"):
                        p_texts = [_para_text(p) for p in tc.findall(f"{_W}p")]
                        cell_val = " / ".join(t for t in p_texts if t)
                        cells.append(cell_val.replace("|", "\\|").replace("\n", " "))
                    out.append("| " + " | ".join(cells) + " |")
                    if r_idx == 0 and cells:
                        out.append("| " + " | ".join("---" for _ in cells) + " |")
                out.append("")

        if has_comments:
            try:
                c_root = ET.fromstring(z.read("word/comments.xml"))
                comments = c_root.findall(f"{_W}comment")
                if comments:
                    out.append("## Comments")
                    for c in comments:
                        cid = c.attrib.get(f"{_W}id", "?")
                        author = c.attrib.get(f"{_W}author", "")
                        ctext = "".join(t.text or "" for t in c.iter(f"{_W}t")).strip()
                        out.append(f"- [#{cid} {author}] {ctext}")
            except ET.ParseError:
                pass

        return out


def _col_letters_to_index(ref: str) -> int:
    letters = "".join(ch for ch in ref if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _extract_xlsx_lines(filepath: Path) -> list[str]:
    """Extract all sheets from an .xlsx workbook as Markdown tables using stdlib only."""
    with zipfile.ZipFile(filepath, "r") as z:
        names = set(z.namelist())
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{_S}si"):
                shared_strings.append("".join(t.text or "" for t in si.iter(f"{_S}t")))

        # Map sheet names -> worksheet xml paths
        rel_targets: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rels_root = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
            for rel in rels_root:
                rid = rel.attrib.get("Id", "")
                target = rel.attrib.get("Target", "").lstrip("/")
                if rid and target:
                    rel_targets[rid] = target if target.startswith("xl/") else f"xl/{target}"

        sheets: list[tuple[str, str]] = []
        if "xl/workbook.xml" in names:
            wb_root = ET.fromstring(z.read("xl/workbook.xml"))
            for sh in wb_root.findall(f".//{_S}sheet"):
                sname = sh.attrib.get("name") or "Sheet"
                rid = sh.attrib.get(f"{_R}id") or ""
                path = rel_targets.get(rid, "")
                if path and path in names:
                    sheets.append((sname, path))
        if not sheets:
            for n in sorted(names):
                if re.match(r"xl/worksheets/sheet\d+\.xml$", n):
                    sheets.append((Path(n).stem, n))

        out: list[str] = [f"[XLSX: {filepath.name} ({len(sheets)} sheet(s))]", ""]
        for sname, spath in sheets:
            sh_root = ET.fromstring(z.read(spath))
            rows_el = sh_root.findall(f".//{_S}sheetData/{_S}row")
            parsed_rows: list[list[str]] = []
            max_cols = 0
            for row in rows_el:
                row_map: dict[int, str] = {}
                for c in row.findall(f"{_S}c"):
                    ref = c.attrib.get("r", "")
                    col_idx = _col_letters_to_index(ref) if ref else len(row_map)
                    ctype = c.attrib.get("t", "")
                    v = c.find(f"{_S}v")
                    if ctype == "s" and v is not None and v.text is not None:
                        try:
                            val = shared_strings[int(v.text)]
                        except (ValueError, IndexError):
                            val = v.text
                    elif ctype == "inlineStr":
                        val = "".join(t.text or "" for t in c.iter(f"{_S}t"))
                    elif v is not None and v.text is not None:
                        val = v.text
                    else:
                        val = ""
                    val = val.strip().replace("|", "\\|").replace("\r", " ").replace("\n", " ")
                    row_map[col_idx] = val
                if not row_map or not any(row_map.values()):
                    continue
                width = max(row_map.keys()) + 1
                max_cols = max(max_cols, width)
                parsed_rows.append([row_map.get(i, "") for i in range(width)])

            out.append(f"## Sheet: {sname} ({len(parsed_rows)} rows)")
            if not parsed_rows:
                out.append("_(empty sheet)_")
                out.append("")
                continue
            for r_idx, row_vals in enumerate(parsed_rows):
                padded = row_vals + [""] * (max_cols - len(row_vals))
                out.append("| " + " | ".join(padded) + " |")
                if r_idx == 0:
                    out.append("| " + " | ".join("---" for _ in range(max_cols)) + " |")
            out.append("")
        return out


def _extract_pdf_lines(filepath: Path) -> list[str]:
    """Extract page-by-page text from a PDF using pypdf / PyMuPDF / pdfplumber if installed."""
    # Try pypdf / PyPDF2
    for mod_name in ("pypdf", "PyPDF2"):
        try:
            mod = __import__(mod_name)
            reader = mod.PdfReader(str(filepath))
            out: list[str] = [f"[PDF: {filepath.name} ({len(reader.pages)} pages)]", ""]
            for idx, page in enumerate(reader.pages, start=1):
                out.append(f"## Page {idx}")
                text = (page.extract_text() or "").strip()
                out.extend(text.splitlines() if text else ["_(no extractable text on this page)_"])
                out.append("")
            return out
        except ImportError:
            continue
    # Try PyMuPDF (fitz)
    try:
        import fitz  # type: ignore
        with fitz.open(str(filepath)) as doc:
            out = [f"[PDF: {filepath.name} ({len(doc)} pages)]", ""]
            for idx, page in enumerate(doc, start=1):
                out.append(f"## Page {idx}")
                text = (page.get_text("text") or "").strip()
                out.extend(text.splitlines() if text else ["_(no extractable text on this page)_"])
                out.append("")
            return out
    except ImportError:
        pass
    # Try pdfplumber
    try:
        import pdfplumber  # type: ignore
        with pdfplumber.open(str(filepath)) as pdf:
            out = [f"[PDF: {filepath.name} ({len(pdf.pages)} pages)]", ""]
            for idx, page in enumerate(pdf.pages, start=1):
                out.append(f"## Page {idx}")
                text = (page.extract_text() or "").strip()
                out.extend(text.splitlines() if text else ["_(no extractable text on this page)_"])
                out.append("")
            return out
    except ImportError:
        pass
    raise RuntimeError(
        "PDF text extraction requires 'pypdf', 'PyMuPDF' (fitz), or 'pdfplumber'. "
        "Install `pip install pypdf` or use `pdftotext` via bash."
    )


class FileReadTool(Tool):
    read_only = True

    @property
    def name(self) -> str:
        return "read_file"

    @property
    def description(self) -> str:
        return (
            f"Read a file's contents (UTF-8 safe). Natively parses Word (.docx), "
            f"Excel (.xlsx), and PDF (.pdf) documents into clean Markdown/tables "
            f"in addition to plain text files. Returns numbered lines; defaults to "
            f"at most {DEFAULT_READ_LINES} lines per call unless `limit` is specified."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or relative path to the file."},
                "offset": {"type": "integer", "description": "1-based start line (optional)."},
                "limit": {"type": "integer", "description": f"Number of lines to read (optional; defaults to {DEFAULT_READ_LINES})."},
            },
            "required": ["path"],
        }

    def execute(self, params: dict[str, Any]) -> ToolResult:
        filepath = _ws.resolve(params["path"])
        if not filepath.exists():
            return ToolResult(output=f"Error: file not found: {filepath}", is_error=True)
        if not filepath.is_file():
            return ToolResult(output=f"Error: not a file: {filepath}", is_error=True)

        ext = filepath.suffix.lower()
        size_limit = MAX_DOC_FILE_SIZE if ext in _DOC_EXTENSIONS else MAX_FILE_SIZE
        if filepath.stat().st_size > size_limit:
            return ToolResult(output=f"Error: file too large (>{size_limit} bytes)", is_error=True)

        try:
            if ext == ".docx":
                lines = _extract_docx_lines(filepath)
            elif ext == ".xlsx":
                lines = _extract_xlsx_lines(filepath)
            elif ext == ".pdf":
                lines = _extract_pdf_lines(filepath)
            else:
                lines = _read_text_utf8_first(filepath).splitlines()
        except Exception as exc:
            return ToolResult(output=f"Error reading file: {exc}", is_error=True)

        total_lines = len(lines)
        offset = max(1, int(params.get("offset", 1) or 1))
        raw_limit = params.get("limit")
        explicit_limit = raw_limit is not None and int(raw_limit) > 0
        eff_limit = int(raw_limit) if explicit_limit else DEFAULT_READ_LINES

        selected = lines[offset - 1 : offset - 1 + eff_limit]
        numbered: list[str] = []
        for i, line in enumerate(selected, start=offset):
            text = line.rstrip()
            if len(text) > MAX_LINE_CHARS:
                text = text[:MAX_LINE_CHARS] + f"... (+{len(text) - MAX_LINE_CHARS} chars)"
            numbered.append(f"{i:>6}|{text}")

        end_line = offset + len(selected) - 1
        if not explicit_limit and end_line < total_lines:
            numbered.append(
                f"... (showing lines {offset}-{end_line} of {total_lines}; "
                f"pass offset={end_line + 1}, limit={DEFAULT_READ_LINES} to read more)"
            )
        return ToolResult(output="\n".join(numbered) or "(empty file)")
