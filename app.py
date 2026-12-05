# -*- coding: utf-8 -*-
"""
本地知识库问答 Chatbot —— 主程序。

用法：
    python app.py                      # 命令行聊天
    python app.py --web                # 图形界面 http://127.0.0.1:8848
    python app.py --ask "问题"          # 只问一句

配置：data/settings.json（界面里改，自动保存）
知识库：data/kb/*.md（界面上传 Word/PDF/Excel 后自动转换到这里）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Sequence, Tuple

import convert
import repo as repomod
import settings as cfgmod
from llm import LLMError, create_provider, load_env_file
from rag import build_or_load

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MAX_UPLOAD = 120 * 1024 * 1024  # 单个文件上限 120MB


# ---------------------------------------------------------------- 控制台

def setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass


# ---------------------------------------------------------------- 核心

class Chatbot:
    def __init__(self, mode: str | None = None):
        cfgmod.ensure_dirs()
        self.settings = cfgmod.load_settings()
        if mode:
            self.settings["mode"] = mode
        self.kb_dir = cfgmod.KB_DIR
        self.lock = threading.Lock()
        self.top_k = int((self.settings.get("retrieval") or {}).get("top_k", 4))
        self.history: List[Tuple[str, str]] = []
        self.index, self.stats = self._build_index()
        self.provider, self.provider_error = self._make_provider()
        self.repo = self._make_repo()

    # ---- GitHub 仓库
    def _make_repo(self) -> repomod.RepoManager:
        gh = dict(self.settings.get("github") or {})
        return repomod.RepoManager(
            work_dir=BASE_DIR,
            repo_url=str(gh.get("repo_url") or ""),
            branch=str(gh.get("branch") or "main"),
            token=str(gh.get("token") or ""),
        )

    def repo_status(self) -> Dict[str, object]:
        try:
            info = self.repo.status()
        except repomod.GitError as e:
            info = {"is_repo": False, "ok": False, "error": str(e)}
        gh = self.settings.get("github") or {}
        info["repo_url"] = gh.get("repo_url", "")
        info["configured"] = bool(gh.get("repo_url"))
        info["auto_sync"] = bool(gh.get("auto_sync", True))
        return info

    def repo_pull(self) -> Dict[str, object]:
        self.repo = self._make_repo()
        result = self.repo.pull()
        self.reload_index()
        return {**result, "docs": self.stats["documents"], "chunks": self.stats["chunks"]}

    def repo_init(self) -> Dict[str, object]:
        self.repo = self._make_repo()
        detail = self.repo.init()
        return {"ok": True, "detail": detail, **self.repo_status()}

    def repo_publish(self) -> Dict[str, object]:
        self.repo = self._make_repo()
        result = self.repo.publish()
        return {**result, **self.repo_status()}

    # ---- 索引
    def _cache_path(self) -> str:
        tag = hashlib.md5(self.kb_dir.lower().encode("utf-8")).hexdigest()[:12]
        return os.path.join(cfgmod.CACHE_DIR, f"index-{tag}.json")

    def _build_index(self, force: bool = False):
        cfgmod.ensure_dirs()
        return build_or_load(self.kb_dir, cache_path=self._cache_path(), force=force)

    def reload_index(self) -> None:
        with self.lock:
            self.index, self.stats = self._build_index(force=True)

    # ---- 后端
    def _make_provider(self):
        mode = str(self.settings.get("mode", "mock")).lower()
        try:
            return create_provider(mode, self.settings), ""
        except LLMError as e:
            # 配置不全时退回 mock，界面上给提示，不让程序起不来
            return create_provider("mock", self.settings), str(e)

    def apply_settings(self, new_settings: Dict[str, object]) -> str:
        with self.lock:
            self.settings = new_settings
            self.top_k = int((new_settings.get("retrieval") or {}).get("top_k", 4))
            cfgmod.save_settings(new_settings)
            self.provider, self.provider_error = self._make_provider()
            self.repo = self._make_repo()
        return self.provider.label

    # ---- 问答
    def ask(self, question: str) -> Dict[str, object]:
        contexts = self.index.search(question, top_k=self.top_k)
        try:
            answer = self.provider.answer(question, contexts, self.history)
        except LLMError as e:
            answer = f"⚠ 调用失败：{e}"
        self.history.append(("user", question))
        self.history.append(("assistant", answer))
        self.history = self.history[-12:]
        sources = [
            {"n": i + 1, "source": c["source"], "heading": c.get("heading", ""),
             "score": c.get("score", 0)}
            for i, c in enumerate(contexts)
        ]
        if "没有找到与这个问题直接相关" in answer:
            sources = []
        return {"answer": answer, "sources": sources, "mode": self.provider.label}

    # ---- 知识库文件
    def list_kb(self) -> List[Dict[str, object]]:
        items = []
        for name in sorted(os.listdir(self.kb_dir)):
            if not name.lower().endswith((".md", ".markdown")):
                continue
            path = os.path.join(self.kb_dir, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            items.append({"name": name, "size": st.st_size, "mtime": int(st.st_mtime)})
        return items

    def delete_kb(self, name: str) -> Dict[str, object]:
        safe = os.path.basename(name)
        path = os.path.join(self.kb_dir, safe)
        removed = False
        if os.path.isfile(path):
            os.remove(path)
            removed = True

        sync = {"synced": False, "commit": "", "error": ""}
        gh = self.settings.get("github") or {}
        if removed and gh.get("auto_sync", True) and gh.get("repo_url"):
            try:
                self.repo = self._make_repo()
                res = self.repo.commit_and_push([path], f"docs(kb): 删除 {safe}")
                sync = {"synced": bool(res.get("pushed")), "commit": res.get("commit", ""), "error": ""}
            except Exception as e:
                sync = {"synced": False, "commit": "", "error": str(e)[:300]}

        self.reload_index()
        return {"ok": True, "removed": removed, "sync": sync}

    def add_document(self, filename: str, data: bytes) -> Dict[str, object]:
        """保存原始文件 → 转成 Markdown 放进 kb/ → 重建索引 → 提交到 GitHub。"""
        name = os.path.basename(filename.replace("\\", "/")).strip()
        if not name:
            raise ValueError("文件名为空")
        ext = os.path.splitext(name)[1].lower()
        if ext not in convert.SUPPORTED:
            raise ValueError(f"不支持 {ext or '该'} 格式；支持：" + "、".join(sorted(set(convert.SUPPORTED))))

        cfgmod.ensure_dirs()
        os.makedirs(self.kb_dir, exist_ok=True)
        original_path = os.path.join(cfgmod.UPLOAD_DIR, name)
        base, i = os.path.splitext(name)[0], 1
        while os.path.exists(original_path):
            original_path = os.path.join(cfgmod.UPLOAD_DIR, f"{base}-{i}{ext}")
            i += 1
        with open(original_path, "wb") as f:
            f.write(data)

        md_text, engine = convert.convert_to_markdown(original_path)

        md_name = os.path.splitext(os.path.basename(original_path))[0] + ".md"
        md_path = os.path.join(self.kb_dir, md_name)
        k = 1
        while os.path.exists(md_path):
            k += 1
            md_path = os.path.join(self.kb_dir, f"{os.path.splitext(md_name)[0]}-{k}.md")
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(md_text)

        self.reload_index()

        sync = {"synced": False, "commit": "", "error": ""}
        gh = self.settings.get("github") or {}
        if gh.get("auto_sync", True) and gh.get("repo_url"):
            try:
                self.repo = self._make_repo()
                if not self.repo.is_repo():
                    self.repo.init()
                res = self.repo.commit_and_push(
                    [md_path], f"docs(kb): 添加 {os.path.basename(md_path)}")
                sync = {"synced": bool(res.get("pushed")), "commit": res.get("commit", ""),
                        "error": ""}
            except Exception as e:  # 网络或权限问题：本地保留，界面提示
                sync = {"synced": False, "commit": "", "error": str(e)[:300]}

        note = ""
        if engine == "Windows OCR":
            note = "该 PDF 用系统 OCR 识别，可能有错字；安装 PyMuPDF 后转换质量更高。"

        return {
            "ok": True,
            "source": os.path.basename(original_path),
            "md": os.path.basename(md_path),
            "engine": engine,
            "chars": len(md_text),
            "note": note,
            "sync": sync,
            "docs": self.stats["documents"],
            "chunks": self.stats["chunks"],
        }


# ---------------------------------------------------------------- 命令行

BANNER = r"""
  ┌─────────────────────────────────────────────┐
  │   本地知识库问答 Chatbot · 规格驱动开发实战    │
  └─────────────────────────────────────────────┘
