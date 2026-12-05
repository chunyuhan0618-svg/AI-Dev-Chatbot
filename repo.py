# -*- coding: utf-8 -*-
"""
GitHub 仓库操作：把知识库（Markdown）真正提交到指定仓库。

设计要点：
- 只用 git 命令行，不引入第三方库；
- Token 不写进 .git/config，只在 push/pull 时临时拼进 URL；
- 所有命令都禁用交互式提示，避免在服务里卡死；
- 网络失败时返回清晰错误，不影响本地使用。
"""
from __future__ import annotations

import os
import re
import subprocess
from typing import Dict, List, Optional, Sequence, Tuple


class GitError(RuntimeError):
    pass


def _run(args: Sequence[str], cwd: str, timeout: int = 120) -> Tuple[int, str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"       # 不要弹账号密码
    env["GIT_ASKPASS"] = "echo"
    env["GCM_INTERACTIVE"] = "never"
    env.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        proc = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True,
            timeout=timeout, env=env, encoding="utf-8", errors="replace",
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except FileNotFoundError:
        raise GitError("没有找到 git 命令，请先安装 Git：https://git-scm.com/downloads")
    except subprocess.TimeoutExpired:
        raise GitError("git 操作超时（可能是网络问题或仓库太大）")


def parse_owner_repo(url: str) -> Tuple[str, str]:
    """从各种 GitHub 地址里抽出 owner/repo。

    支持 https://github.com/o/r.git、git@github.com:o/r.git、o/r 等写法。
    """
    url = (url or "").strip()
    m = re.search(r"github\.com[:/]+([^/]+)/([^/]+?)(?:\.git)?/?$", url)
    if m:
        return m.group(1), m.group(2)
    m = re.match(r"^([\w.-]+)/([\w.-]+?)(?:\.git)?$", url)
    if m:
        return m.group(1), m.group(2)
    raise GitError(f"无法识别的仓库地址：{url}")


def normalize_url(url: str) -> str:
    if not is_github(url):
        return (url or "").strip()
    owner, repo = parse_owner_repo(url)
    return f"https://github.com/{owner}/{repo}.git"


def is_github(url: str) -> bool:
    return "github.com" in (url or "").lower()


def auth_url(url: str, token: str) -> str:
    """把 token 拼进 HTTPS 地址；没有 token 或用其它地址时原样返回。"""
    if not token or not is_github(url):
        return url
    owner, repo = parse_owner_repo(url)
    return f"https://x-access-token:{token}@github.com/{owner}/{repo}.git"


class RepoManager:
    def __init__(self, work_dir: str, repo_url: str = "", branch: str = "main", token: str = ""):
        self.work_dir = os.path.abspath(work_dir)
        self.repo_url = (repo_url or "").strip()
        self.branch = (branch or "main").strip() or "main"
        self.token = (token or "").strip()

    # ------------------------------------------------------------ 基础
    def git(self, *args: str, timeout: int = 120) -> str:
        code, out, err = _run(list(args), self.work_dir, timeout=timeout)
        if code != 0:
            raise GitError((err or out or f"git {' '.join(args)} 失败").strip())
        return out

    def is_repo(self) -> bool:
        if not os.path.isdir(self.work_dir):
            return False
        code, out, _ = _run(["rev-parse", "--is-inside-work-tree"], self.work_dir, timeout=20)
        return code == 0 and out.strip() == "true"

    def has_commits(self) -> bool:
        code, _, _ = _run(["rev-parse", "--verify", "HEAD"], self.work_dir, timeout=20)
        return code == 0

    def current_branch(self) -> str:
        if not self.is_repo():
            return ""
        code, out, _ = _run(["branch", "--show-current"], self.work_dir, timeout=20)
        return out.strip() if code == 0 else ""

    def remote_url(self) -> str:
        if not self.is_repo():
            return ""
        code, out, _ = _run(["remote", "get-url", "origin"], self.work_dir, timeout=20)
        if code != 0 or not out:
            return ""
        return re.sub(r"//[^@]+@", "//", out.strip())  # 去掉可能存在的 token

    def ensure_git_identity(self) -> None:
        code, name, _ = _run(["config", "user.name"], self.work_dir, timeout=20)
        if code != 0 or not name.strip():
            _run(["config", "user.name", "Chatbot Knowledge Bot"], self.work_dir, timeout=20)
        code, mail, _ = _run(["config", "user.email"], self.work_dir, timeout=20)
        if code != 0 or not mail.strip():
            _run(["config", "user.email", "chatbot@localhost"], self.work_dir, timeout=20)

    # ------------------------------------------------------------ 状态
    def status(self) -> Dict[str, object]:
        info: Dict[str, object] = {
            "is_repo": False, "repo_url": self.repo_url, "remote": "", "branch": self.branch,
            "dirty": 0, "last_commit": "", "ahead": 0, "behind": 0, "ok": True, "error": "",
        }
        if not self.is_repo():
            info["ok"] = False
            info["error"] = "当前目录还不是 Git 仓库"
            return info
        info["is_repo"] = True
        info["remote"] = self.remote_url()
        info["branch"] = self.current_branch() or self.branch
        code, out, _ = _run(["status", "--porcelain"], self.work_dir, timeout=30)
        if code == 0:
            info["dirty"] = len([l for l in out.splitlines() if l.strip()])
        if self.has_commits():
            code, out, _ = _run(["log", "-1", "--pretty=%h|%s|%ad", "--date=short"], self.work_dir, timeout=30)
            if code == 0:
                info["last_commit"] = out.strip()
            code, out, _ = _run(["rev-list", "--left-right", "--count", "HEAD...@{upstream}"],
                                self.work_dir, timeout=30)
            if code == 0 and out.strip():
                parts = out.split()
                if len(parts) == 2:
                    info["ahead"] = int(parts[0])
                    info["behind"] = int(parts[1])
        info["error"] = ""
        return info

    # ------------------------------------------------------------ 初始化 / 克隆
    def init(self) -> str:
        """在当前目录初始化仓库并关联远程（不推送）。"""
        if not os.path.isdir(self.work_dir):
            os.makedirs(self.work_dir, exist_ok=True)
        if not self.is_repo():
            self.git("init")
            self.git("branch", "-M", self.branch)
        self.ensure_git_identity()
        current = self.remote_url()
        if self.repo_url:
            remote = normalize_url(self.repo_url)
            if current:
                self.git("remote", "set-url", "origin", remote)
            else:
                self.git("remote", "add", "origin", remote)
        return "已初始化本地仓库"

    def pull(self) -> Dict[str, object]:
        """拉取远端最新提交；遇到冲突直接报错，不自动合并。"""
        if not self.is_repo():
            raise GitError("还没有初始化仓库")
        url = auth_url(self.repo_url, self.token) if self.repo_url else "origin"
        code, out, err = _run(["pull", "--rebase", "--autostash", url, self.branch],
                              self.work_dir, timeout=180)
        if code != 0:
            raise GitError(f"拉取失败：{err or out}")
        return {"ok": True, "detail": out or "已是最新"}

    # ------------------------------------------------------------ 提交 / 推送
    def commit_and_push(self, paths: Sequence[str], message: str) -> Dict[str, object]:
        """把指定文件加入提交并推送。没有改动时直接返回。"""
        if not self.is_repo():
            raise GitError("当前目录不是 Git 仓库，无法提交到 GitHub")

        self.ensure_git_identity()
        rel = [os.path.relpath(p, self.work_dir).replace("\\", "/") for p in paths]
        existing = [p for p in rel if os.path.exists(os.path.join(self.work_dir, p))]
        removed = [p for p in rel if not os.path.exists(os.path.join(self.work_dir, p))]
        if existing:
            self.git("add", "--", *existing)
        if removed:
            self.git("add", "-A", "--", *removed)

        code, _, _ = _run(["diff", "--cached", "--quiet"], self.work_dir, timeout=30)
        # 返回 0 表示没有暂存改动
        if code == 0:
            return {"ok": True, "committed": False, "pushed": False, "detail": "没有需要提交的改动"}
        self.git("commit", "-m", message)

        code, out, _ = _run(["log", "-1", "--pretty=%h"], self.work_dir, timeout=30)
        short = out.strip() if code == 0 else ""

        url = auth_url(self.repo_url, self.token) if self.repo_url else "origin"
        code, out, err = _run(["push", url, f"HEAD:refs/heads/{self.branch}"],
                              self.work_dir, timeout=240)
        if code != 0:
            raise GitError(f"已本地提交 {short}，但推送失败：{err or out}")
        return {"ok": True, "committed": True, "pushed": True, "commit": short,
                "detail": f"已提交并推送 {short}"}

    # ------------------------------------------------------------ 首次发布
    def publish(self) -> Dict[str, object]:
        """把整个项目提交并推送到远端（用于把 Chatbot 本身放到 GitHub）。"""
        if not self.is_repo():
            self.init()
        self.ensure_git_identity()
        self.git("add", "-A")
        code, _, _ = _run(["diff", "--cached", "--quiet"], self.work_dir, timeout=30)
        committed = False
        if code != 0:
            self.git("commit", "-m", "chore: 初始化 Chatbot 项目")
            committed = True
        url = auth_url(self.repo_url, self.token) if self.repo_url else "origin"
        code, out, err = _run(["push", "-u", url, f"HEAD:refs/heads/{self.branch}"],
                              self.work_dir, timeout=300)
        if code != 0:
            raise GitError(f"推送失败：{err or out}")
        return {"ok": True, "committed": committed, "detail": out or "已推送"}

    # ------------------------------------------------------------ 便捷
    def clone_or_init(self) -> str:
        """给独立的知识库目录用：有 .git 就用，没有就 init 并连远程。"""
        if self.is_repo():
            return "已存在仓库"
        return self.init()
