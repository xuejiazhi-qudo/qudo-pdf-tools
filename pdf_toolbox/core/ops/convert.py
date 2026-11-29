"""格式转换：PDF -> Word / Excel。"""

from __future__ import annotations

import csv
import io
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

import pymupdf

from ..worker import Progress
from .pages import _open, _safe_dir

Progress_ = Optional[Progress]

WORD_EDITABLE = "editable"     # 真实可编辑文字 + 表格/版式（pdf2docx）
WORD_TEXT = "text"             # 纯文字段落（python-docx 自建）
WORD_FIDELITY = "fidelity"     # 整页图片，版式 100% 还原

WORD_MODE_LABELS = {
    WORD_EDITABLE: "可编辑（推荐）",
    WORD_TEXT: "纯文字",
    WORD_FIDELITY: "版式还原（图片）",
}

EXCEL_XLSX = "xlsx"
EXCEL_CSV = "csv"

SHEET_PER_TABLE = "per-table"
SHEET_PER_PAGE = "per-page"
SHEET_SINGLE = "single"


# ====================================================================== Word


def pdf_to_word(
    src_path: str,
    output: str,
    mode: str = WORD_EDITABLE,
    pages: Optional[Sequence[int]] = None,
    password: Optional[str] = None,
    progress: Progress_ = None,
) -> str:
    pr = progress or Progress()
    _safe_dir(output)

    if mode == WORD_EDITABLE:
        _word_editable(src_path, output, pages, password, pr)
    elif mode == WORD_TEXT:
        _word_text(src_path, output, pages, password, pr)
    elif mode == WORD_FIDELITY:
        _word_fidelity(src_path, output, pages, password, pr)
    else:
        raise ValueError(f"未知的 Word 转换模式：{mode}")

    pr.report(100, "完成")
    return output


def _word_editable(
    src_path: str,
    output: str,
    pages: Optional[Sequence[int]],
    password: Optional[str],
    pr: Progress,
) -> None:
    pr.report(10, "解析版面")
    # pdf2docx does not reliably recognize answer cards whose cells are
    # assembled from vector strokes. Route those pages through our native
    # exporter, which can rebuild their regular grid as an editable table.
    probe = _open(src_path, password)
    try:
        probe_pages = list(pages) if pages else list(range(probe.page_count))
        has_answer_card = any(
            0 <= i < probe.page_count and _detect_answer_card_grid(probe.load_page(i))
            for i in probe_pages
        )
    finally:
        probe.close()
    if has_answer_card:
        _word_editable_native(src_path, output, pages, password, pr)
        return

    try:
        from pdf2docx import Converter
    except Exception:
        Converter = None

    if Converter is None:
        # 打包版排除了 cv2/onnxruntime，pdf2docx 无法导入，走原生实现
        _word_editable_native(src_path, output, pages, password, pr)
        return

    conv = Converter(src_path, password=password or "")
    try:
        if pages is not None and len(pages):
            contiguous = _contiguous(pages)
            if contiguous:
                pr.report(30, "转换中")
                conv.convert(output, start=contiguous[0], end=contiguous[1] + 1)
            else:
                # 非连续页：先抽页到临时文档再转换
                import tempfile

                with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
                    tmp = tf.name
                try:
                    from .pages import extract_pages

                    extract_pages(src_path, pages, tmp, password)
                    c2 = Converter(tmp)
                    try:
                        pr.report(30, "转换中")
                        c2.convert(output)
                    finally:
                        c2.close()
                finally:
                    if os.path.exists(tmp):
                        os.remove(tmp)
        else:
            pr.report(30, "转换中")
            conv.convert(output)
    finally:
        conv.close()


def _contiguous(pages: Sequence[int]) -> Optional[tuple]:
    ordered = sorted(set(pages))
    if not ordered:
        return None
    if ordered[-1] - ordered[0] + 1 == len(ordered):
        return (ordered[0], ordered[-1])
    return None