"""

HELP = """可用命令：
  /help            显示帮助
  /sources         查看上一次回答用到的资料片段
  /mode <m>        切换模式（mock / anthropic / openai）
  /kb              显示知识库目录与文件数
  /reload          重新扫描知识库并重建索引
  /history         清空对话历史
  /quit            退出
"""


def run_cli(bot: Chatbot) -> None:
    print(BANNER)
    print(f"  模式：{bot.provider.label}")
    if bot.provider_error:
        print(f"  ⚠ {bot.provider_error}")
        print("    已临时退回 Mock 模式，可在网页版「设置」里补全参数。")
    print(f"  知识库：{bot.kb_dir}")
    print(f"  文档 {bot.stats['documents']} 篇 / 片段 {bot.stats['chunks']} 个"
          + ("（读取缓存）" if bot.stats.get("cached") else "（已建索引）"))
    print("  输入问题开始，/help 查看命令\n")

    last_sources: List[Dict[str, object]] = []
    while True:
        try:
            question = input("你 > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n再见。")
            return
        if not question:
            continue
        if question.startswith("/"):
            cmd, _, arg = question[1:].partition(" ")
            cmd, arg = cmd.lower(), arg.strip()
            if cmd in ("quit", "exit", "q"):
                print("再见。")
                return
            if cmd == "help":
                print(HELP)
            elif cmd == "sources":
                if not last_sources:
                    print("（还没有记录）\n")
                else:
                    for s in last_sources:
                        print(f"  [{s['n']}] {s['source']} · {s['heading']}  (score {s['score']})")
                    print()
            elif cmd == "mode":
                if not arg:
                    print(f"当前模式：{bot.provider.label}\n")
                    continue
                bot.settings["mode"] = arg.lower()
                label = bot.apply_settings(bot.settings)
                print(f"已切换到：{label}\n")
            elif cmd == "kb":
                print(f"  目录：{bot.kb_dir}")
                for item in bot.list_kb():
                    print(f"  - {item['name']}  ({item['size']} 字节)")
                print()
            elif cmd == "reload":
                bot.reload_index()
                print(f"已重建索引：{bot.stats['documents']} 篇文档 / {bot.stats['chunks']} 个片段\n")
            elif cmd == "history":
                bot.history.clear()
                print("对话历史已清空\n")
            else:
                print("未知命令，/help 查看可用命令\n")
            continue

        result = bot.ask(question)
        last_sources = result["sources"]
        print(f"\n助手 > {result['answer']}\n")
        if last_sources:
            print("  参考：" + "；".join(f"[{s['n']}] {s['source']}" for s in last_sources[:4]))
        print()


# ---------------------------------------------------------------- 网页

WEB_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>本地知识库问答 Chatbot</title>
<style>
  :root{--bg:#f5f6f8;--card:#fff;--line:#e2e6ea;--ink:#1f2328;--muted:#6b7280;
        --brand:#1f3a5f;--accent:#0b6b53;--warn:#b42318;--soft:#eef2f7;}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--ink);
       font-family:"Microsoft YaHei","PingFang SC","Hiragino Sans",system-ui,sans-serif}
  header{background:var(--brand);color:#fff;padding:12px 18px;display:flex;align-items:center;
         justify-content:space-between;gap:10px;position:sticky;top:0;z-index:5}
  header h1{font-size:15.5px;margin:0;font-weight:600;letter-spacing:.3px;white-space:nowrap}
  .hbtn{background:rgba(255,255,255,.14);border:1px solid rgba(255,255,255,.22);color:#fff;
        padding:6px 12px;border-radius:8px;font-size:13px;cursor:pointer}
  .hbtn:hover{background:rgba(255,255,255,.24)}
  .badge{display:inline-block;padding:3px 9px;border-radius:999px;background:rgba(255,255,255,.16);
         font-size:11.5px;margin-right:6px;white-space:nowrap}
  main{max-width:920px;margin:0 auto;padding:16px 14px 132px}
  .msg{display:flex;gap:10px;margin:14px 0}
  .avatar{width:30px;height:30px;border-radius:50%;flex:0 0 30px;display:flex;align-items:center;
          justify-content:center;font-size:13px;color:#fff}
  .user .avatar{background:#5b6b82}.bot .avatar{background:var(--accent)}
  .bubble{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px;
          line-height:1.75;font-size:14.5px;white-space:pre-wrap;word-break:break-word;max-width:100%}
  .user .bubble{background:var(--soft);border-color:#dbe3ec}
  .sources{margin-top:8px;font-size:12px;color:var(--muted)}
  footer{position:fixed;bottom:0;left:0;right:0;background:rgba(245,246,248,.97);
         border-top:1px solid var(--line);padding:10px 14px}
  .composer{max-width:920px;margin:0 auto;display:flex;gap:10px}
  textarea{flex:1;resize:none;height:50px;padding:13px;font-size:14.5px;border:1px solid var(--line);
           border-radius:12px;font-family:inherit;background:#fff;outline:none}
  textarea:focus{border-color:#9fb4cc}
  .send{width:92px;border:0;border-radius:12px;background:var(--brand);color:#fff;font-size:14.5px;cursor:pointer}
  .send:disabled{opacity:.55;cursor:not-allowed}
  .hint{max-width:920px;margin:7px auto 0;font-size:11.5px;color:var(--muted);text-align:center}
  .mask{position:fixed;inset:0;background:rgba(15,23,42,.45);display:none;align-items:center;
        justify-content:center;padding:16px;z-index:20}
  .mask.show{display:flex}
  .dialog{background:#fff;border-radius:14px;width:min(720px,100%);max-height:88vh;overflow:auto;
          box-shadow:0 20px 60px rgba(0,0,0,.25)}
  .dialog h2{margin:0;padding:16px 20px;font-size:16px;border-bottom:1px solid var(--line);
             display:flex;justify-content:space-between;align-items:center}
  .dialog .body{padding:18px 20px}
  .dialog .foot{padding:14px 20px;border-top:1px solid var(--line);display:flex;justify-content:flex-end;gap:10px}
  .x{border:0;background:none;font-size:20px;color:var(--muted);cursor:pointer;line-height:1}
  .modes{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-bottom:16px}
  .mode{border:1.5px solid var(--line);border-radius:12px;padding:12px;cursor:pointer;background:#fff;text-align:left}
  .mode:hover{border-color:#b9c9da}
  .mode.on{border-color:var(--brand);background:#f7fafd;box-shadow:0 0 0 3px rgba(31,58,95,.08)}
  .mode b{display:block;font-size:13.5px;margin-bottom:4px}
  .mode span{font-size:11.5px;color:var(--muted);line-height:1.5}
  .field{margin:11px 0}
  .field label{display:block;font-size:12.5px;color:#414b56;margin-bottom:5px}
  .field input{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:9px;
               font-size:13.5px;font-family:inherit;outline:none}
  .field input:focus{border-color:#9fb4cc}
  .field .tip{font-size:11.5px;color:var(--muted);margin-top:4px;line-height:1.5}
  .row{display:grid;grid-template-columns:1fr 1fr;gap:12px}
  .kbpath{background:var(--soft);border:1px dashed #cbd5e1;border-radius:10px;padding:10px 12px;
          font-size:12px;color:#334155;word-break:break-all;margin-bottom:12px}
  .drop{border:1.5px dashed #b6c5d6;border-radius:12px;padding:22px;text-align:center;cursor:pointer;
        background:#fbfcfe;margin-bottom:12px}
  .drop.over{border-color:var(--accent);background:#f0f8f4}
  .drop b{font-size:14px}.drop p{margin:6px 0 0;font-size:12px;color:var(--muted)}
  .files{max-height:260px;overflow:auto;border:1px solid var(--line);border-radius:10px}
  .file{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:9px 12px;
        border-bottom:1px solid #f0f2f5;font-size:13px}
  .file:last-child{border-bottom:0}
  .file .meta{color:var(--muted);font-size:11.5px}
  .del{border:0;background:none;color:var(--warn);cursor:pointer;font-size:12px}
  .log{font-size:12.5px;margin-top:10px;line-height:1.7;max-height:150px;overflow:auto}
  .log .ok{color:#0b6b53}.log .err{color:var(--warn)}
  .stat{font-size:12px;color:var(--muted);margin-top:10px}
  .sep{display:flex;align-items:center;gap:10px;margin:20px 0 12px;color:#334155;font-size:13px}
  .sep::before,.sep::after{content:"";flex:1;height:1px;background:var(--line)}
  .sep span{white-space:nowrap;font-weight:600}
  .chk{display:flex;align-items:center;gap:8px;font-size:13px;color:#334155}
  .chk input{width:16px;height:16px}
  .repo{border:1px solid var(--line);border-radius:12px;padding:12px;background:#fbfcfe;margin-bottom:12px;
        display:flex;justify-content:space-between;gap:12px;align-items:center;flex-wrap:wrap}
  .repoInfo{font-size:13px;min-width:220px;flex:1}
  .repoInfo .meta{display:block;color:var(--muted);font-size:11.5px;margin-top:4px;line-height:1.6;word-break:break-all}
  .repoActions{display:flex;gap:8px}
  .btn{background:var(--brand);color:#fff;border:0;padding:9px 16px;border-radius:9px;font-size:13.5px;cursor:pointer}
  .btn.ghost{background:#fff;color:#334155;border:1px solid var(--line)}
  .btn:disabled{opacity:.55;cursor:not-allowed}
  @media(max-width:560px){.modes{grid-template-columns:1fr}.row{grid-template-columns:1fr}}
</style>
</head>
<body>
<header>
  <h1>本地知识库问答 Chatbot</h1>
  <div style="display:flex;align-items:center;gap:8px">
    <span class="badge" id="modeBadge">…</span>
    <button class="hbtn" onclick="openSettings()">设置</button>
    <button class="hbtn" onclick="openKb()">知识库</button>
  </div>
</header>
<main id="main"></main>
<footer>
  <div class="composer">
    <textarea id="q" placeholder="问点什么…（Enter 发送，Shift+Enter 换行）"></textarea>
    <button class="send" id="send">发送</button>
  </div>
  <div class="hint" id="footHint">回答只来自本地知识库</div>
</footer>

<div class="mask" id="settingsMask">
  <div class="dialog">
    <h2>回答模式 <button class="x" onclick="closeMask('settingsMask')">×</button></h2>
    <div class="body">
      <div class="modes">
        <div class="mode" data-mode="mock" onclick="pickMode('mock')">
          <b>本地 Mock</b><span>零费用、不联网<br>只检索并摘录原文<br>用于跑通流程</span>
        </div>
        <div class="mode" data-mode="anthropic" onclick="pickMode('anthropic')">
          <b>Claude API</b><span>Anthropic 官方接口<br>订阅附带的 API Credits 可用<br>回答最自然</span>
        </div>
        <div class="mode" data-mode="openai" onclick="pickMode('openai')">
          <b>OpenAI 兼容</b><span>DeepSeek / OpenAI / Ollama<br>自填 Base URL<br>可全本地运行</span>
        </div>
      </div>

      <div id="panel-mock" class="panel">
        <div class="field"><div class="tip">当前模式不调用任何大模型，完全离线，适合工作坊演示或断网环境。切到其它模式后，回答会由模型组织。</div></div>
      </div>

      <div id="panel-anthropic" class="panel" style="display:none">
        <div class="field"><label>API Key</label>
          <input id="anthropic_key" type="password" placeholder="sk-ant-…（留空表示不修改）">
          <div class="tip" id="anthropic_keyTip">可在 claude.ai 后台生成；订阅绑定的额度会从 API Credits 里扣。</div></div>
        <div class="row">
          <div class="field"><label>Base URL</label><input id="anthropic_base_url" placeholder="https://api.anthropic.com"></div>
          <div class="field"><label>模型</label><input id="anthropic_model" placeholder="claude-sonnet-4-5"></div>
        </div>
        <div class="row">
          <div class="field"><label>最大输出 tokens</label><input id="anthropic_max_tokens" type="number" min="64" max="8192"></div>
          <div class="field"><label>温度</label><input id="anthropic_temperature" type="number" step="0.1" min="0" max="1"></div>
        </div>
      </div>

      <div id="panel-openai" class="panel" style="display:none">
        <div class="field"><label>API Key</label>
          <input id="openai_key" type="password" placeholder="sk-…（本地 Ollama 可填 ollama）">
          <div class="tip" id="openai_keyTip">DeepSeek / OpenAI / vLLM / Ollama 都走这一套协议。</div></div>
        <div class="row">
          <div class="field"><label>Base URL</label><input id="openai_base_url" placeholder="https://api.deepseek.com/v1"></div>
          <div class="field"><label>模型</label><input id="openai_model" placeholder="deepseek-chat"></div>
        </div>
        <div class="row">
          <div class="field"><label>最大输出 tokens</label><input id="openai_max_tokens" type="number" min="64" max="8192"></div>
          <div class="field"><label>温度</label><input id="openai_temperature" type="number" step="0.1" min="0" max="1"></div>
        </div>
        <div class="field"><div class="tip">本地 Ollama 示例：Base URL 填 <code>http://127.0.0.1:11434/v1</code>，模型填 <code>qwen2.5</code>，Key 填 <code>ollama</code>。</div></div>
      </div>

      <div class="sep"><span>知识库仓库（GitHub）</span></div>
      <div class="field"><label>仓库地址</label>
        <input id="gh_repo_url" placeholder="https://github.com/chunyuhan0618-svg/AI-Dev-Chatbot">
        <div class="tip">知识库的 Markdown 会提交到这个仓库的 <code>kb/</code> 目录，其他人 clone 即可拿到同样的知识库。</div></div>
      <div class="row">
        <div class="field"><label>分支</label><input id="gh_branch" placeholder="main"></div>
        <div class="field"><label>访问令牌（可选）</label>
          <input id="gh_token" type="password" placeholder="ghp_…（公开仓库可留空）">
        </div>
      </div>
      <div class="field"><label class="chk"><input type="checkbox" id="gh_auto" checked> 上传文档后自动提交并推送</label>
        <div class="tip">令牌只保存在本机 <code>data/settings.json</code>，不会写进 .git/config。</div></div>

      <div class="log" id="settingsLog"></div>
    </div>
    <div class="foot">
      <button class="btn ghost" onclick="testConn()">测试连接</button>
      <button class="btn" id="saveSettings" onclick="saveSettings()">保存并应用</button>
    </div>
  </div>
</div>

<div class="mask" id="kbMask">
  <div class="dialog">
    <h2>知识库 <button class="x" onclick="closeMask('kbMask')">×</button></h2>
    <div class="body">
      <div class="repo" id="repoBar">
        <div class="repoInfo">
          <b id="repoName">GitHub 仓库</b>
          <span class="meta" id="repoMeta"></span>
        </div>
        <div class="repoActions">
          <button class="btn ghost" onclick="pullRepo()">拉取最新</button>
          <button class="btn ghost" onclick="publishRepo()">发布到 GitHub</button>
        </div>
      </div>
      <div class="kbpath">本地目录：<span id="kbDir">…</span>
        <button class="btn ghost" style="padding:4px 10px;font-size:12px;margin-left:8px" onclick="openFolder()">打开文件夹</button>
      </div>
      <div class="drop" id="drop">
        <b>点击选择文件，或把文件拖到这里</b>
        <p>Word / PDF / Excel / PPT / Markdown / TXT / CSV，自动转成 Markdown 存进知识库</p>
      </div>
      <input type="file" id="fileInput" multiple style="display:none"
             accept=".md,.markdown,.txt,.docx,.pdf,.xlsx,.xlsm,.pptx,.csv,.html,.htm">
      <div class="files" id="fileList"></div>
      <div class="stat" id="kbStat"></div>
      <div class="log" id="kbLog"></div>
    </div>
    <div class="foot">
      <button class="btn ghost" onclick="rebuild()">重建索引</button>
      <button class="btn" onclick="closeMask('kbMask')">完成</button>
    </div>
  </div>
</div>

<script>
const main = document.getElementById('main');
const q = document.getElementById('q');
const sendBtn = document.getElementById('send');
let history = [];
let state = null;
let currentMode = 'mock';

function add(role, text, sources) {
  const wrap = document.createElement('div');
  wrap.className = 'msg ' + role;
  const av = document.createElement('div');
  av.className = 'avatar';
  av.textContent = role === 'user' ? '我' : 'AI';
  const bubble = document.createElement('div');
  bubble.className = 'bubble';
  bubble.textContent = text;
  if (sources && sources.length) {
    const s = document.createElement('div');
    s.className = 'sources';
    s.textContent = '参考：' + sources.map(x => `[${x.n}] ${x.source}`).join('  ');
    bubble.appendChild(s);
  }
  wrap.append(av, bubble);
  main.appendChild(wrap);
  window.scrollTo(0, document.body.scrollHeight);
}

async function refreshState() {
  const r = await fetch('/api/state');
  state = await r.json();
  document.getElementById('modeBadge').textContent = state.modeLabel;
  document.getElementById('kbDir').textContent = state.kb.dir;
  document.getElementById('footHint').textContent =
    `回答只来自本地知识库 · 文档 ${state.kb.documents} 篇 / 片段 ${state.kb.chunks} 个`;
  renderFiles(state.kb.files);
  renderRepo(state.repo);
  fillSettings(state.settings);
  return state;
}

/* ---------------- GitHub 仓库 ---------------- */
function renderRepo(repo) {
  const name = document.getElementById('repoName');
  const meta = document.getElementById('repoMeta');
  if (!repo || !repo.configured) {
    name.textContent = '未配置 GitHub 仓库';
    meta.textContent = '在「设置」里填写仓库地址后，知识库会自动提交到 GitHub';
    return;
  }
  name.textContent = repo.repo_url || '';
  const bits = [];
  if (!repo.is_repo) {
    bits.push('尚未初始化（点「发布到 GitHub」完成首次推送）');
  } else {
    bits.push('分支 ' + (repo.branch || 'main'));
    if (repo.last_commit) bits.push('最新提交 ' + repo.last_commit);
    if (repo.dirty) bits.push(repo.dirty + ' 个文件未提交');
    else bits.push('工作区干净');
    if (repo.ahead) bits.push('领先远端 ' + repo.ahead);
    if (repo.behind) bits.push('落后远端 ' + repo.behind);
  }
  if (repo.error) bits.push('⚠ ' + repo.error);
  meta.textContent = bits.join(' · ');
}

async function pullRepo() {
  const log = document.getElementById('kbLog');
  log.innerHTML = '<span style="color:#6b7280">正在拉取…</span>';
  try {
    const r = await fetch('/api/repo/pull', {method: 'POST'});
    const d = await r.json();
    if (d.ok) {
      log.innerHTML = `<span class="ok">${escapeHtml(d.detail || '已是最新')}　本地 ${d.docs} 篇 / ${d.chunks} 片段</span>`;
    } else {
      log.innerHTML = `<span class="err">拉取失败：${escapeHtml(d.error || '')}</span>`;
    }
  } catch (e) {
    log.innerHTML = `<span class="err">拉取失败：${escapeHtml(e)}</span>`;
  }
  await refreshState();
}

async function publishRepo() {
  const log = document.getElementById('kbLog');
  if (!confirm('把当前项目与 kb/ 目录提交并推送到 GitHub 仓库？')) return;
  log.innerHTML = '<span style="color:#6b7280">正在提交并推送…</span>';
  try {
    const r = await fetch('/api/repo/publish', {method: 'POST'});
    const d = await r.json();
    if (d.ok) {
      log.innerHTML = `<span class="ok">发布成功：${escapeHtml(d.detail || '')}</span>`;
    } else {
      log.innerHTML = `<span class="err">发布失败：${escapeHtml(d.error || '')}</span>`;
    }
  } catch (e) {
    log.innerHTML = `<span class="err">发布失败：${escapeHtml(e)}</span>`;
  }
  await refreshState();
}

/* ---------------- 设置 ---------------- */
function pickMode(mode) {
  currentMode = mode;
  document.querySelectorAll('.mode').forEach(el => el.classList.toggle('on', el.dataset.mode === mode));
  ['mock', 'anthropic', 'openai'].forEach(m => {
    document.getElementById('panel-' + m).style.display = (m === mode) ? '' : 'none';
  });
}

function fillSettings(s) {
  currentMode = s.mode;
  pickMode(s.mode);
  const gh = s.github || {};
  document.getElementById('gh_repo_url').value = gh.repo_url || '';
  document.getElementById('gh_branch').value = gh.branch || 'main';
  document.getElementById('gh_auto').checked = gh.auto_sync !== false;
  const gt = document.getElementById('gh_token');
  gt.value = '';
  gt.placeholder = gh.has_token ? ('已保存 ' + gh.token_hint + '（留空表示不修改）') : 'ghp_…（公开仓库可留空）';
  for (const key of ['anthropic', 'openai']) {
    const c = s[key] || {};
    document.getElementById(key + '_base_url').value = c.base_url || '';
    document.getElementById(key + '_model').value = c.model || '';
    document.getElementById(key + '_max_tokens').value = c.max_tokens || 900;
    document.getElementById(key + '_temperature').value = c.temperature ?? 0.2;
    const ki = document.getElementById(key + '_key');
    ki.value = '';
    ki.placeholder = c.has_key ? ('已保存 ' + c.key_hint + '（留空表示不修改）') : '未配置';
    document.getElementById(key + '_keyTip').textContent =
      (key === 'anthropic' ? '可在 claude.ai 后台生成；订阅绑定的额度会从 API Credits 里扣。'
                           : 'DeepSeek / OpenAI / vLLM / Ollama 都走这一套协议。')
      + (c.has_key ? '' : ' 当前未填 Key，保存后会提示。');
  }
}

function collectSettings() {
  const out = {mode: currentMode, retrieval: {top_k: state?.settings?.retrieval?.top_k || 4}};
  out.github = {
    repo_url: document.getElementById('gh_repo_url').value.trim(),
    branch: document.getElementById('gh_branch').value.trim() || 'main',
    token: document.getElementById('gh_token').value.trim(),
    auto_sync: document.getElementById('gh_auto').checked,
  };
  for (const key of ['anthropic', 'openai']) {
    const saved = (state && state.settings[key]) || {};
    out[key] = {
      api_key: document.getElementById(key + '_key').value.trim() || saved.api_key_keep || '',
      base_url: document.getElementById(key + '_base_url').value.trim(),
      model: document.getElementById(key + '_model').value.trim(),
      max_tokens: parseInt(document.getElementById(key + '_max_tokens').value || '900', 10),
      temperature: parseFloat(document.getElementById(key + '_temperature').value || '0.2'),
    };
  }
  return out;
}

async function saveSettings() {
  const log = document.getElementById('settingsLog');
  log.innerHTML = '<span style="color:#6b7280">保存中…</span>';
  const payload = collectSettings();
  const r = await fetch('/api/settings', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload)
  });
  const d = await r.json();
  if (d.ok) {
    log.innerHTML = `<span class="ok">已保存并生效：${escapeHtml(d.modeLabel)}</span>` +
      (d.warning ? `<br><span class="err">${escapeHtml(d.warning)}</span>` : '');
    await refreshState();
  } else {
    log.innerHTML = `<span class="err">${escapeHtml(d.error || '保存失败')}</span>`;
  }
}

async function testConn() {
  const log = document.getElementById('settingsLog');
  log.innerHTML = '<span style="color:#6b7280">正在测试…</span>';
  const r = await fetch('/api/test', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(collectSettings())
  });
  const d = await r.json();
  log.innerHTML = d.ok ? `<span class="ok">连接成功：${escapeHtml(d.detail || '')}</span>`
                       : `<span class="err">连接失败：${escapeHtml(d.error || '')}</span>`;
}

/* ---------------- 知识库 ---------------- */
function renderFiles(files) {
  const box = document.getElementById('fileList');
  box.innerHTML = '';
  if (!files.length) {
    box.innerHTML = '<div class="file" style="color:#6b7280">还没有文档，先上传一份试试</div>';
    return;
  }
  for (const f of files) {
    const row = document.createElement('div');
    row.className = 'file';
    row.innerHTML = `<div>${escapeHtml(f.name)}<div class="meta">${fmtSize(f.size)}</div></div>`;
    const btn = document.createElement('button');
    btn.className = 'del';
    btn.textContent = '删除';
    btn.onclick = () => delFile(f.name);
    row.appendChild(btn);
    box.appendChild(row);
  }
  document.getElementById('kbStat').textContent =
    `当前 ${state.kb.documents} 篇文档 / ${state.kb.chunks} 个片段`;
}

async function delFile(name) {
  if (!confirm('删除「' + name + '」？')) return;
  await fetch('/api/kb/delete', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name})});
  await refreshState();
}

async function rebuild() {
  const log = document.getElementById('kbLog');
  log.innerHTML = '<span style="color:#6b7280">重建中…</span>';
  const r = await fetch('/api/kb/rebuild', {method: 'POST'});
  const d = await r.json();
  log.innerHTML = `<span class="ok">已重建：${d.documents} 篇 / ${d.chunks} 个片段</span>`;
  await refreshState();
}

async function uploadFiles(files) {
  const log = document.getElementById('kbLog');
  log.innerHTML = '';
  for (const file of files) {
    const line = document.createElement('div');
    line.textContent = `正在处理：${file.name} …`;
    log.appendChild(line);
    try {
      const resp = await fetch('/api/kb/upload', {
        method: 'POST',
        headers: {'Content-Type': 'application/octet-stream',
                  'X-Filename': encodeURIComponent(file.name)},
        body: file
      });
      const d = await resp.json();
      if (d.ok) {
        line.className = 'ok';
        let extra = '';
        if (d.sync && d.sync.synced) extra = ` · 已推送到 GitHub（${d.sync.commit}）`;
        else if (d.sync && d.sync.error) extra = ` · 未推送：${d.sync.error}`;
        line.textContent = `✓ ${file.name} → ${d.md}（${d.engine}，${d.chars} 字）${extra}`;
      } else {
        line.className = 'err';
        line.textContent = `✗ ${file.name}：${d.error}`;
      }
    } catch (e) {
      line.className = 'err';
      line.textContent = `✗ ${file.name}：${e}`;
    }
    await refreshState();
  }
}

/* ---------------- 通用 ---------------- */
function escapeHtml(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmtSize(n) {
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
  return (n / 1024 / 1024).toFixed(1) + ' MB';
}
function openSettings() {
  document.getElementById('settingsMask').classList.add('show');
  document.getElementById('settingsLog').innerHTML = '';
}
function openKb() {
  document.getElementById('kbMask').classList.add('show');
  document.getElementById('kbLog').innerHTML = '';
  refreshState();
}
function closeMask(id) { document.getElementById(id).classList.remove('show'); }
async function openFolder() {
  await fetch('/api/kb/open', {method: 'POST'});
}

/* ---------------- 聊天 ---------------- */
async function ask() {
  const text = q.value.trim();
  if (!text) return;
  q.value = '';
  add('user', text);
  sendBtn.disabled = true;
  const pending = document.createElement('div');
  pending.className = 'msg bot';
  pending.innerHTML = '<div class="avatar">AI</div><div class="bubble">思考中…</div>';
  main.appendChild(pending);
  window.scrollTo(0, document.body.scrollHeight);
  try {
    const r = await fetch('/api/chat', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({message: text, history})
    });
    const d = await r.json();
    pending.remove();
    if (d.error) { add('bot', '⚠ ' + d.error); }
    else {
      add('bot', d.answer, d.sources);
      history.push({role: 'user', content: text});
      history.push({role: 'assistant', content: d.answer});
      history = history.slice(-8);
    }
  } catch (e) {
    pending.remove();
    add('bot', '⚠ 请求失败：' + e);
  } finally {
    sendBtn.disabled = false;
    q.focus();
  }
}

sendBtn.onclick = ask;
q.addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); ask(); }
});
document.getElementById('drop').onclick = () => document.getElementById('fileInput').click();
document.getElementById('fileInput').onchange = e => {
  uploadFiles(Array.from(e.target.files)); e.target.value = '';
};
['dragenter', 'dragover'].forEach(t => document.getElementById('drop').addEventListener(t, e => {
  e.preventDefault(); document.getElementById('drop').classList.add('over');
}));
['dragleave', 'drop'].forEach(t => document.getElementById('drop').addEventListener(t, e => {
  e.preventDefault(); document.getElementById('drop').classList.remove('over');
}));
document.getElementById('drop').addEventListener('drop', e => {
  const files = Array.from(e.dataTransfer.files || []);
  if (files.length) uploadFiles(files);
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') document.querySelectorAll('.mask.show').forEach(m => m.classList.remove('show'));
});

(async function init() {
  const s = await refreshState();
  add('bot', '你好，我是本地知识库问答助手。\n可以直接提问，也可以点右上角「设置」切换回答模式、「知识库」上传自己的文档。');
})().catch(e => add('bot', '⚠ 初始化失败：' + e));
</script>
</body>
</html>
"""


