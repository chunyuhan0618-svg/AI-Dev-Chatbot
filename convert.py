# -*- coding: utf-8 -*-
"""
把各种文档转换成 Markdown，统一放进知识库目录。

支持：
    .md / .markdown / .txt       直接读取（统一转成 UTF-8）
    .docx                        python-docx 解析标题、列表、表格
    .xlsx / .xlsm                openpyxl 逐工作表转表格
    .pptx                        python-pptx 逐页转标题+要点
    .pdf                         PyMuPDF / pypdf / pdfminer 依次尝试；
                                 都没有时退回 Windows 自带 OCR（无需安装任何东西）
    .html / .htm                 粗略去标签
    .csv                         按表格转换

依赖都是「可选」的：缺哪个只影响对应格式，不影响程序启动。
"""
from __future__ import annotations

import csv
import html
import io
import os
import re
import subprocess
import sys
from typing import Dict, List, Tuple

APP_DIR = os.path.dirname(os.path.abspath(__file__))


def _tools_dir() -> str:
    """tools/ 目录位置：源码运行时在旁边；打包成 exe 后在临时解包目录。"""
    for base in (APP_DIR, getattr(sys, "_MEIPASS", "")):
        if base:
            candidate = os.path.join(base, "tools")
            if os.path.isdir(candidate):
                return candidate
    return os.path.join(APP_DIR, "tools")

SUPPORTED = {
    ".md": "Markdown",
    ".markdown": "Markdown",
    ".txt": "纯文本",
    ".docx": "Word",
    ".xlsx": "Excel",
    ".xlsm": "Excel",
    ".pptx": "PowerPoint",
    ".pdf": "PDF",
    ".html": "网页",
    ".htm": "网页",
    ".csv": "表格",
}

# 需要第三方库才能转的格式（用于界面上给提示）
NEEDS_LIB = {
    ".docx": "python-docx",
    ".xlsx": "openpyxl",
    ".pptx": "python-pptx",
    ".pdf": "PyMuPDF 或 pypdf 或 pdfminer.six",
}


class ConversionError(RuntimeError):
    pass


# ---------------------------------------------------------------- 工具

def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip() + "\n"


def _md_table(rows: List[List[str]]) -> str:
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]

    def cell(v: str) -> str:
        return v.replace("|", "\\|").replace("\n", "<br>").strip()

    head = "| " + " | ".join(cell(c) for c in rows[0]) + " |"
    sep = "| " + " | ".join("---" for _ in rows[0]) + " |"
    body = ["| " + " | ".join(cell(c) for c in r) + " |" for r in rows[1:]]
    return "\n".join([head, sep] + body)


def _read_text(path: str) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "cp932", "latin-1"):
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read()
        except (UnicodeDecodeError, UnicodeError):
            continue
    raise ConversionError("文件编码无法识别")


# ---------------------------------------------------------------- Word

def convert_docx(path: str) -> str:
    try:
        from docx import Document
        from docx.oxml.ns import qn
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError:
        raise ConversionError("缺少 python-docx：请执行 pip install python-docx")

    doc = Document(path)
    lines: List[str] = []
    prev_blank = True

    def add(text: str) -> None:
        nonlocal prev_blank
        text = text.strip()
        if not text:
            if not prev_blank:
                lines.append("")
                prev_blank = True
            return
        lines.append(text)
        prev_blank = False

    def walk(parent):
        for child in parent.element.body.iterchildren():
            if child.tag == qn("w:p"):
                yield Paragraph(child, parent)
            elif child.tag == qn("w:tbl"):
                yield Table(child, parent)

    for block in walk(doc):
        if isinstance(block, Paragraph):
            text = block.text.strip()
            if not text:
                add("")
                continue
            style = (block.style.name or "").lower()
            if style.startswith("heading"):
                level = 1
                m = re.search(r"(\d+)", style)
                if m:
                    level = min(int(m.group(1)), 6)
                add("#" * level + " " + text)
                add("")
            elif style in ("title",):
                add("# " + text)
                add("")
            elif style.startswith("subtitle"):
                add("## " + text)
                add("")
            else:
                is_list = "list" in style or block._p.pPr is not None and block._p.pPr.numPr is not None
                add(("- " + text) if is_list else text)
        else:  # Table
            rows = []
            for row in block.rows:
                cells = []
                for cell in row.cells:
                    cells.append(" ".join(p.text.strip() for p in cell.paragraphs if p.text.strip()))
                rows.append(cells)
            table = _md_table(rows)
            if table:
                add("")
                add(table)
                add("")
    body = _clean("\n".join(lines))
    header = "<!-- 由 Word 文档自动转换 -->\n# " + os.path.splitext(os.path.basename(path))[0] + "\n\n"
    return header + body if body else header