def _word_editable_native(
    src_path: str,
    output: str,
    pages: Optional[Sequence[int]],
    password: Optional[str],
    pr: Progress,
) -> None:
    """不依赖 pdf2docx 的可编辑导出：文本块 + 表格按阅读顺序写入 DOCX。"""
    import io

    import docx
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Inches, Pt

    doc = _open(src_path, password)
    try:
        targets = list(pages) if pages else list(range(doc.page_count))
        out = docx.Document()
        out.styles["Normal"].font.size = Pt(11)

        total = len(targets)
        for k, i in enumerate(targets):
            pr.step(k, total, f"第 {i + 1} 页")
            if not 0 <= i < doc.page_count:
                continue
            page = doc.load_page(i)
            answer_grid = _detect_answer_card_grid(page)
            if answer_grid:
                section = out.sections[-1]
                section.page_width = Pt(page.rect.width)
                section.page_height = Pt(page.rect.height)
                section.left_margin = Pt(32)
                section.right_margin = Pt(32)
                section.top_margin = Pt(32)
                section.bottom_margin = Pt(32)

            tables = []
            try:
                for t in page.find_tables().tables or []:
                    rows = [[_clean_cell(c) for c in row] for row in (t.extract() or [])]
                    if len(rows) >= 2:
                        tables.append({"bbox": pymupdf.Rect(t.bbox), "rows": rows, "done": False})
            except Exception:  # noqa: BLE001
                tables = []

            blocks = [
                b for b in page.get_text("blocks")
                if b[6] == 0 and (b[4] or "").strip()
            ]
            image_blocks = [
                b for b in page.get_text("dict")["blocks"]
                if b.get("type") == 1 and b.get("image")
            ]

            items = [(b[1], b[0], "text", b) for b in blocks]
            items.extend(
                (b["bbox"][1], b["bbox"][0], "image", b)
                for b in image_blocks
            )
            answer_table_done = False
            for _top, _left, kind, block in sorted(items, key=lambda item: item[:2]):
                if answer_grid and not answer_table_done and _top >= answer_grid["top"] - 1:
                    _add_answer_card_table(out, answer_grid["numbers"], page.rect.width)
                    answer_table_done = True
                if answer_grid and kind == "text":
                    block_rect = pymupdf.Rect(block[:4])
                    if block_rect.y0 >= answer_grid["top"] - 3 and block_rect.y1 <= answer_grid["bottom"] + 3:
                        # The original number labels are recreated inside the table.
                        continue
                if kind == "image":
                    pix = pymupdf.Pixmap(block["image"])
                    if block.get("mask"):
                        try:
                            pix = pymupdf.Pixmap(pix, pymupdf.Pixmap(block["mask"]))
                        except Exception:  # noqa: BLE001
                            pass
                    image_data = io.BytesIO(pix.tobytes("png"))
                    bbox = pymupdf.Rect(block["bbox"])
                    max_width = max(72.0, page.rect.width - 144.0)
                    width = min(bbox.width, max_width) / 72.0
                    paragraph = out.add_paragraph()
                    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    paragraph.add_run().add_picture(image_data, width=Inches(width))
                    continue

                holder = None
                bb = pymupdf.Rect(block[:4])
                for table_data in tables:
                    if table_data["bbox"].contains(bb) or (bb & table_data["bbox"]).get_area() > bb.get_area() * 0.6:
                        holder = table_data
                        break
                if holder is not None:
                    if not holder["done"]:
                        holder["done"] = True
                        rows = holder["rows"]
                        cols = max(len(r) for r in rows)
                        table = out.add_table(rows=len(rows), cols=cols)
                        table.style = "Table Grid"
                        for r, row in enumerate(rows):
                            for c in range(cols):
                                table.cell(r, c).text = row[c] if c < len(row) else ""
                    continue
                text = " ".join(block[4].split())
                if text:
                    out.add_paragraph(text)

            if answer_grid and not answer_table_done:
                _add_answer_card_table(out, answer_grid["numbers"], page.rect.width)

            for tb in tables:
                if not tb["done"]:
                    rows = tb["rows"]
                    cols = max(len(r) for r in rows)
                    table = out.add_table(rows=len(rows), cols=cols)
                    table.style = "Table Grid"
                    for r, row in enumerate(rows):
                        for c in range(cols):
                            table.cell(r, c).text = row[c] if c < len(row) else ""

        pr.report(90, "写出 DOCX")
        try:
            out.save(output)
        except PermissionError:
            raise PermissionError(
                f"无法写入 Word 文件：{output}\n"
                "如果该文件已在 Word 中打开，请先关闭它；也可以选择其他保存位置或文件名。"
            ) from None
    finally:
        doc.close()