def make_handler(bot: Chatbot):
    class Handler(BaseHTTPRequestHandler):
        server_version = "LocalKBChatbot/2.0"

        def log_message(self, fmt, *args):
            pass

        # --- helpers
        def _send(self, code: int, payload, ctype: str = "application/json; charset=utf-8"):
            if isinstance(payload, (dict, list)):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            elif isinstance(payload, str):
                body = payload.encode("utf-8")
            else:
                body = payload
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json_body(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            if not length:
                return {}
            raw = self.rfile.read(length)
            try:
                return json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                return {}

        # --- GET
        def do_GET(self):  # noqa: N802
            if self.path in ("/", "/index.html"):
                self._send(200, WEB_PAGE, "text/html; charset=utf-8")
            elif self.path == "/api/state":
                self._send(200, self._state())
            else:
                self._send(404, {"error": "not found"})

        # --- POST
        def do_POST(self):  # noqa: N802
            try:
                if self.path == "/api/chat":
                    self._chat()
                elif self.path == "/api/settings":
                    self._save_settings()
                elif self.path == "/api/test":
                    self._test()
                elif self.path == "/api/kb/upload":
                    self._upload()
                elif self.path == "/api/kb/delete":
                    self._delete()
                elif self.path == "/api/kb/rebuild":
                    bot.reload_index()
                    self._send(200, {"ok": True, **bot.stats})
                elif self.path == "/api/kb/open":
                    self._open_folder()
                elif self.path == "/api/repo/status":
                    self._send(200, bot.repo_status())
                elif self.path == "/api/repo/pull":
                    self._send(200, bot.repo_pull())
                elif self.path == "/api/repo/init":
                    self._send(200, bot.repo_init())
                elif self.path == "/api/repo/publish":
                    self._send(200, bot.repo_publish())
                else:
                    self._send(404, {"error": "not found"})
            except Exception as e:  # 兜底
                self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})

        # --- 具体接口
        def _state(self) -> dict:
            return {
                "modeLabel": bot.provider.label,
                "settings": cfgmod.public_settings(bot.settings),
                "kb": {
                    "dir": bot.kb_dir,
                    "documents": bot.stats["documents"],
                    "chunks": bot.stats["chunks"],
                    "files": bot.list_kb(),
                },
                "repo": bot.repo_status(),
                "libs": convert.lib_status(),
                "supported": sorted(set(convert.SUPPORTED)),
                "warning": bot.provider_error,
            }

        def _chat(self):
            payload = self._json_body()
            question = str(payload.get("message", "")).strip()
            if not question:
                self._send(400, {"error": "问题不能为空"})
                return
            bot.history = [(m["role"], m["content"]) for m in payload.get("history", [])][-10:]
            self._send(200, bot.ask(question))

        def _save_settings(self):
            payload = self._json_body()
            mode = str(payload.get("mode", "mock")).lower()
            if mode not in ("mock", "anthropic", "openai"):
                self._send(400, {"ok": False, "error": "模式不正确"})
                return
            settings = cfgmod.load_settings()
            settings["mode"] = mode

            gh_in = dict(payload.get("github") or {})
            if gh_in:
                gh = dict(settings.get("github") or {})
                if str(gh_in.get("repo_url", "")).strip():
                    gh["repo_url"] = str(gh_in["repo_url"]).strip()
                if str(gh_in.get("branch", "")).strip():
                    gh["branch"] = str(gh_in["branch"]).strip()
                token = str(gh_in.get("token", "")).strip()
                if token:
                    gh["token"] = token
                if "auto_sync" in gh_in:
                    gh["auto_sync"] = bool(gh_in["auto_sync"])
                settings["github"] = gh

            for key in ("anthropic", "openai"):
                incoming = dict(payload.get(key) or {})
                if not str(incoming.get("api_key", "")).strip():
                    incoming["api_key"] = settings[key].get("api_key", "")
                settings[key] = {
                    "api_key": str(incoming.get("api_key", "")).strip(),
                    "base_url": str(incoming.get("base_url", "")).strip() or settings[key]["base_url"],
                    "model": str(incoming.get("model", "")).strip() or settings[key]["model"],
                    "max_tokens": int(incoming.get("max_tokens", 900) or 900),
                    "temperature": float(incoming.get("temperature", 0.2) or 0.2),
                }
            label = bot.apply_settings(settings)
            warning = bot.provider_error
            self._send(200, {"ok": True, "modeLabel": label, "warning": warning})

        def _test(self):
            payload = self._json_body()
            mode = str(payload.get("mode", "mock")).lower()
            if mode == "mock":
                self._send(200, {"ok": True, "detail": "Mock 模式无需连接"})
                return
            merged = cfgmod.load_settings()
            merged["mode"] = mode
            for key in ("anthropic", "openai"):
                incoming = dict(payload.get(key) or {})
                if str(incoming.get("api_key", "")).strip():
                    merged[key]["api_key"] = str(incoming["api_key"]).strip()
                for field in ("base_url", "model"):
                    if str(incoming.get(field, "")).strip():
                        merged[key][field] = str(incoming[field]).strip()
            try:
                provider = create_provider(mode, merged)
                answer = provider.answer("请回复“连接正常”四个字。", [])
                self._send(200, {"ok": True, "detail": (answer or "")[:80]})
            except Exception as e:
                self._send(200, {"ok": False, "error": str(e)[:400]})

        def _upload(self):
            raw_name = self.headers.get("X-Filename", "")
            name = urllib.parse.unquote(raw_name) if raw_name else ""
            length = int(self.headers.get("Content-Length", "0"))
            if not name:
                self._send(400, {"ok": False, "error": "缺少文件名"})
                return
            if length <= 0:
                self._send(400, {"ok": False, "error": "文件为空"})
                return
            if length > MAX_UPLOAD:
                self._send(400, {"ok": False, "error": "文件超过 120MB 限制"})
                return
            data = self.rfile.read(length)
            try:
                result = bot.add_document(name, data)
                self._send(200, result)
            except Exception as e:
                self._send(200, {"ok": False, "error": str(e)[:500]})

        def _delete(self):
            payload = self._json_body()
            name = str(payload.get("name", "")).strip()
            if not name:
                self._send(400, {"ok": False, "error": "缺少文件名"})
                return
            result = bot.delete_kb(name)
            self._send(200, {**result, "docs": bot.stats["documents"], "chunks": bot.stats["chunks"]})

        def _open_folder(self):
            path = bot.kb_dir
            try:
                if os.name == "nt":
                    os.startfile(path)  # type: ignore[attr-defined]
                elif sys.platform == "darwin":
                    os.system(f'open "{path}"')
                else:
                    os.system(f'xdg-open "{path}"')
                self._send(200, {"ok": True, "path": path})
            except Exception as e:
                self._send(200, {"ok": False, "error": str(e)})

    return Handler


