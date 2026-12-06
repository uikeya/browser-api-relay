#!/usr/bin/env python3
"""Repository privacy, secret, and large-file scanner for Browser API Relay."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_BASENAMES = {
    ".env",
    "config.yaml",
    "config.yml",
    "cookies.json",
    "shared_memory.json",
    "sessions.sqlite",
    "sessions.sqlite-wal",
    "sessions.sqlite-shm",
}

ALLOWED_ENV_EXAMPLES = {
    "gemini-web-proxy/.env.example",
}

FORBIDDEN_DIR_SEGMENTS = {
    ".zwork",
    "data",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    "chrome-profile",
}

FORBIDDEN_EXTS = {
    ".key",
    ".pem",
    ".sqlite",
    ".sqlite-wal",
    ".sqlite-shm",
    ".db",
    ".log",
    ".pyc",
    ".pyo",
    ".pyd",
    ".bak",
    ".orig",
    ".zip",
    ".7z",
    ".tar",
    ".gz",
    ".exe",
    ".dll",
}

MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MB

# 占位符关键词：命中这些的示例字段视为安全
PLACEHOLDER_RE = re.compile(
    r"(?:YOUR_|placeholder|example|test|dummy|fake|mock|<[^>]+>|xxxxxxxx)",
    re.IGNORECASE,
)

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("OpenAI/Provider API Key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("Google API Key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("GitHub Token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("Slack Token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("Private Key Block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("Hardcoded Bearer Token", re.compile(r"\bBearer\s+(?!<)[A-Za-z0-9._-]{20,}\b")),
    (
        "Hardcoded Gemini Cookie Value",
        re.compile(
            r"(?:GEMINI_SECURE_1PSID(?:TS|CC)?|secure_1psid(?:ts|cc)?|__Secure-1PSID(?:TS|CC)?)"
            r"\s*[:=]\s*['\"]?(?:g\.a000|sidts-|AKEyXz|[A-Za-z0-9._-]{24,})['\"]?",
            re.IGNORECASE,
        ),
    ),
    (
        "Standalone Gemini Cookie Token",
        re.compile(r"\b(?:g\.a000[A-Za-z0-9_-]{20,}|sidts-[A-Za-z0-9_-]{20,}|AKEyXz[A-Za-z0-9_-]{20,})\b"),
    ),
    (
        "Hardcoded Secret Assignment",
        re.compile(
            r"\b(?:PROXY_API_KEYS|GOOGLE_AI_STUDIO_API_KEY|api_keys?|apiKey|access_token|accessToken|client_secret|clientSecret)\b"
            r"\s*[:=]\s*['\"]([^'\"]{12,})['\"]",
            re.IGNORECASE,
        ),
    ),
]

# 硬编码本机个人路径（排除 Public、文档约定的用户名占位符及正则字面量）
USER_PATH_RE = re.compile(
    r"C:[\\/]+Users[\\/]+(?!Public[\\/]|<(?:用户名|username)>[\\/]|\\+\|)[^\\/\s'\"`)\]|*+?[\\/]+",
    re.IGNORECASE,
)

# 已知需防泄漏的真实 QQ 号 / 疑似个人 9-11 位数字（排除测试占位号与常见时间戳）
QQ_CANDIDATE_RE = re.compile(r"\b([1-9][0-9]{8,10})\b")
SAFE_NUMERIC_WHITELIST = {
    "100000001",
    "1730000000",
}


def mask_secret(val: str) -> str:
    s = str(val or "")
    if len(s) <= 10:
        return "***"
    return f"{s[:4]}...{s[-2:]} (len={len(s)})"


def run_git(args: list[str], binary: bool = False) -> bytes | str:
    proc = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        capture_output=True,
        check=True,
    )
    if binary:
        return proc.stdout
    return proc.stdout.decode("utf-8", errors="replace")


def get_target_files(mode: str) -> list[str]:
    if mode == "staged":
        out = run_git(["-c", "core.quotepath=false", "diff", "--cached", "--name-only", "--diff-filter=ACMR"])
        return sorted({line.strip() for line in str(out).splitlines() if line.strip()})

    tracked = run_git(["-c", "core.quotepath=false", "ls-files"])
    untracked = run_git(["-c", "core.quotepath=false", "ls-files", "--others", "--exclude-standard"])
    combined = set()
    for chunk in (str(tracked), str(untracked)):
        for line in chunk.splitlines():
            line = line.strip()
            if line:
                combined.add(line)
    return sorted(combined)


def scan_file(rel_path: str, mode: str) -> tuple[list[dict[str, object]], int]:
    issues: list[dict[str, object]] = []
    norm = rel_path.replace("\\", "/")
    parts = norm.split("/")
    base = parts[-1]
    ext = Path(base).suffix.lower()

    if norm not in ALLOWED_ENV_EXAMPLES:
        if base in FORBIDDEN_BASENAMES or base.startswith(".env."):
            issues.append({"file": norm, "line": 0, "rule": "Forbidden sensitive filename", "detail": base})
            return issues, 0

    for seg in parts[:-1]:
        if seg in FORBIDDEN_DIR_SEGMENTS:
            issues.append({"file": norm, "line": 0, "rule": "Forbidden runtime/cache directory", "detail": seg})
            return issues, 0

    if ext in FORBIDDEN_EXTS:
        issues.append({"file": norm, "line": 0, "rule": "Forbidden runtime/binary extension", "detail": ext})
        return issues, 0

    if mode == "staged":
        buf = run_git(["show", f":{norm}"], binary=True)
        assert isinstance(buf, bytes)
    else:
        full = ROOT / norm
        if not full.is_file():
            return issues, 0
        size = full.stat().st_size
        if size > MAX_FILE_BYTES:
            issues.append({"file": norm, "line": 0, "rule": "File exceeds 10MB limit", "detail": f"{size} bytes"})
            return issues, size
        buf = full.read_bytes()

    size = len(buf)
    if size > MAX_FILE_BYTES:
        issues.append({"file": norm, "line": 0, "rule": "File exceeds 10MB limit", "detail": f"{size} bytes"})
        return issues, size

    if b"\x00" in buf[:4096]:
        issues.append({"file": norm, "line": 0, "rule": "Unexpected binary file", "detail": "NUL bytes detected"})
        return issues, size

    # 不自扫扫描规则文件本身
    if norm == "scripts/secret-scan.py":
        return issues, size

    text = buf.decode("utf-8", errors="replace")
    for idx, line_text in enumerate(text.splitlines(), start=1):
        for rule_name, regex in SECRET_PATTERNS:
            for m in regex.finditer(line_text):
                matched = m.group(0)
                if PLACEHOLDER_RE.search(matched):
                    continue
                if rule_name == "Hardcoded Gemini Cookie Value" and "cfg." in matched:
                    continue
                issues.append({"file": norm, "line": idx, "rule": rule_name, "detail": mask_secret(matched)})

        for pm in USER_PATH_RE.finditer(line_text):
            issues.append({"file": norm, "line": idx, "rule": "Hardcoded OS user profile path", "detail": pm.group(0)})

        for qm in QQ_CANDIDATE_RE.finditer(line_text):
            num = qm.group(1)
            if num in SAFE_NUMERIC_WHITELIST:
                continue
            # 忽略 HTML/CSS/SVG/日期/端口/毫秒等常见非 QQ 语境，仅重点标记含 QQ/群/主人/qq_group 上下文
            if re.search(r"(?:QQ|qq_group|qq_private|主人|群聊|group)", line_text, re.IGNORECASE):
                issues.append({"file": norm, "line": idx, "rule": "Potential personal QQ/Group ID", "detail": mask_secret(num)})

    return issues, size


def main() -> int:
    mode = "staged" if "--staged" in sys.argv[1:] else "all"
    try:
        files = get_target_files(mode)
    except subprocess.CalledProcessError as exc:
        print(f"ERROR: git command failed: {exc}", file=sys.stderr)
        return 2

    all_issues: list[dict[str, object]] = []
    max_size = 0
    max_file = ""
    for f in files:
        file_issues, size = scan_file(f, mode)
        all_issues.extend(file_issues)
        if size > max_size:
            max_size = size
            max_file = f

    if all_issues:
        print(f"\n[FAIL] 隐私与安全扫描拦截 ({mode} 模式，共发现 {len(all_issues)} 项问题)：\n", file=sys.stderr)
        for it in all_issues:
            line = int(it["line"])  # type: ignore[arg-type]
            loc = f"{it['file']}:{line}" if line > 0 else str(it["file"])
            print(f"  - [{it['rule']}] {loc} -> {it['detail']}", file=sys.stderr)
        print("\n请清理敏感信息或使用脱敏占位符后再提交。\n", file=sys.stderr)
        return 1

    print(
        f"[PASS] 隐私与安全扫描通过 ({mode} 模式，共检查 {len(files)} 个文件，0 告警，"
        f"最大文件: {max_file or '-'} = {max_size} bytes)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
