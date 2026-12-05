# -*- coding: utf-8 -*-
"""
本地知识库检索模块：文档加载 → 分块 → BM25 关键词检索。

设计取舍：
- 只用 Python 标准库，不需要 pip install、不需要下载模型；
- 中文/日文用「二元字组（bigram）」切词，英文/数字按单词切，混合文本也能检索；
- 索引结果缓存到 kb/.index.json，文档没改就秒开。
"""
from __future__ import annotations

import json
import math
import os
import re
from collections import Counter
from typing import Dict, Iterable, List, Tuple

# ---------------------------------------------------------------- 文本工具

_CJK_RANGES = (
    (0x3040, 0x30FF),   # 日文假名
    (0x3400, 0x4DBF),   # CJK 扩展 A
    (0x4E00, 0x9FFF),   # CJK 基本区
    (0xAC00, 0xD7AF),   # 韩文
    (0xFF00, 0xFFEF),   # 全角字符
)

_ASCII_WORD = re.compile(r"[a-z0-9_]+")
_SENT_SPLIT = re.compile(r"(?<=[。！？!?；;])|\n+")


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    for lo, hi in _CJK_RANGES:
        if lo <= code <= hi:
            return True
    return False


def tokenize(text: str) -> List[str]:
    """中英日混排切词：CJK 走 bigram，拉丁字母/数字走整词。"""
    text = text.lower()
    tokens: List[str] = []
    buf: List[str] = []

    def flush() -> None:
        if not buf:
            return
        run = "".join(buf)
        buf.clear()
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))

    for ch in text:
        if _is_cjk(ch):
            buf.append(ch)
        elif buf:
            flush()
    flush()
    tokens.extend(_ASCII_WORD.findall(text))
    return tokens


def split_sentences(text: str) -> List[str]:
    parts = [p.strip() for p in _SENT_SPLIT.split(text) if p and p.strip()]
    return [p for p in parts if len(p) >= 4]


# ---------------------------------------------------------------- 文档加载

TEXT_EXT = {".md", ".markdown", ".txt", ".text", ".log", ".csv", ".json", ".yaml", ".yml"}
SKIP_DIRS = {".git", ".svn", "node_modules", "__pycache__", ".idea", ".vscode"}

# 索引结构版本：切块/切词逻辑变了就 +1，旧缓存自动失效
INDEX_VERSION = 3


def _read_text_file(path: str) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "cp932", "latin-1"):
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read()
        except (UnicodeDecodeError, UnicodeError):
            continue
    return ""


def _read_docx(path: str) -> str:
    try:
        from docx import Document  # 可选依赖，没装就跳过该文件
    except ImportError:
        return ""
    doc = Document(path)
    parts = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text.strip() for cell in row.cells))
    return "\n".join(parts)


def iter_files(root: str) -> Iterable[str]:
    if os.path.isfile(root):
        yield root
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            if name.startswith("."):
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext in TEXT_EXT or ext == ".docx":
                yield os.path.join(dirpath, name)


def load_documents(root: str, max_bytes: int = 3_000_000) -> List[Dict[str, str]]:
    docs: List[Dict[str, str]] = []
    for path in iter_files(root):
        try:
            if os.path.getsize(path) > max_bytes:
                continue
        except OSError:
            continue
        ext = os.path.splitext(path)[1].lower()
        text = _read_docx(path) if ext == ".docx" else _read_text_file(path)
        if not text.strip():
            continue
        docs.append({
            "path": path,
            "name": os.path.relpath(path, root if os.path.isdir(root) else os.path.dirname(root)),
            "text": text,
        })
    return docs


# ---------------------------------------------------------------- 分块

def chunk_document(doc: Dict[str, str], max_chars: int = 420) -> List[Dict[str, str]]:
    """按段落聚合成块，保留最近的标题路径作为上下文。"""
    chunks: List[Dict[str, str]] = []
    heading = ""
    buf: List[str] = []
    buf_len = 0

    def flush() -> None:
        nonlocal buf, buf_len
        body = "\n".join(buf).strip()
        if body:
            chunks.append({
                "source": doc["name"],
                "heading": heading,
                "text": body,
            })
        buf, buf_len = [], 0

    for raw in doc["text"].replace("\r\n", "\n").split("\n"):
        line = raw.rstrip()
        if not line.strip():
            if buf_len >= max_chars * 0.6:
                flush()
            else:
                buf.append("")
                buf_len += 1
            continue
        if re.match(r"^#{1,6}\s+\S", line.strip()):
            flush()
            heading = re.sub(r"^#{1,6}\s+", "", line).strip()
            continue
        buf.append(line.strip())
        buf_len += len(line)
        if buf_len >= max_chars:
            flush()
    flush()
    return chunks


