# -*- coding: utf-8 -*-
"""
模型接入层：同一套接口，三种后端可切换。

- mock      本地抽取式回答，不联网、不花钱（工作坊里用来跑通流程）
- anthropic Claude 官方 Messages API（订阅绑定的 API Credits 可直接用）
- openai    OpenAI 兼容协议（DeepSeek / OpenAI / Ollama / vLLM 都行）
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Dict, List, Sequence, Tuple

from rag import split_sentences, tokenize

Message = Tuple[str, str]  # (role, content)


class LLMError(RuntimeError):
    """把底层报错翻译成用户能看懂的话。"""


SYSTEM_PROMPT = (
    "你是「本地知识库问答助手」。请严格依据下面给出的《资料》回答用户问题。\n"
    "规则：\n"
    "1. 只使用资料中的信息，不要编造；资料不足时明确说“资料中没有提到”，并指出缺什么。\n"
    "2. 回答用简体中文，先给结论，再分点说明，必要处用资料原文措辞。\n"
    "3. 引用资料时在句末标注编号，例如 [1]、[2]。\n"
    "4. 与问题无关的资料不要提。"
)


def build_prompt(question: str, contexts: Sequence[Dict[str, object]]) -> str:
    blocks = []
    for i, ctx in enumerate(contexts, 1):
        head = f"（{ctx['source']}" + (f" · {ctx['heading']}" if ctx.get("heading") else "") + "）"
        blocks.append(f"[{i}] {head}\n{ctx['text']}")
    material = "\n\n".join(blocks) if blocks else "（未检索到相关资料）"
    return f"《资料》\n{material}\n\n《问题》\n{question}"


# ---------------------------------------------------------------- Mock

def _clean_sentence(s: str) -> str:
    """把表格行、列表项整理成能读的句子，并去掉 Markdown 标记。"""
    s = s.strip()
    if s.startswith("|"):
        if not s.replace("|", "").replace("-", "").replace(":", "").strip():
            return ""
        cells = [c.strip() for c in s.strip("|").split("|") if c.strip()]
        return " ｜ ".join(cells)
    s = re.sub(r"^[-*+]\s+", "", s)
    s = re.sub(r"^\[[ xX]\]\s*", "", s)
    s = s.replace("**", "").replace("`", "")
    s = re.sub(r"^\*+|\*+$", "", s)
    return s.strip()


class MockProvider:
    """本地抽取式回答：从检索到的片段里挑与问题最相关的句子拼成答案。"""

    name = "mock"
    label = "本地 Mock（零费用，不调用大模型）"

    def answer(self, question: str, contexts: Sequence[Dict[str, object]],
               history: Sequence[Message] = ()) -> str:
        q_tokens = set(tokenize(question))
        # 检索片段在提示词里的编号（从 1 开始），与 answer 里的 [n] 对应
        pos = {int(c["id"]): i + 1 for i, c in enumerate(contexts)}
        ranked: List[Tuple[float, int, str]] = []
        for ctx in contexts:
            for sent in split_sentences(str(ctx["text"])):
                stripped = _clean_sentence(sent)
                if not stripped or stripped.startswith(("#", "|", ">", "```", "<!--")):
                    continue
                st = set(tokenize(stripped))
                if not st:
                    continue
                hit = len(q_tokens & st)
                if hit == 0:
                    continue
                ranked.append((hit / (len(q_tokens) ** 0.5 or 1), pos[int(ctx["id"])], stripped))
        if not ranked:
            return ("（本地 Mock 模式 · 未调用大模型）\n\n"
                    "在本地知识库里没有找到与这个问题直接相关的内容。\n"
                    "可以换个说法再问，或把相关文档放进知识库目录后重新建立索引。")

        ranked.sort(key=lambda x: (-x[0], x[1]))
        picked: List[Tuple[int, str]] = []
        seen = set()
        for _, cid, sent in ranked:
            key = sent[:24]
            if key in seen:
                continue
            seen.add(key)
            picked.append((cid, sent))
            if len(picked) >= 3:
                break
        picked.sort(key=lambda x: x[0])

        lines = ["（本地 Mock 模式 · 未调用大模型）", "", "根据本地资料，可以这样回答："]
        for cid, sent in picked:
            lines.append(f"- {sent} [{cid}]")
        lines.append("")
        lines.append("> 说明：Mock 模式只是把资料原文里最相关的句子摘出来，"
                     "用来验证检索链路是否打通；接上真实模型后回答会自然得多。")
        return "\n".join(lines)


# ---------------------------------------------------------------- HTTP 工具

def _post_json(url: str, payload: dict, headers: Dict[str, str], timeout: int = 90) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            raw = e.read().decode("utf-8", "ignore")
            data = json.loads(raw)
            detail = (data.get("error") or {}).get("message") or data.get("message") or raw
        except Exception:
            detail = str(e.reason)
        if e.code in (401, 403):
            raise LLMError(f"鉴权失败（HTTP {e.code}）：API Key 不对、没绑定或已过期。\n服务端返回：{detail}")
        if e.code == 429:
            raise LLMError(f"请求过于频繁或额度用尽（HTTP 429）。\n服务端返回：{detail}")
        if e.code == 404:
            raise LLMError(f"接口地址或模型名不存在（HTTP 404）：{url}\n服务端返回：{detail}")
        raise LLMError(f"调用失败（HTTP {e.code}）：{detail}")
    except urllib.error.URLError as e:
        raise LLMError(f"网络无法连接：{e.reason}\n如果在内网/国内环境，请检查代理设置或改用 Mock 模式。")
    except TimeoutError:
        raise LLMError("请求超时，请检查网络，或把 max_tokens 调小一点再试。")


def _trim_history(history: Sequence[Message], limit: int = 6) -> List[Message]:
    return list(history)[-limit:]


# ---------------------------------------------------------------- Anthropic

class AnthropicProvider:
    name = "anthropic"
    label = "Claude API"

    def __init__(self, api_key: str, model: str = "claude-sonnet-4-5",
                 max_tokens: int = 900, base_url: str = "https://api.anthropic.com",
                 temperature: float = 0.2):
        if not api_key:
            raise LLMError("没有找到 ANTHROPIC_API_KEY。请在 .env 或环境变量里配置，"
                           "或改用 --mode mock / --mode openai。")
        self.api_key = api_key
        self.model = model
        self.max_tokens = max_tokens
        self.base_url = base_url.rstrip("/")
        self.temperature = temperature

    def answer(self, question: str, contexts: Sequence[Dict[str, object]],
               history: Sequence[Message] = ()) -> str:
        messages = [{"role": r, "content": c} for r, c in _trim_history(history)]
        messages.append({"role": "user", "content": build_prompt(question, contexts)})
        payload = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "system": SYSTEM_PROMPT,
            "messages": messages,
        }
        data = _post_json(
            f"{self.base_url}/v1/messages",
            payload,
            {
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            },
        )
        parts = [b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"]
        text = "".join(parts).strip()
        if not text:
            raise LLMError(f"接口返回为空：{json.dumps(data, ensure_ascii=False)[:300]}")
        usage = data.get("usage") or {}
        if usage:
            text += f"\n\n`tokens: 输入 {usage.get('input_tokens','?')} / 输出 {usage.get('output_tokens','?')}`"
        return text


# ---------------------------------------------------------------- OpenAI 兼容

class OpenAIProvider:
    name = "openai"
    label = "OpenAI 兼容 API"

    def __init__(self, api_key: str, model: str = "deepseek-chat",
                 base_url: str = "https://api.deepseek.com/v1",
                 max_tokens: int = 900, temperature: float = 0.2):
        if not api_key:
            raise LLMError("没有找到 OPENAI_API_KEY（或 DEEPSEEK_API_KEY）。请在 .env 里配置，"
                           "或改用 --mode mock。")
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.max_tokens = max_tokens
        self.temperature = temperature

    def answer(self, question: str, contexts: Sequence[Dict[str, object]],
               history: Sequence[Message] = ()) -> str:
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        messages += [{"role": r, "content": c} for r, c in _trim_history(history)]
        messages.append({"role": "user", "content": build_prompt(question, contexts)})
        payload = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
        }
        data = _post_json(
            f"{self.base_url}/chat/completions",
            payload,
            {"Authorization": f"Bearer {self.api_key}"},
        )
        try:
            text = data["choices"][0]["message"]["content"].strip()
        except (KeyError, IndexError, TypeError):
            raise LLMError(f"接口返回格式异常：{json.dumps(data, ensure_ascii=False)[:300]}")
        if not text:
            raise LLMError("接口返回了空内容。")
        return text


# ---------------------------------------------------------------- 工厂

def _env(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return value.strip() if value else default


def create_provider(mode: str, settings: Dict[str, object]) -> object:
    """根据设置创建回答后端。settings 为 settings.json 的内容。"""
    mode = (mode or "mock").lower()
    if mode == "mock":
        return MockProvider()

    if mode == "anthropic":
        cfg = dict(settings.get("anthropic") or {})
        key = str(cfg.get("api_key") or "") or _env("ANTHROPIC_API_KEY")
        return AnthropicProvider(
            api_key=key,
            model=_env("ANTHROPIC_MODEL", str(cfg.get("model", "claude-sonnet-4-5"))),
            max_tokens=int(cfg.get("max_tokens", 900)),
            base_url=_env("ANTHROPIC_BASE_URL", str(cfg.get("base_url", "https://api.anthropic.com"))),
            temperature=float(cfg.get("temperature", 0.2)),
        )

    if mode == "openai":
        cfg = dict(settings.get("openai") or {})
        key = str(cfg.get("api_key") or "") or _env("OPENAI_API_KEY") or _env("DEEPSEEK_API_KEY")
        return OpenAIProvider(
            api_key=key,
            model=_env("OPENAI_MODEL", str(cfg.get("model", "deepseek-chat"))),
            base_url=_env("OPENAI_BASE_URL", str(cfg.get("base_url", "https://api.deepseek.com/v1"))),
            max_tokens=int(cfg.get("max_tokens", 900)),
            temperature=float(cfg.get("temperature", 0.2)),
        )

    raise LLMError(f"未知模式：{mode}（可选 mock / anthropic / openai）")


def load_env_file(path: str) -> None:
    """读取 .env（KEY=VALUE 逐行），不覆盖已存在的环境变量。"""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and v and k not in os.environ:
                os.environ[k] = v