# ---------------------------------------------------------------- Excel

def convert_xlsx(path: str, max_rows: int = 800, max_cols: int = 24) -> str:
    try:
        import openpyxl
    except ImportError:
        raise ConversionError("缺少 openpyxl：请执行 pip install openpyxl")

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    chunks: List[str] = [f"# {os.path.splitext(os.path.basename(path))[0]}", ""]
    for sheet in wb.worksheets:
        rows: List[List[str]] = []
        for r, row in enumerate(sheet.iter_rows(values_only=True)):
            if r >= max_rows:
                rows.append(["…（其余行已省略）"])
                break
            vals = ["" if v is None else str(v) for v in row[:max_cols]]
            if any(v.strip() for v in vals):
                rows.append(vals)
        if not rows:
            continue
        chunks.append(f"## 工作表：{sheet.title}")
        chunks.append("")
        chunks.append(_md_table(rows))
        chunks.append("")
    wb.close()
    return _clean("\n".join(chunks))


# ---------------------------------------------------------------- PowerPoint

def convert_pptx(path: str) -> str:
    try:
        from pptx import Presentation
    except ImportError:
        raise ConversionError("缺少 python-pptx：请执行 pip install python-pptx")

    prs = Presentation(path)
    out: List[str] = [f"# {os.path.splitext(os.path.basename(path))[0]}", ""]
    for i, slide in enumerate(prs.slides, 1):
        out.append(f"## 第 {i} 页")
        out.append("")
        for shape in slide.shapes:
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    text = "".join(run.text for run in para.runs).strip()
                    if text:
                        out.append(text)
                        out.append("")
            if getattr(shape, "has_table", False) and shape.has_table:
                rows = [[c.text.strip() for c in row.cells] for row in shape.table.rows]
                table = _md_table(rows)
                if table:
                    out.append(table)
                    out.append("")
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                out.append("> 备注：" + notes.replace("\n", " "))
                out.append("")
    return _clean("\n".join(out))


# ---------------------------------------------------------------- PDF

def _pdf_with_pymupdf(path: str) -> str:
    import pymupdf  # type: ignore

    parts: List[str] = []
    with pymupdf.open(path) as doc:
        for page in doc:
            parts.append(page.get_text("text"))
    return "\n\n".join(parts)


def _pdf_with_pypdf(path: str) -> str:
    from pypdf import PdfReader  # type: ignore

    reader = PdfReader(path)
    return "\n\n".join((page.extract_text() or "") for page in reader.pages)


def _pdf_with_pdfminer(path: str) -> str:
    from pdfminer.high_level import extract_text  # type: ignore

    return extract_text(path)


def _tidy_cjk(text: str) -> str:
    """OCR 结果常在每个汉字之间插空格，这里合并掉（保留英文单词之间的空格）。"""
    cjk = r"\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef"
    text = re.sub(rf"(?<=[{cjk}])[ \t]+(?=[{cjk}])", "", text)
    text = re.sub(rf"(?<=[{cjk}])[ \t]+(?=[A-Za-z0-9])", "", text)
    text = re.sub(rf"(?<=[A-Za-z0-9])[ \t]+(?=[{cjk}])", "", text)
    return text