def run_web(bot: Chatbot, port: int) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(bot))
    url = f"http://127.0.0.1:{port}"
    print(BANNER)
    print(f"  模式：{bot.provider.label}")
    if bot.provider_error:
        print(f"  ⚠ {bot.provider_error}")
    print(f"  知识库：{bot.kb_dir}（{bot.stats['documents']} 篇 / {bot.stats['chunks']} 个片段）")
    print(f"  已打开浏览器：{url}")
    print("  按 Ctrl+C 停止\n")
    try:
        if os.environ.get("CHATBOT_NO_BROWSER") != "1":
            import webbrowser
            threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    except Exception:
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()


# ---------------------------------------------------------------- 入口

def main(argv: Sequence[str] | None = None) -> int:
    setup_console()
    cfgmod.ensure_dirs()
    os.makedirs(cfgmod.KB_DIR, exist_ok=True)
    load_env_file(os.path.join(BASE_DIR, ".env"))

    parser = argparse.ArgumentParser(description="本地知识库问答 Chatbot")
    parser.add_argument("--mode", choices=["mock", "anthropic", "openai"], default=None)
    parser.add_argument("--kb", default=None, help="自定义知识库目录（默认仓库里的 kb/）")
    parser.add_argument("--ask", default=None, help="只问一句就退出")
    parser.add_argument("--web", action="store_true", help="启动网页界面")
    parser.add_argument("--port", type=int, default=8848)
    parser.add_argument("--reindex", action="store_true")
    parser.add_argument("--repo-status", action="store_true", help="查看 GitHub 仓库同步状态")
    parser.add_argument("--repo-pull", action="store_true", help="从 GitHub 拉取知识库更新")
    parser.add_argument("--repo-publish", action="store_true", help="把项目与知识库提交并推送到 GitHub")
    args = parser.parse_args(argv)

    bot = Chatbot(mode=args.mode)
    if args.kb:
        bot.kb_dir = os.path.abspath(args.kb)
        os.makedirs(bot.kb_dir, exist_ok=True)
        bot.reload_index()
    if args.reindex:
        bot.reload_index()

    if args.repo_status:
        info = bot.repo_status()
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    if args.repo_pull:
        try:
            print(bot.repo_pull().get("detail", "已拉取"))
            print(f"文档 {bot.stats['documents']} 篇 / 片段 {bot.stats['chunks']} 个")
        except Exception as e:
            print(f"拉取失败：{e}")
            return 1
        return 0
    if args.repo_publish:
        try:
            result = bot.repo_publish()
            print(result.get("detail", "已推送"))
        except Exception as e:
            print(f"发布失败：{e}")
            return 1
        return 0

    if args.ask:
        result = bot.ask(args.ask)
        print(result["answer"])
        if result["sources"]:
            print("\n参考：" + "；".join(f"[{s['n']}] {s['source']}" for s in result["sources"]))
        return 0

    if args.web:
        run_web(bot, args.port)
    else:
        run_cli(bot)
    return 0


if __name__ == "__main__":
    sys.exit(main())