# ---------------------------------------------------------------- BM25 索引

class BM25Index:
    def __init__(self, k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b
        self.chunks: List[Dict[str, str]] = []
        self.tf: List[Counter] = []
        self.df: Counter = Counter()
        self.idf: Dict[str, float] = {}
        self.avgdl = 0.0
        self.meta: Dict[str, float] = {}

    # ---- 构建
    @classmethod
    def build(cls, chunks: List[Dict[str, str]]) -> "BM25Index":
        idx = cls()
        idx.chunks = chunks
        for ch in chunks:
            tokens = tokenize(ch["heading"] + "\n" + ch["text"])
            counter = Counter(tokens)
            idx.tf.append(counter)
            idx.df.update(counter.keys())
        n = max(len(chunks), 1)
        total = sum(sum(c.values()) for c in idx.tf) or 1
        idx.avgdl = total / n
        for term, freq in idx.df.items():
            idx.idf[term] = math.log(1 + (n - freq + 0.5) / (freq + 0.5))
        return idx

    # ---- 查询
    def search(self, query: str, top_k: int = 4) -> List[Dict[str, object]]:
        q_tokens = tokenize(query)
        if not q_tokens:
            return []
        q_set = set(q_tokens)
        scored: List[Tuple[float, int]] = []
        for i, counter in enumerate(self.tf):
            dl = sum(counter.values()) or 1
            score = 0.0
            for term in q_set:
                f = counter.get(term, 0)
                if not f:
                    continue
                idf = self.idf.get(term, 0.0)
                score += idf * (f * (self.k1 + 1)) / (f + self.k1 * (1 - self.b + self.b * dl / self.avgdl))
            if score > 0:
                scored.append((score, i))
        scored.sort(reverse=True)
        results = []
        for score, i in scored[:top_k]:
            ch = dict(self.chunks[i])
            ch["score"] = round(score, 4)
            ch["id"] = i
            results.append(ch)
        return results

    # ---- 缓存
    def save(self, path: str, signature: Dict[str, float]) -> None:
        payload = {
            "signature": signature,
            "chunks": self.chunks,
            "tf": [dict(c) for c in self.tf],
            "df": dict(self.df),
            "idf": self.idf,
            "avgdl": self.avgdl,
            "k1": self.k1,
            "b": self.b,
        }
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: str) -> "BM25Index":
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        idx = cls(k1=payload.get("k1", 1.5), b=payload.get("b", 0.75))
        idx.chunks = payload["chunks"]
        idx.tf = [Counter(c) for c in payload["tf"]]
        idx.df = Counter(payload["df"])
        idx.idf = payload["idf"]
        idx.avgdl = payload["avgdl"]
        idx.meta = payload.get("signature", {})
        return idx


def build_or_load(kb_root: str, cache_path: str | None = None, force: bool = False):
    """加载知识库；文档没改动时直接读缓存。返回 (index, stats)。"""
    files = list(iter_files(kb_root))
    signature = {"__version__": INDEX_VERSION}
    for p in files:
        try:
            st = os.stat(p)
            signature[os.path.abspath(p)] = float(st.st_mtime) + st.st_size / 1e9
        except OSError:
            continue

    if cache_path and not force and os.path.exists(cache_path):
        try:
            idx = BM25Index.load(cache_path)
            if idx.meta == signature:
                return idx, {"documents": len({c["source"] for c in idx.chunks}),
                             "chunks": len(idx.chunks), "cached": True}
        except Exception:
            pass

    docs = load_documents(kb_root)
    chunks: List[Dict[str, str]] = []
    for doc in docs:
        chunks.extend(chunk_document(doc))
    idx = BM25Index.build(chunks)
    idx.meta = signature
    if cache_path:
        try:
            idx.save(cache_path, signature)
        except OSError:
            pass
    return idx, {"documents": len(docs), "chunks": len(chunks), "cached": False}