def _pdf_with_windows_ocr(path: str) -> str:
    """Windows 10/11 自带 PDF 渲染 + OCR，无需安装任何库。"""
    if os.name != "nt":
        raise ConversionError("Windows OCR 仅支持 Windows")
    script = os.path.join(_tools_dir(), "pdf_ocr.ps1")
    if not os.path.exists(script):
        raise ConversionError("未找到 Windows OCR 辅助脚本")
    out_txt = path + ".ocr.txt"
    cmd = [
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", script, "-Path", path, "-Out", out_txt,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0 or not os.path.exists(out_txt):
        raise ConversionError("Windows OCR 转换失败：" + (proc.stderr or proc.stdout or "")[:300])
    with open(out_txt, "r", encoding="utf-8", errors="ignore") as f:
        text = f.read()
    try:
        os.remove(out_txt)
    except OSError:
        pass
    return _tidy_cjk(text)


def convert_pdf(path: str) -> Tuple[str, str]:
    """返回 (markdown, 使用的引擎说明)。"""
    errors = []
    for name, func in (("PyMuPDF", _pdf_with_pymupdf), ("pypdf", _pdf_with_pypdf), ("pdfminer", _pdf_with_pdfminer)):
        try:
            text = func(path)
        except ImportError:
            errors.append(f"{name} 未安装")
            continue
        except Exception as e:  # 文件损坏等
            errors.append(f"{name} 失败：{e}")
            continue
        if text and len(text.strip()) > 30:
            return text, name
        errors.append(f"{name} 提取不到文字")

    try:
        text = _pdf_with_windows_ocr(path)
        if text and len(text.strip()) > 30:
            return text, "Windows OCR"
        errors.append("Windows OCR 提取不到文字")
    except Exception as e:
        errors.append(f"Windows OCR 失败：{e}")

    raise ConversionError(
        "PDF 转换失败（" + "；".join(errors) + "）。\n"
        "建议执行：pip install pymupdf —— 之后 PDF 会自动转换。"
    )


def convert_html(path: str) -> str:
    raw = _read_text(path)
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>", "\n", raw)
    raw = re.sub(r"(?i)</(p|div|li|h[1-6]|tr)>", "\n", raw)
    text = re.sub(r"(?s)<[^>]+>", " ", raw)
    text = html.unescape(text)
    return _clean(text)


def convert_csv(path: str) -> str:
    with open(path, "r", encoding="utf-8-sig", errors="ignore", newline="") as f:
        rows = [row for row in csv.reader(f)][:500]
    return _clean("# " + os.path.splitext(os.path.basename(path))[0] + "\n\n" + _md_table(rows))


# ---------------------------------------------------------------- 统一入口

def convert_to_markdown(path: str) -> Tuple[str, str]:
    """把任意支持的文档转成 Markdown，返回 (文本, 说明)。"""
    ext = os.path.splitext(path)[1].lower()
    if ext not in SUPPORTED:
        raise ConversionError(
            f"暂不支持 {ext or '该'} 格式。支持："
            + "、".join(sorted(set(SUPPORTED)))
        )
    if ext in (".md", ".markdown"):
        return _read_text(path), "Markdown 原文"
    if ext == ".txt":
        return _clean(_read_text(path)), "纯文本"
    if ext == ".docx":
        return convert_docx(path), "python-docx"
    if ext in (".xlsx", ".xlsm"):
        return convert_xlsx(path), "openpyxl"
    if ext == ".pptx":
        return convert_pptx(path), "python-pptx"
    if ext == ".pdf":
        text, engine = convert_pdf(path)
        return _clean("# " + os.path.splitext(os.path.basename(path))[0] + "\n\n" + text), engine
    if ext in (".html", ".htm"):
        return _clean(convert_html(path)), "HTML 去标签"
    if ext == ".csv":
        return convert_csv(path), "CSV"
    raise ConversionError("未处理的格式：" + ext)


def lib_status() -> Dict[str, bool]:
    """界面上显示：哪些格式当前可以直接转。"""
    import importlib.util

    def has(name: str) -> bool:
        return importlib.util.find_spec(name) is not None

    pdf_ok = has("pymupdf") or has("pypdf") or has("pdfminer") or (
        os.name == "nt" and os.path.exists(os.path.join(_tools_dir(), "pdf_ocr.ps1")))
    return {
        "docx": has("docx"),
        "xlsx": has("openpyxl"),
        "pptx": has("pptx"),
        "pdf": pdf_ok,
    }