def _detect_answer_card_grid(page: pymupdf.Page) -> Optional[Dict[str, Any]]:
    """Recognize a four-column numbered answer card drawn with PDF vectors."""
    horizontal = []
    vertical = []
    try:
        for drawing in page.get_drawings():
            for item in drawing.get("items", []):
                if item[0] != "l":
                    continue
                a, b = item[1], item[2]
                if abs(a.y - b.y) <= 0.7 and abs(a.x - b.x) > 40:
                    horizontal.append((min(a.x, b.x), max(a.x, b.x), (a.y + b.y) / 2))
                elif abs(a.x - b.x) <= 0.7 and abs(a.y - b.y) > 100:
                    vertical.append(((a.x + b.x) / 2, min(a.y, b.y), max(a.y, b.y)))
    except Exception:  # noqa: BLE001
        return None

    # Expect eight long vertical borders forming four equal answer boxes.
    vertical.sort()
    columns = []
    for x, top, bottom in vertical:
        if columns and abs(columns[-1][0] - x) <= 1.5:
            columns[-1][1] = min(columns[-1][1], top)
            columns[-1][2] = max(columns[-1][2], bottom)
        else:
            columns.append([x, top, bottom])
    if len(columns) != 8:
        return None
    spans = [c[2] - c[1] for c in columns]
    if max(spans) - min(spans) > 3 or min(spans) < 250:
        return None
    intervals = [(columns[j][0], columns[j + 1][0]) for j in range(0, 8, 2)]
    widths = [x1 - x0 for x0, x1 in intervals]
    if max(widths) - min(widths) > max(widths) * 0.12:
        return None

    # Each answer column must have matching horizontal boundaries at a
    # consistent pitch. Requiring 10+ rows avoids classifying ordinary boxes.
    row_levels = None
    pitch = None
    for x0, x1 in intervals:
        ys = sorted(
            y for lx0, lx1, y in horizontal
            if abs(lx0 - x0) <= 1.5 and abs(lx1 - x1) <= 1.5
        )
        unique = []
        for y in ys:
            if not unique or abs(unique[-1] - y) > 1:
                unique.append(y)
        if len(unique) < 11:
            return None
        gaps = [b - a for a, b in zip(unique, unique[1:])]
        median = sorted(gaps)[len(gaps) // 2]
        if median < 8 or max(abs(g - median) for g in gaps) > 1.5:
            return None
        if row_levels is None:
            row_levels, pitch = unique, median
        elif len(unique) != len(row_levels) or any(abs(a - b) > 1.5 for a, b in zip(unique, row_levels)):
            return None

    if not row_levels or len(row_levels) - 1 > 100:
        return None
    numbers = []
    for block in sorted(page.get_text("blocks"), key=lambda b: (b[1], b[0])):
        if block[6] != 0:
            continue
        found = re.findall(r"(?<!\d)\d{3}(?!\d)", block[4])
        if found:
            numbers.extend(found)
    row_count = len(row_levels) - 1
    expected = row_count * 4
    if len(numbers) != expected or not all(1 <= int(n) <= 999 for n in numbers):
        return None
    return {
        "top": row_levels[0],
        "bottom": row_levels[-1],
        "numbers": [numbers[r * 4:(r + 1) * 4] for r in range(row_count)],
    }


def _add_answer_card_table(document: Any, numbers: List[List[str]], page_width: float) -> None:
    """Write a compact editable 4-up answer grid to a Word document."""
    from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt

    table = document.add_table(rows=len(numbers), cols=8)
    table.style = "Table Grid"
    table.autofit = False
    usable_width = max(420.0, page_width - 64.0)
    number_width = min(32.0, usable_width * 0.07)
    answer_width = (usable_width - number_width * 4) / 4
    for group in range(4):
        table.columns[group * 2].width = Pt(number_width)
        table.columns[group * 2 + 1].width = Pt(answer_width)
    for row_index, row_numbers in enumerate(numbers):
        row = table.rows[row_index]
        row.height = Pt(19.8)
        for group, number in enumerate(row_numbers):
            for offset, value in ((0, number), (1, "")):
                cell = row.cells[group * 2 + offset]
                cell.width = Pt(number_width if offset == 0 else answer_width)
                cell.text = value
                cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
                for paragraph in cell.paragraphs:
                    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER if offset == 0 else WD_ALIGN_PARAGRAPH.LEFT
                    paragraph.paragraph_format.space_after = Pt(0)
                    paragraph.paragraph_format.space_before = Pt(0)
                    for run in paragraph.runs:
                        run.font.size = Pt(8)
        tr_pr = row._tr.get_or_add_trPr()
        cant_split = OxmlElement("w:cantSplit")
        tr_pr.append(cant_split)

    # Explicit cell margins keep the answer area usable while avoiding an
    # oversized Word table that would wrap the last two columns.
    for row in table.rows:
        for cell in row.cells:
            tc_pr = cell._tc.get_or_add_tcPr()
            margins = OxmlElement("w:tcMar")
            for side, value in (("top", "20"), ("bottom", "20"), ("start", "35"), ("end", "35")):
                node = OxmlElement(f"w:{side}")
                node.set(qn("w:w"), value)
                node.set(qn("w:type"), "dxa")
                margins.append(node)
            tc_pr.append(margins)


def _word_text(
    src_path: str,
    output: str,
    pages: Optional[Sequence[int]],
    password: Optional[str],
    pr: Progress,
) -> None:
    import docx
    from docx.shared import Pt

    doc = _open(src_path, password)
    try:
        targets = list(pages) if pages else list(range(doc.page_count))
        out = docx.Document()
        style = out.styles["Normal"]
        style.font.name = "Calibri"
        style.font.size = Pt(11)

        total = len(targets)
        for k, i in enumerate(targets):
            pr.step(k, total, f"第 {i + 1} 页")
            if not 0 <= i < doc.page_count:
                continue
            if k:
                out.add_page_break()
            for para in _paragraphs(doc.load_page(i)):
                out.add_paragraph(para)
        pr.report(90, "写出 DOCX")
        out.save(output)
    finally:
        doc.close()


def _paragraphs(page: pymupdf.Page) -> List[str]:
    """把页面文字按视觉行聚合成段落，CJK 之间不插空格。"""
    data = page.get_text("dict")
    lines: List[Dict[str, Any]] = []
    for block in data.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            text = "".join(s.get("text", "") for s in line.get("spans", []))
            if text.strip():
                bbox = line.get("bbox") or (0, 0, 0, 0)
                lines.append({"text": text, "bbox": bbox})

    lines.sort(key=lambda l: (round(l["bbox"][1], 1), l["bbox"][0]))

    paragraphs: List[str] = []
    current = ""
    last_bottom = None
    for line in lines:
        text = line["text"].strip()
        gap = line["bbox"][1] - last_bottom if last_bottom is not None else 999
        if current and gap > 8:
            paragraphs.append(current)
            current = ""
        current = _join_cjk(current, text)
        last_bottom = line["bbox"][3]
    if current:
        paragraphs.append(current)
    return paragraphs


_CJK = re.compile(r"[㐀-䶿一-豈-]")


def _join_cjk(prev: str, nxt: str) -> str:
    if not prev:
        return nxt
    if _CJK.search(prev[-1]) and _CJK.search(nxt[0]):
        return prev + nxt
    return prev + " " + nxt


def _word_fidelity(
    src_path: str,
    output: str,
    pages: Optional[Sequence[int]],
    password: Optional[str],
    pr: Progress,
) -> None:
    import docx
    from docx.shared import Inches, Pt

    doc = _open(src_path, password)
    try:
        targets = list(pages) if pages else list(range(doc.page_count))
        out = docx.Document()
        for section in out.sections:
            section.top_margin = Pt(0)
            section.bottom_margin = Pt(0)
            section.left_margin = Pt(0)
            section.right_margin = Pt(0)

        total = len(targets)
        for k, i in enumerate(targets):
            pr.step(k, total, f"渲染第 {i + 1} 页")
            if not 0 <= i < doc.page_count:
                continue
            page = doc.load_page(i)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
            buf = io.BytesIO(pix.tobytes("png"))

            if k:
                out.add_page_break()
            width_in = page.rect.width / 72.0
            out.add_picture(buf, width=Inches(width_in))
        pr.report(90, "写出 DOCX")
        out.save(output)
    finally:
        doc.close()


# ====================================================================== Excel


@dataclass
class TableData:
    page: int
    index: int
    rows: List[List[str]] = field(default_factory=list)
    method: str = "ruled"
    selected: bool = True

    @property
    def row_count(self) -> int:
        return len(self.rows)

    @property
    def col_count(self) -> int:
        return max((len(r) for r in self.rows), default=0)


def detect_tables(
    src_path: str,
    pages: Optional[Sequence[int]] = None,
    password: Optional[str] = None,
    progress: Progress_ = None,
) -> List[TableData]:
    """检测 PDF 中的表格（矢量线框法 + 对齐法）。"""
    pr = progress or Progress()
    doc = _open(src_path, password)
    try:
        targets = list(pages) if pages else list(range(doc.page_count))
        out: List[TableData] = []
        counter = 0
        for k, i in enumerate(targets):
            pr.step(k, len(targets), f"检测第 {i + 1} 页")
            if not 0 <= i < doc.page_count:
                continue
            page = doc.load_page(i)
            found = page.find_tables()
            for t in found.tables or []:
                rows = [[_clean_cell(c) for c in row] for row in (t.extract() or [])]
                rows = [r for r in rows if any(c.strip() for c in r)]
                if len(rows) < 2:
                    continue
                counter += 1
                out.append(TableData(page=i, index=counter, rows=rows, method="ruled"))

            if not (found.tables or []):
                aligned = _aligned_table(page)
                if aligned:
                    counter += 1
                    out.append(
                        TableData(page=i, index=counter, rows=aligned, method="aligned")
                    )
        pr.report(100, "完成")
        return out
    finally:
        doc.close()


def _clean_cell(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s*\n\s*", "\n", str(value)).strip()


def _aligned_table(page: pymupdf.Page) -> List[List[str]]:
    """无边框表格：按基线聚行、按 x 间隙聚列。"""
    words = page.get_text("words") or []
    if not words:
        return []

    rows: Dict[int, List] = {}
    for w in words:
        key = round(w[1] / 3)
        rows.setdefault(key, []).append(w)

    ordered = [rows[k] for k in sorted(rows)]
    if len(ordered) < 2:
        return []

    # 列边界：所有行 x0 聚类
    xs: List[float] = []
    for group in ordered:
        for w in group:
            xs.append(w[0])
    xs.sort()
    cols: List[float] = []
    for x in xs:
        if not cols or x - cols[-1] > 12:
            cols.append(x)
    if len(cols) < 2:
        return []

    table: List[List[str]] = []
    for group in ordered:
        group.sort(key=lambda w: w[0])
        cells = [""] * len(cols)
        for w in group:
            idx = max(range(len(cols)), key=lambda c: cols[c] if cols[c] <= w[0] + 4 else -1)
            cells[idx] = (cells[idx] + " " + w[4]).strip()
        if any(c for c in cells):
            table.append(cells)
    return table if len(table) >= 2 else []


def _parse_number(text: str) -> Optional[float]:
    t = (text or "").strip().replace(",", "").replace("，", "")
    t = t.replace("$", "").replace("¥", "").replace("%", "")
    if not t or not re.match(r"^[+-]?\d+(\.\d+)?$", t):
        return None
    try:
        return float(t)
    except ValueError:
        return None


def export_tables(
    tables: Sequence[TableData],
    output: str,
    fmt: str = EXCEL_XLSX,
    sheet_mode: str = SHEET_PER_TABLE,
    numbers: bool = True,
    auto_width: bool = True,
    progress: Progress_ = None,
) -> str:
    pr = progress or Progress()
    selected = [t for t in tables if t.selected and t.rows]
    if not selected:
        raise ValueError("没有选中任何表格")
    _safe_dir(output)

    if fmt == EXCEL_CSV:
        _write_csv(selected, output, pr)
    else:
        _write_xlsx(selected, output, sheet_mode, numbers, auto_width, pr)

    pr.report(100, "完成")
    return output


def _write_csv(tables: Sequence[TableData], output: str, pr: Progress) -> None:
    blocks: List[str] = []
    for k, t in enumerate(tables):
        pr.step(k, len(tables), f"表格 {t.index}")
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        for row in t.rows:
            writer.writerow(row)
        blocks.append(buf.getvalue().rstrip("\r\n"))
    with open(output, "w", encoding="utf-8-sig", newline="") as fh:
        fh.write("\r\n\r\n".join(blocks))


def _write_xlsx(
    tables: Sequence[TableData],
    output: str,
    sheet_mode: str,
    numbers: bool,
    auto_width: bool,
    pr: Progress,
) -> None:
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    wb.remove(wb.active)

    def _new_sheet(name: str):
        safe = re.sub(r"[\[\]:*?/\\]", "_", name)[:31] or "Sheet"
        base, i = safe, 1
        while safe in wb.sheetnames:
            i += 1
            safe = f"{base[:28]}_{i}"
        return wb.create_sheet(safe)

    def _write_rows(ws, rows, start_row: int) -> int:
        for r, row in enumerate(rows):
            for c, value in enumerate(row):
                cell = ws.cell(row=start_row + r, column=c + 1)
                if numbers:
                    num = _parse_number(value)
                    cell.value = num if num is not None else value
                else:
                    cell.value = value
        return start_row + len(rows)

    def _autofit(ws) -> None:
        if not auto_width:
            return
        widths: Dict[int, int] = {}
        for row in ws.iter_rows():
            for cell in row:
                if cell.value is None:
                    continue
                length = len(str(cell.value))
                widths[cell.column] = max(widths.get(cell.column, 8), min(60, length + 2))
        for col, w in widths.items():
            ws.column_dimensions[get_column_letter(col)].width = w

    if sheet_mode == SHEET_PER_TABLE:
        for k, t in enumerate(tables):
            pr.step(k, len(tables), f"表格 {t.index}")
            ws = _new_sheet(f"Table {t.index}")
            _write_rows(ws, t.rows, 1)
            _autofit(ws)
    elif sheet_mode == SHEET_PER_PAGE:
        pages = sorted({t.page for t in tables})
        for k, pno in enumerate(pages):
            pr.step(k, len(pages), f"第 {pno + 1} 页")
            ws = _new_sheet(f"Page {pno + 1}")
            row = 1
            for t in [t for t in tables if t.page == pno]:
                row = _write_rows(ws, t.rows, row) + 1
            _autofit(ws)
    else:
        ws = _new_sheet("Sheet1")
        row = 1
        for k, t in enumerate(tables):
            pr.step(k, len(tables), f"表格 {t.index}")
            row = _write_rows(ws, t.rows, row) + 1
        _autofit(ws)

    wb.save(output)
