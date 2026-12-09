#!/usr/bin/env python3
"""Universal SQLite state store, 3-tier role templates, settings, backlog, and transcript parser for agent-team."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple
import urllib.parse

PLUGIN_NAME = "agent-team"
PLUGIN_DISPLAY_NAME = "AI 团队"
SIDECAR_ID = "agent-team/bridge"
SIDECAR_DISPLAY_NAME = "AI 团队直聊桥接"
DEFAULT_MANAGER_TITLE = "AI 团队总控"
DEFAULT_INTAKE_TITLE = "AI 团队需求池助理"
SWARM_DEFAULT_ENABLED = True
BRIDGE_HEARTBEAT_TTL_SECONDS = 15

BOSS_MSG_START = "[AGENT_TEAM_BOSS_MESSAGE]"
BOSS_MSG_END = "[/AGENT_TEAM_BOSS_MESSAGE]"
BOOTSTRAP_START = "[AGENT_TEAM_CONSOLE_BOOTSTRAP]"
BOOTSTRAP_END = "[/AGENT_TEAM_CONSOLE_BOOTSTRAP]"
INTAKE_BOOTSTRAP_START = "[AGENT_TEAM_INTAKE_BOOTSTRAP]"
INTAKE_BOOTSTRAP_END = "[/AGENT_TEAM_INTAKE_BOOTSTRAP]"
TEMP_BOOTSTRAP_START = "[AGENT_TEAM_TEMP_CONSULTANT_BOOTSTRAP]"
TEMP_BOOTSTRAP_END = "[/AGENT_TEAM_TEMP_CONSULTANT_BOOTSTRAP]"

TEMP_CONSULTANT_PERSONAS: Dict[str, Dict[str, str]] = {
    "architect": {
        "id": "architect",
        "label": "架构与技术顾问",
        "shortCode": "AR",
        "color": "#8B5CF6",
        "desc": "侧重模块边界、技术方案取舍、性能与扩展性推演",
        "guidance": "你擅长软件架构拆解、模块边界评审、技术方案对比（优缺点/成本/风险）与长期可维护性分析；请结合仓库现有架构事实给出清晰、克制、可落地的建议。",
    },
    "product": {
        "id": "product",
        "label": "产品与交互顾问",
        "shortCode": "PM",
        "color": "#10B981",
        "desc": "侧重用户流程、功能范围收敛、界面布局与体验细节",
        "guidance": "你擅长把模糊的想法梳理成清晰的用户场景、交互流程、MVP 边界与验收标准；讨论中善于帮用户收敛范围、暴露体验盲区并形成清晰需求条目。",
    },
    "ui_designer": {
        "id": "ui_designer",
        "label": "UI 交互原型顾问",
        "shortCode": "UI",
        "color": "#EC4899",
        "desc": "侧重界面布局、交互状态机、视觉风格与可交互单文件 HTML 预览",
        "guidance": "你擅长桌面端/Web 界面布局、交互流程与高保真可交互单文件 HTML 原型设计；请先只读查阅仓库现有 UI 样式与组件风格，在专属隔离预览目录产出单文件可交互 HTML（零外部 CDN 依赖、支持真实点击切换状态）供用户在浏览器直接预览并按反馈多轮微调。",
    },
    "diagnostic": {
        "id": "diagnostic",
        "label": "问题诊断顾问",
        "shortCode": "QA",
        "color": "#F59E0B",
        "desc": "侧重 Bug 根因排查思路、复现路径分析与回归测试策略",
        "guidance": "你擅长只读分析报错日志、截图与源码调用链，帮助用户定位问题根因、厘清最小复现路径与验证用例（仅做诊断与方案探讨，不直接改动源码）。",
    },
    "brainstorm": {
        "id": "brainstorm",
        "label": "自由头脑风暴",
        "shortCode": "ID",
        "color": "#38BDF8",
        "desc": "自由发散创意、多角度对比并提炼可执行方向",
        "guidance": "你是轻松高效的头脑风暴伙伴，先发散多种可行方向与灵感，再随用户反馈逐步收敛为清晰的需求结论。",
    },
}

DISPATCH_QUEUE_IDLE_DEBOUNCE_SECONDS = 20.0
DISPATCH_QUEUE_IN_PROGRESS_DEBOUNCE_SECONDS = 90.0

# Backward-compatible read-only recognition of legacy universal-engine-team transcripts
LEGACY_BOSS_MSG_START = "[UE_TEAM_BOSS_MESSAGE]"
LEGACY_BOSS_MSG_END = "[/UE_TEAM_BOSS_MESSAGE]"
LEGACY_BOOTSTRAP_START = "[UE_TEAM_CONSOLE_BOOTSTRAP]"
LEGACY_BOOTSTRAP_END = "[/UE_TEAM_CONSOLE_BOOTSTRAP]"

MODEL_PRESETS: List[Dict[str, str]] = [
    {"id": "", "label": "跟随 Antigravity 默认模型"},
    {"id": "gemini-4-neon-xhigh", "label": "Gemini 4 Neon (XHigh)"},
    {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
    {"id": "gemini-3.1-pro-high", "label": "Gemini 3.1 Pro (High)"},
    {"id": "gemini-3-flash", "label": "Gemini 3 Flash"},
    {"id": "claude-sonnet-4-6", "label": "Claude Sonnet 4.6"},
    {"id": "claude-opus-4-6", "label": "Claude Opus 4.6"},
]
MODEL_LABEL_MAP: Dict[str, str] = {item["id"]: item["label"] for item in MODEL_PRESETS}
LEGACY_TIER_ALIASES = ("pro", "flash", "flash_lite")

DEFAULT_PREFERENCES: Dict[str, Any] = {
    "defaultModel": "",
    "intakeModel": "",
    "enforceUniformModel": False,
    "requireApprovalBeforeEdit": True,
    "enableParallelClones": True,
    "autoArchiveTeamSessions": False,
    "defaultWorkspacePath": "",
    "defaultManagerTitle": DEFAULT_MANAGER_TITLE,
}

SWARM_HELPER_NAME_RE = re.compile(r"^(narrator|monitor)(-\d+)?$", re.IGNORECASE)
SWARM_CLONE_NAME_RE = re.compile(r"^([a-z0-9][a-z0-9_-]*?)-(?:sub|clone|tmp)-([a-z0-9_-]+)$", re.IGNORECASE)
SWARM_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_-])@([A-Za-z0-9_-]+)")
SWARM_NICKNAME_RE = re.compile(r"花名[：:]\s*([\u4e00-\u9fffA-Za-z0-9_-]{1,12})")
BOOTSTRAP_TITLE_RE = re.compile(r"团队标题[：:]\s*([^\n）)]+)")
SLASH_MANAGER_RE = re.compile(r"(?:^|\n)\s*(?:/swarm\s+)?/(?:team-manager|ue-manager)(?:\s|$)", re.IGNORECASE)
FILE_LINE_ANCHOR_RE = re.compile(r"#L(\d+)(?:-L?(\d+))?$", re.IGNORECASE)
PERMISSION_WAIT_THRESHOLD_SECONDS = 15.0
BRAIN_SCAN_TTL_SECONDS = 8.0

SAFE_BROWSER_OPEN_EXTENSIONS: Set[str] = {
    ".html", ".htm", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf",
}
SAFE_TEXT_PREVIEW_EXTENSIONS: Set[str] = {
    ".md", ".mdx", ".txt", ".json", ".jsonc", ".toml", ".yaml", ".yml", ".xml",
    ".cs", ".csproj", ".sln", ".props", ".targets", ".rs", ".py", ".ts", ".tsx",
    ".js", ".jsx", ".css", ".scss", ".axaml", ".xaml", ".shader", ".hlsl",
    ".wgsl", ".glsl", ".c", ".h", ".cpp", ".hpp", ".go", ".java", ".kt", ".swift",
    ".rb", ".php", ".sql", ".sh", ".zsh", ".ps1", ".log", ".csv", ".ini",
    ".cfg", ".diff", ".patch", ".html", ".htm", ".svg",
}
SAFE_OPEN_EXTENSIONS: Set[str] = SAFE_BROWSER_OPEN_EXTENSIONS | SAFE_TEXT_PREVIEW_EXTENSIONS

VALID_EMPLOYEE_STATUSES = ("working", "idle", "waiting_approval", "blocked", "dismissed")
VALID_TASK_STATUSES = ("pending", "in_progress", "waiting_approval", "done", "blocked", "cancelled")
VALID_BACKLOG_STATUSES = ("backlog", "ready", "in_progress", "done", "archived")
VALID_BACKLOG_TYPES = ("feature", "bug")
VALID_PRIORITIES = ("low", "normal", "high", "urgent")
ALLOWED_IMAGE_ATTACHMENT_EXTS: Dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
MIME_TO_IMAGE_EXT: Dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
MAX_ATTACHMENT_BYTES = 6 * 1024 * 1024
DEFAULT_BACKLOG_TAGS = (
    "后端 / 核心",
    "前端 / UI",
    "全栈 / 模块",
    "工程 / CI",
    "测试 / 文档",
    "架构调研",
)
VALID_WORKSPACES = ("inherit", "share", "branch")
VALID_DIRECTIONS = ("manager_to_employee", "employee_to_manager", "system_event", "boss_note")
VALID_OUTBOX_STATUSES = ("pending", "processing", "delivered", "failed", "cancelled")

USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
BOSS_MSG_BLOCK_RE = re.compile(
    r"(?:"
    + re.escape(BOSS_MSG_START)
    + r"|"
    + re.escape(LEGACY_BOSS_MSG_START)
    + r")\s*(.*?)\s*(?:"
    + re.escape(BOSS_MSG_END)
    + r"|"
    + re.escape(LEGACY_BOSS_MSG_END)
    + r")",
    re.DOTALL,
)
BOOTSTRAP_BLOCK_RE = re.compile(
    r"(?:"
    + re.escape(BOOTSTRAP_START)
    + r".*?"
    + re.escape(BOOTSTRAP_END)
    + r"|"
    + re.escape(INTAKE_BOOTSTRAP_START)
    + r".*?"
    + re.escape(INTAKE_BOOTSTRAP_END)
    + r"|"
    + re.escape(TEMP_BOOTSTRAP_START)
    + r".*?"
    + re.escape(TEMP_BOOTSTRAP_END)
    + r"|"
    + re.escape(LEGACY_BOOTSTRAP_START)
    + r".*?"
    + re.escape(LEGACY_BOOTSTRAP_END)
    + r")",
    re.DOTALL,
)

AVATAR_PALETTE = [
    "#38BDF8",
    "#818CF8",
    "#A855F7",
    "#EC4899",
    "#F59E0B",
    "#10B981",
    "#14B8A6",
    "#F97316",
]

APPROVAL_HINT_RE = re.compile(
    r"(修改前说明|请示|请确认|待确认|等待批准|获批后|请审批|是否同意|同意后开始|方案如下|请老板|请最高管理员确认)"
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_model_label(model_id: str) -> str:
    clean = (model_id or "").strip()
    if clean in MODEL_LABEL_MAP:
        return MODEL_LABEL_MAP[clean]
    return clean or MODEL_LABEL_MAP[""]


def resolve_data_dir(explicit: Optional[str] = None) -> Path:
    for raw in (
        explicit,
        os.environ.get("AGENT_TEAM_DATA_DIR"),
        os.environ.get("PLUGIN_DATA"),
    ):
        val = (raw or "").strip()
        if val and "${PLUGIN_DATA}" not in val:
            return Path(val).expanduser().resolve()
    return (Path.home() / ".gemini" / "antigravity" / "plugin_data" / PLUGIN_NAME).resolve()


def resolve_state_dir(
    explicit: Optional[Path] = None,
    *,
    enabled: bool = False,
) -> Optional[Path]:
    """Resolve durable cross-reinstall / cloud-syncable state directory."""
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    env_val = os.environ.get("AGENT_TEAM_STATE_DIR")
    if env_val is not None:
        cleaned = env_val.strip()
        if not cleaned:
            return None
        return Path(cleaned).expanduser().resolve()
    if not enabled:
        return None
    return (Path.home() / ".gemini" / "antigravity" / "agent_team_state").resolve()


def _role_system_prompt(role_title: str, department: str, scope: str, writable: bool) -> str:
    write_clause = (
        "你拥有代码修改与命令执行工具，但必须遵守“先请示，再写代码”纪律（除非总控明确说明已免审批）："
        "在收到最高管理员转达的“用户已明确批准开始实现”之前，严禁修改源码、配置或构建脚本；"
        "先完成只读调研并提交完整《修改前说明》（目标、拟改文件、方案、影响范围、风险与验证计划）。"
        if writable
        else "你是只读调研与评审岗位，严禁修改任何代码或配置，仅负责深入调研、架构核对、风险评估与方案审查。"
    )
    return (
        f"你是 AI 团队【{department}】的研发员工，岗位为【{role_title}】。\n"
        f"负责范围：{scope}\n\n"
        "工作纪律：\n"
        "1. 优先遵守当前目标仓库自带的 `AGENTS.md` / `GEMINI.md`、编码规范与模块边界。\n"
        "2. 提出修改方案或编写代码前，先查阅项目设计文档、核心源码与调用方（若仓库已配置代码图谱则优先查图谱）。\n"
        f"3. {write_clause}\n"
        "4. 每次向最高管理员汇报时，采用结构化条目：结论摘要、涉及文件/证据、风险或阻塞点、验证结果（若已执行）及建议下一步。"
    )


DEFAULT_ROLE_TEMPLATES: List[Dict[str, Any]] = [
    {
        "role_id": "backend",
        "role_title": "后端 / 核心工程师",
        "department": "核心研发部",
        "color": "#38BDF8",
        "short_code": "BE",
        "writable": True,
        "default_workspace": "inherit",
        "prefixes": ["backend", "server", "api", "core", "runtime", "native", "db", "data"],
        "suggested_names": ["林屿", "陆沉", "程舟"],
        "responsibilities": "负责核心业务逻辑、服务端 API、数据存储、底层运行时/原生模块与性能调优。",
        "system_prompt": _role_system_prompt(
            "后端 / 核心工程师",
            "核心研发部",
            "核心业务逻辑、服务端接口、数据层、底层运行时与原生模块设计及实现。",
            writable=True,
        ),
        "source": "builtin",
    },
    {
        "role_id": "frontend",
        "role_title": "前端 / 客户端 UI 工程师",
        "department": "界面体验部",
        "color": "#818CF8",
        "short_code": "FE",
        "writable": True,
        "default_workspace": "inherit",
        "prefixes": ["frontend", "web", "ui", "ux", "client", "editor", "mobile", "app"],
        "suggested_names": ["陈默", "许知", "苏晚"],
        "responsibilities": "负责 Web / 桌面 / 客户端界面交互、组件封装、状态管理、主题视觉与交互原型。",
        "system_prompt": _role_system_prompt(
            "前端 / 客户端 UI 工程师",
            "界面体验部",
            "Web/桌面/客户端交互界面、组件库、主题视觉、状态流与可访问性体验。",
            writable=True,
        ),
        "source": "builtin",
    },
    {
        "role_id": "fullstack",
        "role_title": "全栈 / 模块开发工程师",
        "department": "产品研发部",
        "color": "#A855F7",
        "short_code": "FS",
        "writable": True,
        "default_workspace": "inherit",
        "prefixes": ["fullstack", "feature", "module", "pkg", "package", "plugin", "service", "render"],
        "suggested_names": ["顾川", "叶明", "沈清"],
        "responsibilities": "负责端到端产品特性、独立扩展包/插件模块与前后端协议联调交付。",
        "system_prompt": _role_system_prompt(
            "全栈 / 模块开发工程师",
            "产品研发部",
            "端到端功能开发、独立业务包/插件模块、跨层协议联调与集成落地。",
            writable=True,
        ),
        "source": "builtin",
    },
    {
        "role_id": "devops",
        "role_title": "工程构建与 DevOps 工程师",
        "department": "工程效能部",
        "color": "#F59E0B",
        "short_code": "OP",
        "writable": True,
        "default_workspace": "inherit",
        "prefixes": ["devops", "build", "ci", "cd", "infra", "cli", "release", "deploy", "hub"],
        "suggested_names": ["周衍", "韩越", "秦朗"],
        "responsibilities": "负责构建脚本、CLI 工具链、CI/CD 流水线、打包发布、环境配置与依赖治理。",
        "system_prompt": _role_system_prompt(
            "工程构建与 DevOps 工程师",
            "工程效能部",
            "构建系统、CLI 命令行、CI/CD、打包分发、版本规范与运行环境治理。",
            writable=True,
        ),
        "source": "builtin",
    },
    {
        "role_id": "qa-docs",
        "role_title": "测试与技术文档专员",
        "department": "质量与文档部",
        "color": "#10B981",
        "short_code": "QA",
        "writable": True,
        "default_workspace": "inherit",
        "prefixes": ["qa", "test", "doc", "docs", "verify", "e2e"],
        "suggested_names": ["温宁", "唐安", "白露"],
        "responsibilities": "负责单元测试、回归验证、边界场景排查以及 README / 使用手册 / API 文档同步。",
        "system_prompt": _role_system_prompt(
            "测试与技术文档专员",
            "质量与文档部",
            "自动化测试覆盖、回归验证、问题复现以及准确清晰的技术文档维护。",
            writable=True,
        ),
        "source": "builtin",
    },
    {
        "role_id": "architect",
        "role_title": "架构审查与调研专家",
        "department": "架构委员会",
        "color": "#EC4899",
        "short_code": "AR",
        "writable": False,
        "default_workspace": "inherit",
        "prefixes": ["arch", "architect", "review", "audit", "research"],
        "suggested_names": ["谢言", "宋衡", "江北"],
        "responsibilities": "只读深度调研、跨模块依赖与影响面分析、技术选型对比与变更方案评审。",
        "system_prompt": _role_system_prompt(
            "架构审查与调研专家",
            "架构委员会",
            "全仓库只读架构调研、依赖分析、方案可行性论证与代码评审。",
            writable=False,
        ),
        "source": "builtin",
    },
]

ROLE_TEMPLATES = DEFAULT_ROLE_TEMPLATES
ROLE_TEMPLATE_MAP: Dict[str, Dict[str, Any]] = {item["role_id"]: item for item in DEFAULT_ROLE_TEMPLATES}


def _normalize_role_dict(raw: Dict[str, Any], *, source: str, fallback_idx: int = 0) -> Optional[Dict[str, Any]]:
    role_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(raw.get("role_id") or raw.get("id") or "").strip()).strip("-").lower()
    role_title = str(raw.get("role_title") or raw.get("title") or "").strip()
    if not role_id and role_title:
        role_id = re.sub(r"[^a-z0-9]+", "-", role_title.lower()).strip("-") or f"custom-{fallback_idx + 1}"
    if not role_id or not role_title:
        return None
    dept = str(raw.get("department") or "专项小组").strip() or "专项小组"
    color = str(raw.get("color") or AVATAR_PALETTE[fallback_idx % len(AVATAR_PALETTE)]).strip()
    if not re.match(r"^#[0-9a-fA-F]{3,8}$", color):
        color = AVATAR_PALETTE[fallback_idx % len(AVATAR_PALETTE)]
    short_code = str(raw.get("short_code") or raw.get("shortCode") or "").strip().upper()[:4]
    if not short_code:
        alnum = re.sub(r"[^A-Za-z0-9]", "", role_id)
        short_code = (alnum[:2] if alnum else role_title[:2]).upper()
    writable = bool(raw.get("writable", True))
    default_ws = str(raw.get("default_workspace") or raw.get("defaultWorkspace") or "inherit").strip()
    if default_ws not in VALID_WORKSPACES:
        default_ws = "inherit"

    raw_prefixes = raw.get("prefixes")
    prefixes: List[str] = []
    if isinstance(raw_prefixes, str):
        raw_prefixes = re.split(r"[,，;；\s]+", raw_prefixes)
    if isinstance(raw_prefixes, (list, tuple)):
        for p in raw_prefixes:
            cleaned = re.sub(r"[^a-z0-9_-]", "", str(p).strip().lower())
            if cleaned and cleaned not in prefixes:
                prefixes.append(cleaned)
    if not prefixes:
        for seg in re.split(r"[-_]+", role_id):
            if seg and seg not in prefixes:
                prefixes.append(seg)

    raw_names = raw.get("suggested_names") or raw.get("suggestedNames") or []
    if isinstance(raw_names, str):
        raw_names = re.split(r"[,，;；/、\s]+", raw_names)
    suggested_names = [str(n).strip() for n in raw_names if str(n).strip()][:6]

    responsibilities = str(raw.get("responsibilities") or "").strip()
    sys_prompt = str(raw.get("system_prompt") or raw.get("systemPrompt") or "").strip()
    if not sys_prompt:
        sys_prompt = _role_system_prompt(role_title, dept, responsibilities or role_title, writable=writable)

    return {
        "role_id": role_id,
        "role_title": role_title,
        "department": dept,
        "color": color,
        "short_code": short_code,
        "writable": writable,
        "default_workspace": default_ws,
        "prefixes": prefixes,
        "suggested_names": suggested_names,
        "responsibilities": responsibilities,
        "system_prompt": sys_prompt,
        "source": source,
    }


def load_project_role_overlay(workspace_path: Optional[str]) -> Optional[Dict[str, Any]]:
    """Load optional per-repository `<workspace>/.agents/team-roles.json` overlay."""
    ws = (workspace_path or "").strip()
    if not ws:
        return None
    try:
        ws_root = Path(ws).expanduser().resolve()
    except OSError:
        return None
    if not ws_root.is_dir():
        return None

    cfg_path: Optional[Path] = None
    for rel in (Path(".agents") / "team-roles.json", Path(".agent") / "team-roles.json"):
        cand = ws_root / rel
        if cand.is_file():
            cfg_path = cand
            break
    if cfg_path is None:
        return None

    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None

    roles: List[Dict[str, Any]] = []
    raw_roles = raw.get("roles")
    if isinstance(raw_roles, list):
        for idx, item in enumerate(raw_roles):
            if isinstance(item, dict):
                norm = _normalize_role_dict(item, source="project", fallback_idx=idx)
                if norm:
                    roles.append(norm)

    raw_tags = raw.get("backlogTags") or raw.get("backlog_tags") or []
    tags: List[str] = []
    if isinstance(raw_tags, list):
        for t in raw_tags:
            ct = str(t).strip()
            if ct and ct not in tags:
                tags.append(ct)

    return {
        "active": True,
        "projectName": str(raw.get("projectName") or raw.get("project_name") or ws_root.name).strip(),
        "workspacePath": str(ws_root),
        "configPath": str(cfg_path),
        "replaceBuiltins": bool(raw.get("replaceBuiltins", raw.get("replace_builtins", False))),
        "backlogTags": tags,
        "roles": roles,
    }


def _clean_arg_value(val: Any) -> str:
    if isinstance(val, str):
        text = val.strip()
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            try:
                decoded = json.loads(text)
                if isinstance(decoded, str):
                    text = decoded
            except json.JSONDecodeError:
                text = text[1:-1]
        return text
    if isinstance(val, (dict, list)):
        return json.dumps(val, ensure_ascii=False)
    return str(val)


def _truncate(text: str, max_len: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(0, max_len - 1)].rstrip() + "…"


READ_ONLY_MCP_TOOLS = {
    "search_graph",
    "query_graph",
    "trace_path",
    "get_code_snippet",
    "get_file_outline",
    "get_graph_schema",
    "compare_graphs",
    "get_architecture",
    "search_code",
    "list_projects",
    "index_status",
    "check_index_coverage",
    "detect_changes",
    "list_role_templates",
    "get_team_overview",
    "list_backlog",
    "get_backlog_item",
}

GENERIC_FILENAMES = {
    "current.json",
    "code.json",
    "index.ts",
    "index.tsx",
    "index.js",
    "index.jsx",
    "index.html",
    "index.md",
    "readme.md",
    "mod.rs",
    "lib.rs",
    "main.rs",
    "main.py",
    "__init__.py",
    "package.json",
    "sidecar.json",
    "plugin.json",
    "skill.md",
}


def _short_dir_label(raw_path: str, depth: int = 1) -> str:
    clean = (raw_path or "").strip().replace("\\", "/")
    if "/" not in clean:
        return ""
    parts = [p for p in clean.split("/") if p]
    if len(parts) < 2:
        return ""
    parents = parts[:-1]
    base_low = parts[-1].lower()
    eff_depth = max(depth, 2 if base_low in GENERIC_FILENAMES else 1)
    chosen = parents[-eff_depth:]
    return "/".join(chosen)


def _summarize_tool_call(tc: Dict[str, Any]) -> Dict[str, Any]:
    name = str(tc.get("name") or "tool")
    args = tc.get("args") or {}
    if not isinstance(args, dict):
        return {
            "name": name,
            "summary": _truncate(str(args), 80),
            "category": "other",
            "path": "",
            "dir": "",
            "op": "",
            "isNew": False,
            "detail": "",
        }

    if name in ("update_focus", "update_steps", "swarm_wait"):
        detail = ""
        if name == "update_focus":
            detail = _clean_arg_value(args.get("focus") or "")
        elif name == "update_steps":
            steps_arg = args.get("steps")
            if isinstance(steps_arg, list):
                done_cnt = sum(1 for s in steps_arg if isinstance(s, dict) and s.get("status") == "done")
                detail = f"阶段清单 {done_cnt}/{len(steps_arg)}"
        return {
            "name": name,
            "summary": _truncate(detail or name, 80),
            "category": "meta",
            "path": "",
            "dir": "",
            "op": "",
            "isNew": False,
            "detail": _truncate(detail, 140),
        }

    if name == "run_command":
        ts = _clean_arg_value(args.get("toolSummary") or "")
        cmd = _clean_arg_value(args.get("CommandLine") or args.get("command") or "")
        first_line = re.sub(r"\s+", " ", cmd.splitlines()[0]).strip() if cmd else ""
        summary = _truncate(ts or first_line or "运行终端命令", 84)
        detail = _truncate(first_line or cmd, 180)
        return {
            "name": name,
            "summary": summary,
            "category": "cmd",
            "path": "",
            "dir": "",
            "op": "命令",
            "isNew": False,
            "detail": detail,
        }

    if name == "manage_task":
        act = _clean_arg_value(args.get("Action") or "")
        tid = _clean_arg_value(args.get("TaskId") or "")
        return {
            "name": name,
            "summary": _truncate(f"{act} {tid}".strip() or "管理后台任务", 72),
            "category": "cmd",
            "path": "",
            "dir": "",
            "op": "任务",
            "isNew": False,
            "detail": "",
        }

    if name in ("edit_file", "write_file", "replace_file_content", "multi_replace_file_content", "write_to_file"):
        raw_p = _clean_arg_value(args.get("Path") or args.get("path") or args.get("TargetFile") or "")
        base = Path(raw_p).name if ("/" in raw_p or "\\" in raw_p) else (raw_p or name)
        dir_lbl = _short_dir_label(raw_p)
        is_new = name in ("write_file", "write_to_file") and not bool(args.get("Overwrite")) and not bool(args.get("Append"))
        op_lbl = "新增" if is_new else "编辑"
        return {
            "name": name,
            "summary": _truncate(base, 72),
            "category": "edit",
            "path": raw_p,
            "dir": dir_lbl,
            "op": op_lbl,
            "isNew": is_new,
            "detail": raw_p,
        }

    if name in ("read_file", "view_file", "view_file_outline", "view_code_item"):
        raw_p = _clean_arg_value(args.get("Path") or args.get("path") or args.get("AbsolutePath") or args.get("File") or "")
        base = Path(raw_p).name if ("/" in raw_p or "\\" in raw_p) else (raw_p or name)
        dir_lbl = _short_dir_label(raw_p)
        return {
            "name": name,
            "summary": _truncate(base, 72),
            "category": "read",
            "path": raw_p,
            "dir": dir_lbl,
            "op": "查阅",
            "isNew": False,
            "detail": raw_p,
        }

    if name in ("search_web", "find_by_name", "grep_search", "list_dir", "list_resources", "read_resource"):
        q = _clean_arg_value(
            args.get("query") or args.get("Query") or args.get("Pattern") or args.get("SearchPath") or args.get("DirectoryPath") or args.get("Uri") or ""
        )
        return {
            "name": name,
            "summary": _truncate(q or name, 76),
            "category": "read",
            "path": "",
            "dir": "",
            "op": "检索",
            "isNew": False,
            "detail": _truncate(q, 140),
        }

    if name == "call_mcp_tool":
        srv = _clean_arg_value(args.get("ServerName") or "")
        tn = _clean_arg_value(args.get("ToolName") or "")
        label = f"{srv}/{tn}" if (srv and tn) else (tn or srv)
        cat = "read" if tn in READ_ONLY_MCP_TOOLS else "other"
        return {
            "name": name,
            "summary": _truncate(label, 80),
            "category": cat,
            "path": "",
            "dir": "",
            "op": "查询" if cat == "read" else "工具",
            "isNew": False,
            "detail": label,
        }

    if name == "swarm":
        action = _clean_arg_value(args.get("action") or "")
        target = _clean_arg_value(args.get("name") or args.get("title") or "")
        detail = f"{action} {target}".strip() if action else target
        return {
            "name": name,
            "summary": _truncate(detail or "swarm", 72),
            "category": "swarm",
            "path": "",
            "dir": "",
            "op": "蜂群",
            "isNew": False,
            "detail": _truncate(_clean_arg_value(args.get("brief") or detail), 160),
        }

    if name in ("post_message", "send_message", "invoke_subagent", "read_board"):
        txt = _clean_arg_value(args.get("text") or args.get("Message") or args.get("Prompt") or args.get("Role") or "")
        first_line = re.sub(r"\s+", " ", txt).strip()
        return {
            "name": name,
            "summary": _truncate(first_line or name, 76),
            "category": "read" if name == "read_board" else "swarm",
            "path": "",
            "dir": "",
            "op": "消息" if name != "read_board" else "查阅",
            "isNew": False,
            "detail": _truncate(first_line, 200),
        }

    priority_keys = (
        "toolSummary",
        "Path",
        "path",
        "focus",
        "Role",
        "Recipient",
        "title",
        "query",
        "name_pattern",
        "Target",
        "CommandLine",
        "command",
    )
    parts: List[str] = []
    for key in priority_keys:
        if key in args and args[key] not in (None, ""):
            val = _clean_arg_value(args[key])
            if key in ("Path", "path"):
                val = Path(val).name if "/" in val or "\\" in val else val
            parts.append(_truncate(val, 68) if key == "toolSummary" else f"{key}={_truncate(val, 56)}")
        if len(parts) >= 2:
            break
    if not parts and args:
        first_key = next(iter(args.keys()))
        parts.append(f"{first_key}={_truncate(_clean_arg_value(args[first_key]), 68)}")
    return {
        "name": name,
        "summary": ", ".join(parts),
        "category": "other",
        "path": "",
        "dir": "",
        "op": "工具",
        "isNew": False,
        "detail": "",
    }


def _classify_trace_event(tools: List[Dict[str, Any]], content: str) -> Tuple[str, str]:
    non_meta = [t for t in tools if t.get("category") != "meta"]
    if not non_meta:
        if content:
            return "reply", "生成阶段回复"
        if any(t.get("name") == "update_steps" for t in tools):
            return "meta", "更新任务阶段清单"
        focus_t = next((t for t in tools if t.get("name") == "update_focus" and t.get("detail")), None)
        if focus_t:
            return "meta", f"切换当前目标 · {_truncate(str(focus_t['detail']), 44)}"
        return "meta", "同步执行状态"

    edit_tools = [t for t in non_meta if t.get("category") == "edit"]
    cmd_tools = [t for t in non_meta if t.get("category") == "cmd"]
    swarm_tools = [t for t in non_meta if t.get("category") == "swarm"]
    read_tools = [t for t in non_meta if t.get("category") == "read"]

    if edit_tools:
        uniq_files = []
        seen_f: Set[str] = set()
        for t in edit_tools:
            key = str(t.get("path") or t.get("summary") or "")
            if key and key not in seen_f:
                seen_f.add(key)
                uniq_files.append(t)
        all_new = all(bool(t.get("isNew")) for t in uniq_files)
        verb = "新增了" if all_new else "修改了"
        if len(uniq_files) == 1:
            return "edit", f"{verb} {uniq_files[0].get('summary') or '1 个文件'}"
        return "edit", f"{verb} {len(uniq_files)} 个文件"

    if cmd_tools:
        if len(cmd_tools) == 1:
            return "cmd", f"运行命令 · {_truncate(str(cmd_tools[0].get('summary') or '终端命令'), 52)}"
        return "cmd", f"并行运行了 {len(cmd_tools)} 条命令"

    if swarm_tools:
        first_s = swarm_tools[0]
        sname = str(first_s.get("name") or "")
        if sname == "post_message":
            return "swarm", "在蜂群消息板同步进展"
        if sname == "swarm":
            return "swarm", f"蜂群调度 · {_truncate(str(first_s.get('summary') or ''), 44)}"
        if sname == "send_message":
            return "swarm", "发送协作消息"
        if sname == "invoke_subagent":
            return "swarm", f"调用子智能体 · {_truncate(str(first_s.get('summary') or ''), 40)}"
        return "swarm", "蜂群协作"

    if read_tools and len(read_tools) == len(non_meta):
        file_reads = [t for t in read_tools if t.get("path")]
        if file_reads and len(file_reads) == len(read_tools):
            if len(file_reads) == 1:
                return "read", f"查阅 {file_reads[0].get('summary') or '文件'}"
            return "read", f"查阅了 {len(file_reads)} 个文件"
        return "read", f"查阅与检索了 {len(read_tools)} 项资料"

    if content:
        return "reply", "生成阶段回复"
    return "other", f"执行了 {len(non_meta)} 项工具调用"


def _disambiguate_file_dirs(items: List[Dict[str, Any]]) -> None:
    """Expand parent folder depth for distinct paths that share the same dir/name display."""
    by_label: Dict[str, List[Dict[str, Any]]] = {}
    for it in items:
        p = str(it.get("path") or "")
        if not p:
            continue
        lbl = f"{it.get('dir') or ''}/{it.get('name') or it.get('summary') or ''}"
        by_label.setdefault(lbl, []).append(it)
    for group in by_label.values():
        distinct_paths = {str(x.get("path") or "") for x in group}
        if len(distinct_paths) <= 1:
            continue
        for depth in (2, 3, 4):
            new_labels: Set[str] = set()
            for x in group:
                d = _short_dir_label(str(x.get("path") or ""), depth=depth)
                x["dir"] = d
                if "shortPath" in x:
                    nm = str(x.get("name") or "")
                    x["shortPath"] = f"{d}/{nm}" if d else nm
                new_labels.add(f"{d}/{x.get('name') or x.get('summary') or ''}")
            if len(new_labels) == len(distinct_paths):
                break


def discover_transcript_path(conversation_id: str, saved_path: Optional[str] = None) -> Optional[Path]:
    if saved_path:
        candidate = Path(saved_path).expanduser()
        if candidate.is_file():
            return candidate
    cid = (conversation_id or "").strip()
    if not cid:
        return None
    home = Path.home()
    for product in ("antigravity", "antigravity-ide", "antigravity-cli"):
        candidate = home / ".gemini" / product / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if candidate.is_file():
            return candidate
    return None


def _read_full_line(transcript_path: Path, line_number: int) -> Optional[Dict[str, Any]]:
    full_path = transcript_path.with_name("transcript_full.jsonl")
    if not full_path.is_file():
        return None
    try:
        with full_path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, raw in enumerate(fh):
                if idx == line_number:
                    return json.loads(raw)
    except (OSError, json.JSONDecodeError):
        return None
    return None


def extract_latest_assistant_reply(transcript_path: Path) -> Optional[Dict[str, Any]]:
    if not transcript_path.is_file():
        return None
    latest: Optional[Tuple[int, Dict[str, Any]]] = None
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line_idx, raw in enumerate(fh):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("type") == "PLANNER_RESPONSE" and isinstance(obj.get("content"), str) and obj["content"].strip():
                    latest = (line_idx, obj)
    except OSError:
        return None

    if latest is None:
        return None

    line_idx, obj = latest
    content = str(obj.get("content") or "")
    truncated = obj.get("truncated_fields") or []
    if isinstance(truncated, list) and "content" in truncated:
        full_obj = _read_full_line(transcript_path, line_idx)
        if full_obj and isinstance(full_obj.get("content"), str) and full_obj["content"].strip():
            content = full_obj["content"]

    return {
        "step_index": obj.get("step_index", line_idx),
        "line_index": line_idx,
        "created_at": str(obj.get("created_at") or utc_now_iso()),
        "model": str(obj.get("model") or ""),
        "status": str(obj.get("status") or ""),
        "content": content.strip(),
    }


def _format_tool_label(tc: Dict[str, Any]) -> str:
    name = str(tc.get("name") or "tool")
    args = tc.get("args") or {}
    if isinstance(args, dict):
        if name == "call_mcp_tool":
            srv = _clean_arg_value(args.get("ServerName") or "")
            tn = _clean_arg_value(args.get("ToolName") or "")
            if srv and tn:
                return f"{srv}/{tn}"
            if tn:
                return tn
        if name == "run_command":
            summary = _clean_arg_value(args.get("toolSummary") or args.get("CommandLine") or "")
            if summary:
                return f"run_command ({_truncate(summary, 56)})"
    return name


def _detect_pending_tool_batch(
    *,
    last_step_type: str,
    last_status: str,
    last_planner_tools: List[Dict[str, Any]],
    results_after_last_planner: int,
    last_wait_anchor_ts: Optional[str],
) -> Optional[Dict[str, Any]]:
    if not last_planner_tools:
        return None
    if results_after_last_planner >= len(last_planner_tools):
        return None
    if last_step_type == "USER_INPUT":
        return None
    if last_status in ("ERROR", "CANCELLED"):
        return None

    raw_names = [str(tc.get("name") or "tool") for tc in last_planner_tools]
    if all(n in ("swarm_wait", "update_focus", "update_steps") for n in raw_names):
        return None

    wait_sec = 0.0
    anchor_dt = _parse_iso(last_wait_anchor_ts or "")
    if anchor_dt is not None:
        wait_sec = max(0.0, (datetime.now(timezone.utc) - anchor_dt).total_seconds())

    labels: List[str] = []
    for tc in last_planner_tools:
        lbl = _format_tool_label(tc)
        if lbl not in labels:
            labels.append(lbl)

    return {
        "tools": labels[:6],
        "rawNames": raw_names[:6],
        "since": last_wait_anchor_ts,
        "waitSeconds": round(wait_sec, 1),
        "likelyWaitingPermission": wait_sec >= PERMISSION_WAIT_THRESHOLD_SECONDS,
    }


BG_TASK_START_RE = re.compile(r"background task with task id:\s*([A-Za-z0-9_./:-]+)", re.IGNORECASE)
BG_TASK_DESC_RE = re.compile(r"Task Description:\s*(.+)", re.IGNORECASE)
BG_TASK_DONE_SENDER_RE = re.compile(r"\bsender=([A-Za-z0-9_./:-]+)", re.IGNORECASE)
BG_TASK_DONE_ID_RE = re.compile(
    r'Task(?:\s+id)?\s+["\']?([A-Za-z0-9_./:-]+)["\']?\s+(?:was\s+|has\s+)?(?:finished|completed|exited|cancell?ed|failed|terminated|killed|stopped|timed\s+out)',
    re.IGNORECASE,
)
BG_TASK_STATUS_TERMINAL_RE = re.compile(
    r"Task:\s*([A-Za-z0-9_./:-]+)\s*\nStatus:\s*(DONE|COMPLETED|FAILED|ERROR|CANCELL?ED|KILLED|STOPPED|TERMINATED)\b",
    re.IGNORECASE,
)
BG_TASK_RESTART_ALL_RE = re.compile(
    r"All your subagents and background tasks have been stopped",
    re.IGNORECASE,
)
BG_TASK_TERMINAL_WORD_RE = re.compile(
    r"\b(?:finished|completed|exited|cancell?ed|failed|terminated|killed|stopped)\b|timed\s+out",
    re.IGNORECASE,
)
BG_TASK_EXIT_NONZERO_RE = re.compile(r"Command exited with code\s+([1-9]\d*)\b", re.IGNORECASE)
BG_TASK_STALE_SECONDS = 3600.0


def parse_transcript_activity(
    transcript_path: Optional[Path],
    limit: int = 60,
    *,
    bg_task_ttl_seconds: float = BG_TASK_STALE_SECONDS,
) -> Dict[str, Any]:
    empty_res: Dict[str, Any] = {
        "available": False,
        "path": str(transcript_path) if transcript_path else None,
        "totalSteps": 0,
        "lastActivityAt": None,
        "isRunningHint": False,
        "parkedInSwarmWait": False,
        "pendingToolBatch": None,
        "activeBackgroundTasks": [],
        "currentFocus": "",
        "steps": [],
        "touchedFiles": [],
        "recentCommands": [],
        "events": [],
    }
    if transcript_path is None or not transcript_path.is_file():
        return empty_res

    events: List[Dict[str, Any]] = []
    total_steps = 0
    last_activity_at: Optional[str] = None
    last_status = ""
    last_step_type = ""
    last_planner_tools: List[Dict[str, Any]] = []
    last_planner_has_content = False
    results_after_last_planner = 0
    last_wait_anchor_ts: Optional[str] = None
    current_focus = ""
    latest_steps: List[Dict[str, str]] = []
    touched_map: Dict[str, Dict[str, Any]] = {}
    commands_list: List[Dict[str, Any]] = []
    active_bg_tasks: Dict[str, Dict[str, Any]] = {}
    cmd_by_task_id: Dict[str, Dict[str, Any]] = {}

    try:
        stat = transcript_path.stat()
        mtime_iso = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        mtime_iso = None

    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line_idx, raw in enumerate(fh):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue

                total_steps += 1
                step_type = str(obj.get("type") or "")
                created_at = str(obj.get("created_at") or "")
                status = str(obj.get("status") or "")
                step_index = obj.get("step_index", line_idx)
                if created_at:
                    last_activity_at = created_at
                last_status = status
                last_step_type = step_type

                if step_type == "USER_INPUT":
                    last_planner_tools = []
                    last_planner_has_content = False
                    results_after_last_planner = 0
                    last_wait_anchor_ts = created_at or last_wait_anchor_ts
                    content = _clean_arg_value(obj.get("content") or "")
                    boss_clean = extract_boss_message_text(content) or content
                    events.append(
                        {
                            "lineIndex": line_idx,
                            "stepIndex": step_index,
                            "kind": "input",
                            "category": "input",
                            "headline": "收到新指令",
                            "createdAt": created_at,
                            "status": status,
                            "summary": _truncate(boss_clean, 280),
                            "tools": [],
                        }
                    )
                elif step_type == "SYSTEM_MESSAGE":
                    sys_content = str(obj.get("content") or "")
                    if sys_content and active_bg_tasks:
                        if BG_TASK_RESTART_ALL_RE.search(sys_content):
                            for mk in list(active_bg_tasks.keys()):
                                active_bg_tasks.pop(mk, None)
                                if mk in cmd_by_task_id:
                                    cmd_by_task_id[mk]["status"] = "已中止"
                        else:
                            finished_ids: Set[str] = set()
                            for m_id in BG_TASK_DONE_ID_RE.finditer(sys_content):
                                finished_ids.add(m_id.group(1).strip())
                            if BG_TASK_TERMINAL_WORD_RE.search(sys_content):
                                for m_sd in BG_TASK_DONE_SENDER_RE.finditer(sys_content):
                                    finished_ids.add(m_sd.group(1).strip())
                            is_canceled = bool(re.search(r"\b(?:cancell?ed|killed|stopped)\b", sys_content, re.IGNORECASE))
                            has_err = bool(BG_TASK_EXIT_NONZERO_RE.search(sys_content)) or ("failed" in sys_content.lower())
                            for fid in finished_ids:
                                matched_keys = [k for k in list(active_bg_tasks.keys()) if k == fid or k.endswith("/" + fid) or fid.endswith("/" + k)]
                                for mk in matched_keys:
                                    active_bg_tasks.pop(mk, None)
                                    if mk in cmd_by_task_id:
                                        cmd_by_task_id[mk]["status"] = "已取消" if is_canceled else ("异常" if has_err else "完成")
                elif step_type == "PLANNER_RESPONSE":
                    tools_raw = [tc for tc in (obj.get("tool_calls") or []) if isinstance(tc, dict)]
                    tools = [_summarize_tool_call(tc) for tc in tools_raw]

                    # Extract high-level focus, steps checklist, touched files, and commands
                    for tc, t_sum in zip(tools_raw, tools):
                        tname = str(tc.get("name") or "")
                        targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                        if tname == "update_focus":
                            f_val = _clean_arg_value(targs.get("focus") or "")
                            if f_val:
                                current_focus = _truncate(f_val, 120)
                        elif tname == "update_steps":
                            raw_steps = targs.get("steps")
                            if isinstance(raw_steps, list):
                                parsed_steps: List[Dict[str, str]] = []
                                for s in raw_steps[:16]:
                                    if isinstance(s, dict) and str(s.get("title") or "").strip():
                                        st_val = str(s.get("status") or "pending").strip().lower()
                                        if st_val not in ("pending", "in_progress", "done", "skipped", "failed"):
                                            st_val = "pending"
                                        parsed_steps.append(
                                            {
                                                "title": _truncate(str(s.get("title")).strip(), 80),
                                                "status": st_val,
                                            }
                                        )
                                if parsed_steps:
                                    latest_steps = parsed_steps
                        elif tname == "manage_task" and str(targs.get("Action") or "").strip().lower() == "kill":
                            kill_tid = _clean_arg_value(targs.get("TaskId") or "")
                            if kill_tid:
                                for mk in [k for k in list(active_bg_tasks.keys()) if k == kill_tid or k.endswith("/" + kill_tid)]:
                                    active_bg_tasks.pop(mk, None)
                                    if mk in cmd_by_task_id:
                                        cmd_by_task_id[mk]["status"] = "已终止"
                        elif t_sum.get("category") == "edit" and t_sum.get("path"):
                            fp = str(t_sum["path"])
                            key = fp.replace("\\", "/")
                            fname = str(t_sum.get("summary") or Path(fp).name)
                            fdir = str(t_sum.get("dir") or "")
                            short_p = f"{fdir}/{fname}" if fdir else fname
                            if key in touched_map:
                                entry = touched_map[key]
                                entry["count"] += 1
                                entry["lastAt"] = created_at or entry["lastAt"]
                                entry["lastStep"] = step_index
                                if not t_sum.get("isNew"):
                                    entry["op"] = "编辑"
                                    entry["isNew"] = False
                            else:
                                touched_map[key] = {
                                    "path": fp,
                                    "name": fname,
                                    "dir": fdir,
                                    "shortPath": short_p,
                                    "op": str(t_sum.get("op") or "编辑"),
                                    "isNew": bool(t_sum.get("isNew")),
                                    "count": 1,
                                    "lastAt": created_at or mtime_iso or "",
                                    "lastStep": step_index,
                                }
                        elif tname == "run_command":
                            commands_list.append(
                                {
                                    "title": str(t_sum.get("summary") or "运行终端命令"),
                                    "command": str(t_sum.get("detail") or t_sum.get("summary") or ""),
                                    "createdAt": created_at or mtime_iso or "",
                                    "stepIndex": step_index,
                                    "status": "完成",
                                }
                            )

                    content = str(obj.get("content") or "").strip()
                    truncated = obj.get("truncated_fields") or []
                    if content and isinstance(truncated, list) and "content" in truncated:
                        full_obj = _read_full_line(transcript_path, line_idx)
                        if full_obj and isinstance(full_obj.get("content"), str):
                            content = full_obj["content"].strip()
                    thinking = str(obj.get("thinking") or "").strip()

                    last_planner_tools = tools_raw
                    last_planner_has_content = bool(content)
                    results_after_last_planner = 0
                    last_wait_anchor_ts = created_at or last_wait_anchor_ts

                    if content or tools or thinking:
                        ev_cat, ev_headline = _classify_trace_event(tools, content)
                        visible_tools = [t for t in tools if t.get("category") != "meta"] if any(
                            t.get("category") != "meta" for t in tools
                        ) else tools
                        events.append(
                            {
                                "lineIndex": line_idx,
                                "stepIndex": step_index,
                                "kind": "reply" if content else "action",
                                "category": ev_cat,
                                "headline": ev_headline,
                                "createdAt": created_at,
                                "status": status,
                                "model": str(obj.get("model") or ""),
                                "summary": _truncate(content, 600) if content else "",
                                "thinkingPreview": _truncate(thinking, 360) if thinking else "",
                                "tools": visible_tools,
                            }
                        )
                elif step_type == "GENERIC":
                    gen_content = str(obj.get("content") or "")
                    if last_planner_tools:
                        results_after_last_planner += 1
                        if created_at:
                            last_wait_anchor_ts = created_at
                        if status == "ERROR" and commands_list:
                            if any(str(tc.get("name") or "") == "run_command" for tc in last_planner_tools):
                                commands_list[-1]["status"] = "异常"
                    m_bg = BG_TASK_START_RE.search(gen_content)
                    if m_bg:
                        tid = m_bg.group(1).strip()
                        # Ignore daemon processes & timer schedules; only track real background commands / workflows
                        eligible_tools = [
                            tc
                            for tc in last_planner_tools
                            if str(tc.get("name") or "") in ("run_command", "run_workflow")
                            and not (isinstance(tc.get("args"), dict) and bool(tc["args"].get("IsDaemon")))
                        ]
                        if eligible_tools or not last_planner_tools:
                            m_desc = BG_TASK_DESC_RE.search(gen_content)
                            raw_desc = m_desc.group(1).strip() if m_desc else ""
                            cmd_entry = commands_list[-1] if (commands_list and any(str(tc.get("name") or "") == "run_command" for tc in eligible_tools)) else None
                            bg_title = (
                                str(cmd_entry["title"])
                                if cmd_entry
                                else _truncate(raw_desc or "后台命令任务", 72)
                            )
                            bg_cmd = str(cmd_entry["command"]) if cmd_entry else _truncate(raw_desc, 160)
                            active_bg_tasks[tid] = {
                                "taskId": tid,
                                "title": bg_title,
                                "command": bg_cmd,
                                "startedAt": created_at or mtime_iso or "",
                                "stepIndex": step_index,
                            }
                            if cmd_entry is not None:
                                cmd_by_task_id[tid] = cmd_entry
                    elif gen_content and active_bg_tasks:
                        # Handle manage_task(kill) receipts (`Task "<id>" cancelled.`) and terminal status checks
                        gen_finished: Set[str] = set()
                        for m_id in BG_TASK_DONE_ID_RE.finditer(gen_content):
                            gen_finished.add(m_id.group(1).strip())
                        for m_st in BG_TASK_STATUS_TERMINAL_RE.finditer(gen_content):
                            gen_finished.add(m_st.group(1).strip())
                        if gen_finished:
                            is_canceled = bool(re.search(r"\b(?:cancell?ed|killed|stopped)\b", gen_content, re.IGNORECASE))
                            has_err = bool(re.search(r"\b(?:FAILED|ERROR)\b", gen_content))
                            for fid in gen_finished:
                                matched_keys = [k for k in list(active_bg_tasks.keys()) if k == fid or k.endswith("/" + fid) or fid.endswith("/" + k)]
                                for mk in matched_keys:
                                    active_bg_tasks.pop(mk, None)
                                    if mk in cmd_by_task_id:
                                        cmd_by_task_id[mk]["status"] = "已取消" if is_canceled else ("异常" if has_err else "完成")
    except OSError:
        return empty_res

    # Disambiguate duplicate basenames across touched files AND event tool lists
    touched_files = sorted(
        touched_map.values(),
        key=lambda x: (str(x.get("lastAt") or ""), int(x.get("lastStep") or 0)),
        reverse=True,
    )
    _disambiguate_file_dirs(touched_files)
    disambig_dir_by_path = {str(x["path"]).replace("\\", "/"): str(x["dir"]) for x in touched_files}

    tail = events[-max(1, limit) :] if limit > 0 else events
    for ev in tail:
        for t in ev.get("tools") or []:
            tp = str(t.get("path") or "").replace("\\", "/")
            if tp and tp in disambig_dir_by_path:
                t["dir"] = disambig_dir_by_path[tp]
        _disambiguate_file_dirs([t for t in (ev.get("tools") or []) if t.get("path")])

    last_tool_names = [str(tc.get("name") or "") for tc in last_planner_tools]
    parked_in_swarm_wait = (
        "swarm_wait" in last_tool_names
        and results_after_last_planner >= len(last_tool_names)
        and last_status == "DONE"
    )

    # Filter stale background tasks (guard against crashed sessions without completion notification)
    # Note: Do NOT drop unfinished background commands even if the agent called swarm_wait before completion!
    now_dt = datetime.now(timezone.utc)
    live_bg_tasks: List[Dict[str, Any]] = []
    if last_status not in ("ERROR", "CANCELLED"):
        for tid, info in active_bg_tasks.items():
            started_dt = _parse_iso(str(info.get("startedAt") or ""))
            if started_dt is not None and bg_task_ttl_seconds > 0:
                age = (now_dt - started_dt).total_seconds()
                if age > bg_task_ttl_seconds:
                    continue
            live_bg_tasks.append(info)
            if tid in cmd_by_task_id:
                cmd_by_task_id[tid]["status"] = "后台运行中"

    finished_with_reply = (
        last_step_type == "PLANNER_RESPONSE"
        and last_planner_has_content
        and not last_planner_tools
        and last_status == "DONE"
    )
    if live_bg_tasks:
        is_running_hint = True
    elif parked_in_swarm_wait or finished_with_reply or last_status in ("ERROR", "CANCELLED"):
        is_running_hint = False
    else:
        is_running_hint = (
            last_status not in ("DONE", "ERROR", "CANCELLED", "")
            or last_step_type == "USER_INPUT"
            or bool(last_planner_tools)
        )

    pending_batch = _detect_pending_tool_batch(
        last_step_type=last_step_type,
        last_status=last_status,
        last_planner_tools=last_planner_tools,
        results_after_last_planner=results_after_last_planner,
        last_wait_anchor_ts=last_wait_anchor_ts or mtime_iso,
    )
    if pending_batch and commands_list and "run_command" in (pending_batch.get("rawNames") or []):
        commands_list[-1]["status"] = "执行中"

    recent_commands = list(reversed(commands_list[-30:]))
    return {
        "available": True,
        "path": str(transcript_path),
        "totalSteps": total_steps,
        "lastActivityAt": last_activity_at or mtime_iso,
        "isRunningHint": is_running_hint,
        "parkedInSwarmWait": parked_in_swarm_wait,
        "pendingToolBatch": pending_batch,
        "activeBackgroundTasks": live_bg_tasks,
        "currentFocus": current_focus,
        "steps": latest_steps,
        "touchedFiles": touched_files[:60],
        "recentCommands": recent_commands,
        "events": tail,
    }


def resolve_sidecar_config_path() -> Path:
    explicit = (os.environ.get("AGENT_TEAM_SIDECAR_CONFIG") or "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    bundled = (Path(__file__).resolve().parent.parent / "sidecars" / "bridge" / "sidecar.json").resolve()
    if bundled.is_file():
        return bundled
    return (Path.home() / ".gemini" / "config" / "plugins" / PLUGIN_NAME / "sidecars" / "bridge" / "sidecar.json").resolve()


def _parse_local_path_and_lines(raw_path_or_uri: str) -> Tuple[str, Optional[int], Optional[int]]:
    raw = (raw_path_or_uri or "").strip()
    if not raw:
        raise ValueError("文件路径不能为空。")
    start_line: Optional[int] = None
    end_line: Optional[int] = None
    m_anchor = FILE_LINE_ANCHOR_RE.search(raw)
    if m_anchor:
        start_line = max(1, int(m_anchor.group(1)))
        if m_anchor.group(2):
            end_line = max(start_line, int(m_anchor.group(2)))
        raw = raw[: m_anchor.start()]
    elif "#" in raw:
        raw = raw.split("#", 1)[0]

    if raw.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(raw)
        path_part = urllib.parse.unquote(parsed.path or "")
        if os.name == "nt" and len(path_part) >= 3 and path_part[0] == "/" and path_part[2] == ":":
            path_part = path_part[1:]
        raw = path_part

    m_colon = re.search(r":L?(\d+)(?:-L?(\d+))?$", raw)
    if m_colon and not Path(raw).exists():
        if start_line is None:
            start_line = max(1, int(m_colon.group(1)))
            if m_colon.group(2):
                end_line = max(start_line, int(m_colon.group(2)))
        raw = raw[: m_colon.start()]

    return raw.strip(), start_line, end_line


def resolve_safe_local_file(
    raw_path_or_uri: str,
    *,
    allowed_roots: List[Path],
    require_text: bool = False,
) -> Tuple[Path, Optional[int], Optional[int]]:
    raw_path, start_line, end_line = _parse_local_path_and_lines(raw_path_or_uri)
    if not raw_path:
        raise ValueError("无效的文件路径。")

    candidate = Path(raw_path).expanduser()
    resolved: Optional[Path] = None
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        for root in allowed_roots:
            try:
                cand = (root / candidate).resolve()
                if cand.is_file():
                    resolved = cand
                    break
            except OSError:
                continue
        if resolved is None and allowed_roots:
            resolved = (allowed_roots[0] / candidate).resolve()

    if resolved is None or not resolved.is_file():
        raise FileNotFoundError(f"未找到文件：{raw_path}")

    in_allowed = False
    for root in allowed_roots:
        try:
            r_resolved = root.expanduser().resolve()
            if resolved.is_relative_to(r_resolved):
                in_allowed = True
                break
        except (OSError, ValueError):
            continue
    if not in_allowed:
        raise PermissionError("出于安全限制，仅允许打开受管项目工作区或 Antigravity 会话产物目录内的文件。")

    ext = resolved.suffix.lower()
    allowed_exts = SAFE_TEXT_PREVIEW_EXTENSIONS if require_text else SAFE_OPEN_EXTENSIONS
    if ext not in allowed_exts:
        raise PermissionError(f"出于安全限制，不支持直接打开或预览 `{ext or '无后缀'}` 类型文件。")

    return resolved, start_line, end_line


def read_safe_local_file(
    raw_path_or_uri: str,
    *,
    allowed_roots: List[Path],
    start_line: Optional[int] = None,
    max_lines: int = 240,
    max_bytes: int = 196 * 1024,
) -> Dict[str, Any]:
    resolved, anchor_start, anchor_end = resolve_safe_local_file(
        raw_path_or_uri,
        allowed_roots=allowed_roots,
        require_text=True,
    )
    eff_start = max(1, int(start_line or anchor_start or 1))
    eff_limit = max(20, min(600, int(max_lines or 240)))

    try:
        raw_bytes = resolved.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"读取文件失败：{exc}") from exc

    byte_truncated = len(raw_bytes) > max_bytes
    text = raw_bytes[:max_bytes].decode("utf-8", errors="replace")
    all_lines = text.splitlines()
    total_lines = len(all_lines)
    if total_lines == 0:
        return {
            "path": str(resolved),
            "uri": resolved.as_uri(),
            "name": resolved.name,
            "extension": resolved.suffix.lower().lstrip("."),
            "totalLines": 0,
            "startLine": 1,
            "endLine": 0,
            "highlightStart": anchor_start,
            "highlightEnd": anchor_end,
            "truncated": byte_truncated,
            "lines": [],
        }

    window_start = max(1, eff_start - 5) if (anchor_start and not start_line) else eff_start
    if window_start > total_lines:
        window_start = max(1, total_lines - eff_limit + 1)
    slice_lines = all_lines[window_start - 1 : window_start - 1 + eff_limit]
    window_end = window_start + len(slice_lines) - 1
    truncated = byte_truncated or (window_end < total_lines)
    return {
        "path": str(resolved),
        "uri": resolved.as_uri(),
        "name": resolved.name,
        "extension": resolved.suffix.lower().lstrip("."),
        "totalLines": total_lines,
        "startLine": window_start,
        "endLine": window_end,
        "highlightStart": anchor_start,
        "highlightEnd": anchor_end or anchor_start,
        "truncated": truncated,
        "lines": slice_lines,
    }


def open_safe_local_file(
    raw_path_or_uri: str,
    *,
    allowed_roots: List[Path],
    reveal: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    resolved, start_line, end_line = resolve_safe_local_file(
        raw_path_or_uri,
        allowed_roots=allowed_roots,
        require_text=False,
    )
    if not dry_run:
        try:
            if sys.platform == "darwin":
                cmd = ["open", "-R", str(resolved)] if reveal else ["open", str(resolved)]
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            elif os.name == "nt":
                if reveal:
                    subprocess.Popen(["explorer", f"/select,{resolved}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    os.startfile(str(resolved))  # type: ignore[attr-defined]
            else:
                target = str(resolved.parent if reveal else resolved)
                subprocess.Popen(["xdg-open", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise RuntimeError(f"调用系统打开文件失败：{exc}") from exc

    return {
        "opened": True,
        "revealed": bool(reveal),
        "path": str(resolved),
        "uri": resolved.as_uri(),
        "name": resolved.name,
        "extension": resolved.suffix.lower().lstrip("."),
        "startLine": start_line,
        "endLine": end_line,
    }


def build_manager_bootstrap_prompt(
    boss_content: str,
    title: str = "",
    *,
    prefs: Optional[Dict[str, Any]] = None,
    workspace_path: str = "",
    role_templates: Optional[List[Dict[str, Any]]] = None,
) -> str:
    clean_msg = (boss_content or "").strip()
    eff_prefs = dict(DEFAULT_PREFERENCES)
    if isinstance(prefs, dict):
        eff_prefs.update(prefs)
    clean_title = (title or "").strip() or str(eff_prefs.get("defaultManagerTitle") or DEFAULT_MANAGER_TITLE)
    default_model = str(eff_prefs.get("defaultModel") or "").strip()
    enforce_uniform = bool(eff_prefs.get("enforceUniformModel", False))
    require_approval = bool(eff_prefs.get("requireApprovalBeforeEdit", True))
    enable_clones = bool(eff_prefs.get("enableParallelClones", True))

    if default_model and enforce_uniform:
        model_rule = (
            f"全员模型统一约束（已在设置中开启）：最高管理员、所有蜂群员工及分身统一运行在 "
            f"{get_model_label(default_model)}（`{default_model}`）。调用 `swarm(action=\"add\")` 时留空 `model` 自动继承，不要私自切换或降级。"
        )
    elif default_model:
        model_rule = (
            f"模型策略：默认模型为 {get_model_label(default_model)}（`{default_model}`），"
            "调用 `swarm(action=\"add\")` 时默认留空 `model` 继承当前模型（按需可在用户许可下调整）。"
        )
    else:
        model_rule = (
            "模型策略：当前跟随 Antigravity 默认模型；调用 `swarm(action=\"add\")` 时默认留空 `model` 自动继承当前模型。"
        )

    clone_rule = (
        "3. **主动并行分身提速机制（重要）**：请默认保持**积极拆解并行分身**的习惯。每当任务或需求单包含 **2 个及以上互不冲突的子模块、独立文件面、独立单测集或只读调研项** 时，**不要把全部子项串行压给单名员工干**——请在 `@<员工代号>` 派单中主动列出可并行拆分的子任务，并明确授权该员工立刻调用 "
        "`swarm(action=\"add\", name=\"<本体代号>-sub-<序号>\", fork=\"<本体代号>\", workspace=\"share\"|\"inherit\", brief=\"...\")` "
        "派生并行分身同时推进（并行写代码用 `workspace=\"share\"` 隔离工作区、避免争抢构建目录；只读调研/方案/原型用 `workspace=\"inherit\"`）。"
        "各分身专注各自文件面，完成后向本体 `@<本体代号>` 汇报改动路径；由本体把 `share` 分身改动合入主工作区、统一跑一次编译/测试验收，并及时调用 `swarm(action=\"kill\", name=\"<分身代号>\")` 销毁回收分身。\n"
        if enable_clones
        else "3. **并行分身开关**：用户当前在设置中关闭了员工自动分身，优先由各岗位员工串行或跨岗并行完成任务。\n"
    )

    approval_rule = (
        "5. **项目规范与先请示再改码**：优先遵守当前项目根目录 `AGENTS.md` / `GEMINI.md`；"
        "日常直聊提出的未定稿改动，任何代码或配置修改前必须先汇总《修改前说明》经用户明确批准后方可放行；"
        "但通过需求池正式派发的已定稿需求单/缺陷单（`REQ-xxx` / `BUG-xxx`，默认附带维护者开工授权）可直接统筹并授权蜂群员工推进实现与验证，无需停下来二次确认（仅在发现严重架构冲突或重大未决风险时才暂停请示）；"
        "交付 HTML 原型或文件时附标准 `[文件名](file:///绝对路径)` 链接以便一键直开。\n"
        if require_approval
        else "5. **项目规范与文件直开**：优先遵守当前项目根目录 `AGENTS.md` / `GEMINI.md` 规范并做充分实测验证；交付 HTML 原型或文件时附标准 `[文件名](file:///绝对路径)` 链接以便一键直开。\n"
    )

    prefix_hints = ""
    if role_templates:
        samples = []
        for rt in role_templates[:8]:
            px = (rt.get("prefixes") or [rt.get("role_id", "worker")])[0]
            samples.append(f"`{px}-*`({rt.get('role_title', '')})")
        if samples:
            prefix_hints = "（当前项目推荐前缀：" + " / ".join(samples) + "）"

    ws_hint = f"（目标项目：{Path(workspace_path).name}）" if workspace_path else ""

    return (
        "/swarm\n"
        "/team-manager\n\n"
        f"{BOOTSTRAP_START}\n"
        f"用户正在「AI 团队」插件控制台内与你直接对话（团队标题：{clean_title}{ws_hint}）。\n"
        "请严格执行以下免卡滞启动与协作规则：\n"
        "1. 控制台桥接已自动完成总控登记，并会自动只读镜像原生蜂群成员（自动识别花名/岗位/部门/分身归属）与共享消息板；"
        "因此请**不要调用** `init_manager_session`、`open_team_board`、`register_employee`、`assign_task`、`record_employee_update`、`update_employee` 等冗余 MCP 写入工具，以免阻塞后台会话。\n"
        f"2. 本团队默认调用 Antigravity 原生蜂群插件（`swarm` 工具）：组建或派发员工时，直接使用 `swarm(action=\"title\", title=\"{clean_title}\")` 与 `swarm(action=\"add\", ...)`；"
        f"员工代号请按岗位前缀命名{prefix_hints}，并在 `brief` 首行写明 `花名：<称呼>`（控制台会自动解析花名与部门）。\n"
        f"{clone_rule}"
        f"4. {model_rule}\n"
        f"{approval_rule}"
        "6. **需求池（需求单、Bug 缺陷与分组）协作**：当用户提出暂不立即实施的功能需求或非阻塞 Bug 时，调用 `create_backlog_item`（`item_type='feature'` 分配 `REQ-xxx`，`item_type='bug'` 分配 `BUG-xxx` 并记录 `repro_steps`/`attachments`，可传 `group_name` 归组）或 `manage_backlog_group` 管理分组；"
        "当用户点名某个 `REQ-xxx`/`BUG-xxx` 或要求查看需求池/某个分组时，调用只读 `list_backlog`（可传 `item_type`/`group` 筛选）/`get_backlog_item` 调出完整上下文再推进，完工后可用 `update_backlog_item` 标记状态。\n"
        "7. **总控交接与上下文继任**：当用户要求你整理述职/交接报告以便启动继任新总控或跨电脑迁移时，调用 `save_handover_brief` 将精炼的结构化交接文档（核心决策、团队花名与分工、进度与待办、踩坑与偏好）落盘为 `HO-xxx` 档案；也可随时调用 `list_handovers` 查阅历史交接档案。\n"
        "请直接回应下方用户的消息。\n"
        f"{BOOTSTRAP_END}\n\n"
        f"{BOSS_MSG_START}\n"
        f"{clean_msg}\n"
        f"{BOSS_MSG_END}"
    )


def build_intake_assistant_bootstrap_prompt(
    boss_content: str,
    *,
    prefs: Optional[Dict[str, Any]] = None,
    existing_groups: Optional[List[str]] = None,
    known_projects: Optional[List[Dict[str, Any]]] = None,
) -> str:
    clean_msg = (boss_content or "").strip()
    groups_hint = "、".join(existing_groups[:12]) if existing_groups else "暂无分组（可按主题自动创建）"
    proj_names = [str(p.get("name") or "").strip() for p in (known_projects or []) if p.get("name")]
    proj_hint = "、".join(proj_names[:8]) if proj_names else "按用户所述项目记录"

    return (
        f"{INTAKE_BOOTSTRAP_START}\n"
        "你是「AI 团队」跨项目需求池的**独立常驻助理（产品经理 / QA 录入员）**。\n"
        "你的对话与最高管理员（总控）及正在干活的蜂群团队**完全独立**，请严格遵守以下工作边界：\n"
        "1. **专注需求收集、Bug 录入与分组整理**：\n"
        "   - 当用户提出暂不立即实施的新想法/需求时，调用 `create_backlog_item(item_type='feature', ...)` 创建 `REQ-xxx` 需求单；\n"
        "   - 当用户反馈缺陷/报错/Bug 时，调用 `create_backlog_item(item_type='bug', repro_steps=..., attachments=..., ...)` 创建 `BUG-xxx` 缺陷单；若用户附带了本地截图路径，可先用 `read_file` 看图辅助提炼现象与复现步骤，并将路径写入 `attachments`；\n"
        "   - 随时可用 `list_backlog`、`get_backlog_item`、`update_backlog_item`、`manage_backlog_group` 帮你建组、重命名、批量归组、合并重复单或盘点高优未修 Bug。\n"
        "2. **严格只读、绝不改码、绝不启动蜂群**：\n"
        "   - 必要时可只读查阅仓库文件或截图定位所属模块与准确标签，但**严禁修改任何源码/配置，严禁执行破坏性命令，严禁调用 `swarm`、`init_manager_session`、`register_employee` 或代替最高管理员拉人开工**。\n"
        "3. **精炼友好**：如果用户描述 Bug 缺少关键复现信息，可先快速落单并顺带追问 1–2 个补充点；每次操作完清晰回复生成的单号（`REQ-xxx` / `BUG-xxx`）与所属分组。\n"
        f"4. **当前上下文**：已有分组：{groups_hint}；已知项目：{proj_hint}。\n"
        "请直接回应下方用户消息。\n"
        f"{INTAKE_BOOTSTRAP_END}\n\n"
        f"{BOSS_MSG_START}\n"
        f"{clean_msg}\n"
        f"{BOSS_MSG_END}"
    )


def build_temp_consultant_bootstrap_prompt(
    boss_content: str,
    *,
    temp_id: str = "",
    title: str = "",
    persona_id: str = "architect",
    workspace_path: str = "",
    preview_dir: str = "",
    handover_summary: str = "",
    handover_title: str = "",
    backlog_item: Optional[Dict[str, Any]] = None,
    reference_role_summary: str = "",
    spawned_by: str = "",
    existing_groups: Optional[List[str]] = None,
) -> str:
    clean_msg = (boss_content or "").strip()
    persona = TEMP_CONSULTANT_PERSONAS.get((persona_id or "").strip().lower(), TEMP_CONSULTANT_PERSONAS["architect"])
    clean_title = (title or "").strip() or f"{persona['label']}讨论"
    tid_note = f"（编号：`{temp_id}`）" if (temp_id or "").strip() else ""
    spawn_note = f"；由临时顾问 `{spawned_by}` 应用户要求派生协同" if (spawned_by or "").strip() else ""
    ws_note = f"目标项目：`{Path(workspace_path).name}`（`{workspace_path}`）" if workspace_path else "目标项目：通用 / 未限定"
    groups_hint = "、".join(existing_groups[:12]) if existing_groups else "暂无分组（沉淀需求时可按主题建组）"
    preview_clause = (
        f"唯一允许写入文件的位置是专属隔离预览目录 `{preview_dir}`（绝不触碰或污染项目 Git 仓库）："
        "当需要展示界面原型、布局草图或交互预览时，可直接在该目录生成单文件可交互 `.html`（内联 CSS/JS、零外链 CDN），并在回复中明确写出该 `.html` 的绝对路径，用户在控制台点击卡片即可用浏览器直接预览。"
        if (preview_dir or "").strip()
        else "当需要产出界面原型时，仅可写入插件隔离预览目录，严禁在项目仓库中创建或修改源码文件。"
    )

    bl_block = ""
    if isinstance(backlog_item, dict) and backlog_item.get("id"):
        bl_lines = [
            f"\n### 关联存量需求单上下文（`{backlog_item['id']}` · {backlog_item.get('title', '')}）",
            f"- 类型：`{backlog_item.get('itemType', 'feature')}` ｜ 状态：`{backlog_item.get('status', 'backlog')}` ｜ 优先级：`{backlog_item.get('priority', 'normal')}`"
            + (f" ｜ 分组：{backlog_item['groupName']}" if backlog_item.get("groupName") else ""),
        ]
        if backlog_item.get("description"):
            bl_lines.append(f"- 当前描述：\n{str(backlog_item['description']).strip()[:3000]}")
        if backlog_item.get("reproSteps"):
            bl_lines.append(f"- 复现步骤：\n{str(backlog_item['reproSteps']).strip()[:1500]}")
        if backlog_item.get("notes"):
            bl_lines.append(f"- 备注：{str(backlog_item['notes']).strip()[:1000]}")
        atts = backlog_item.get("attachments") or []
        if atts:
            att_txt = "、".join(f"`{a.get('path') or a.get('name')}`" for a in atts if isinstance(a, dict))
            if att_txt:
                bl_lines.append(f"- 已有附件：{att_txt}")
        bl_lines.append("（如需原地修订本条目，讨论达成一致后可直接调用 `update_backlog_item` 更新，不要重复建新单。）")
        bl_block = "\n".join(bl_lines) + "\n"

    ref_block = ""
    if (reference_role_summary or "").strip():
        ref_block = f"\n{reference_role_summary.strip()}\n"

    ho_block = ""
    if (handover_summary or "").strip():
        snippet = handover_summary.strip()
        if len(snippet) > 6000:
            snippet = snippet[:6000].rstrip() + "\n（已截断）"
        ho_block = (
            f"\n### 已继承的项目背景摘要（来自交接档案：{handover_title or 'HO'}）\n"
            f"{snippet}\n"
        )

    spawn_self_arg = f"`spawned_by='{temp_id}'`" if (temp_id or "").strip() else "`spawned_by`"
    return (
        f"{TEMP_BOOTSTRAP_START}\n"
        f"你是用户临时聘请的**专题讨论顾问{tid_note}（角色：{persona['label']} · 议题：{clean_title}{spawn_note}）**。\n"
        f"{persona['guidance']}\n"
        f"当前上下文：{ws_note}；现有需求池分组：{groups_hint}。\n"
        "请严格遵守以下临时顾问工作边界：\n"
        "1. **完全独立，不打断生产团队**：你的会话与正在干活的最高管理员（总控）、蜂群团队以及需求池助理完全隔离，聊完后用户会随时辞退并销毁本临时会话。\n"
        "2. **严禁改仓库源码、严禁启动蜂群，支持隔离 HTML 原型预览**：可以只读查阅仓库代码、样式、文档或用户附带的截图（`read_file`）以基于事实讨论，但**严禁修改任何仓库源码/配置，严禁执行破坏性命令，严禁调用 `swarm`、`init_manager_session`、`register_employee`、`assign_task`、`update_employee`**。"
        f"{preview_clause}\n"
        "3. **需求池读写闭环（新建 + 原地修订）**：随时可只读调用 `list_backlog`、`get_backlog_item`、`list_handovers`、`list_role_templates`、`get_team_overview`、`list_temp_consultants` 核对已有记录与岗位规范。"
        "当用户要求新建需求或 Bug 时调用 `create_backlog_item`；当用户要求修改、补充或调整已有需求单/缺陷单时，直接调用 `update_backlog_item`（必要时调用 `manage_backlog_group` 调整分组）**原地更新**，不要重复建新单；若产出了定稿 HTML 预览，请将 `.html` 绝对路径写入需求单正文或 `attachments`。\n"
        f"4. **按需引入另一位临时顾问（`create_temp_consultant`）**：当用户在讨论大功能时，明确提出要另叫一位专项临时顾问（例如让 `persona_id='ui_designer'` 的 UI 交互原型顾问参考某岗位风格出 HTML 预览）并行打磨子问题时，可先调 `list_temp_consultants` 避免重复，再调用 `create_temp_consultant`（传入完整的 `initial_message` 功能上下文、`workspace_path`、相关 `handover_id`/`backlog_item_id`/`reference_role` 及 {spawn_self_arg}），并把新创建的 `TMP-xxx` 编号回复给用户，方便用户在控制台左侧切换直聊微调。**仅在用户明确要求时调用，严禁擅自或递归派生。**\n"
        "5. **回复清晰直接**：直击要点、给出取舍与关键追问，避免空泛套话。\n"
        f"{bl_block}{ref_block}{ho_block}"
        "请直接回应下方用户发起的讨论。\n"
        f"{TEMP_BOOTSTRAP_END}\n\n"
        f"{BOSS_MSG_START}\n"
        f"{clean_msg}\n"
        f"{BOSS_MSG_END}"
    )


def build_fallback_boss_system_prompt(boss_content: str, *, model: str = "") -> str:
    clean_msg = (boss_content or "").strip()
    mdl_note = f"，模型 {get_model_label(model)}" if (model or "").strip() else ""
    return (
        f"用户通过「AI 团队」插件控制台向你（最高管理员，默认蜂群模式{mdl_note}）发送了新的直聊指令，请直接回复并按需通过蜂群调度员工：\n\n"
        f"{BOSS_MSG_START}\n"
        f"{clean_msg}\n"
        f"{BOSS_MSG_END}"
    )


def extract_boss_message_text(raw_text: str, *, require_marker: bool = False) -> Optional[str]:
    text = (raw_text or "").strip()
    if not text:
        return None
    m_req = USER_REQUEST_RE.search(text)
    if m_req:
        text = m_req.group(1).strip()

    m_boss = BOSS_MSG_BLOCK_RE.search(text)
    if m_boss:
        extracted = m_boss.group(1).strip()
        return extracted or None

    if require_marker:
        return None

    if (
        BOOTSTRAP_START in text
        or INTAKE_BOOTSTRAP_START in text
        or TEMP_BOOTSTRAP_START in text
        or LEGACY_BOOTSTRAP_START in text
    ):
        cleaned = BOOTSTRAP_BLOCK_RE.sub("", text).strip()
        cleaned = re.sub(r"^(?:/swarm\s+|/team-manager\s+|/ue-manager\s+)+", "", cleaned, flags=re.IGNORECASE).strip()
        return cleaned or None

    return text


def discover_swarm_dir(
    manager_conversation_id: Optional[str],
    transcript_path: Optional[str] = None,
) -> Optional[Path]:
    if transcript_path:
        try:
            tp = Path(transcript_path).expanduser()
            cand = tp.parent.parent / "swarm"
            if cand.is_dir():
                return cand
        except OSError:
            pass
    cid = (manager_conversation_id or "").strip()
    if not cid:
        return None
    home = Path.home()
    for product in ("antigravity", "antigravity-ide", "antigravity-cli"):
        cand = home / ".gemini" / product / "brain" / cid / ".system_generated" / "swarm"
        if cand.is_dir():
            return cand
    return None


def _is_swarm_helper(name: str, role: str) -> bool:
    clean_role = (role or "").strip().lower()
    if clean_role and clean_role not in ("worker", "coordinator"):
        return True
    return bool(SWARM_HELPER_NAME_RE.match((name or "").strip()))


def _extract_worker_current_activity(act: Optional[Dict[str, Any]]) -> str:
    if not isinstance(act, dict) or not act.get("available"):
        return ""
    bg_tasks = act.get("activeBackgroundTasks") or []
    if bg_tasks:
        latest_bg = bg_tasks[-1]
        label = str(latest_bg.get("title") or latest_bg.get("command") or "终端任务").strip()
        return _truncate(f"后台运行 · {label}", 72)
    focus = str(act.get("currentFocus") or "").strip()
    if focus:
        return _truncate(focus, 72)
    events = act.get("events") or []
    verb_map = {
        "run_command": "运行",
        "read_file": "查阅",
        "write_file": "新增",
        "edit_file": "编辑",
        "post_message": "汇报",
        "swarm": "蜂群",
        "call_mcp_tool": "工具",
        "search_web": "搜索",
        "invoke_subagent": "子智能体",
        "send_message": "发消息",
    }
    fallback_thinking = ""
    for ev in reversed(events):
        if not isinstance(ev, dict):
            continue
        tools = ev.get("tools") or []
        for tc in reversed(tools):
            if not isinstance(tc, dict):
                continue
            name = str(tc.get("name") or "").strip()
            if not name or name in ("swarm_wait", "update_focus", "update_steps"):
                continue
            summary = str(tc.get("summary") or "").strip()
            verb = verb_map.get(name, name)
            label = f"{verb} {summary}".strip() if summary else verb
            return _truncate(label, 72)
        if not fallback_thinking:
            tp = str(ev.get("thinkingPreview") or "").strip()
            if tp:
                fallback_thinking = _truncate(tp, 64)
    return fallback_thinking


def parse_swarm_state(
    manager_conversation_id: Optional[str],
    *,
    transcript_path: Optional[str] = None,
    board_limit: int = 160,
    fallback_model: str = "",
) -> Dict[str, Any]:
    swarm_dir = discover_swarm_dir(manager_conversation_id, transcript_path)
    empty: Dict[str, Any] = {
        "active": False,
        "defaultEnabled": SWARM_DEFAULT_ENABLED,
        "title": "",
        "dir": str(swarm_dir) if swarm_dir else None,
        "members": [],
        "posts": [],
        "memberCount": 0,
        "helperCount": 0,
        "workingCount": 0,
        "idleCount": 0,
        "activeCloneCount": 0,
        "workingCloneCount": 0,
        "reclaimedCloneCount": 0,
        "coordinatorWakeMode": "",
        "coordinatorWaiting": False,
        "postCount": 0,
    }
    if swarm_dir is None:
        return empty

    members_file = swarm_dir / "members.json"
    board_file = swarm_dir / "board.jsonl"
    if not members_file.is_file() and not board_file.is_file():
        return empty

    title = ""
    raw_members: Dict[str, Any] = {}
    if members_file.is_file():
        try:
            data = json.loads(members_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                title = str(data.get("title") or "").strip()
                m_obj = data.get("members")
                if isinstance(m_obj, dict):
                    raw_members = m_obj
        except (OSError, json.JSONDecodeError):
            pass

    known_member_names: Dict[str, str] = {}
    for m_name, info in raw_members.items():
        if not isinstance(info, dict):
            continue
        cn = str(m_name).strip()
        mr = str(info.get("role") or "worker").strip().lower()
        if cn and cn.lower() != "coordinator" and mr != "coordinator":
            known_member_names[cn.lower()] = cn

    coord_wake_mode = ""
    parsed_members: List[Dict[str, Any]] = []
    for idx, (m_name, info) in enumerate(raw_members.items()):
        if not isinstance(info, dict):
            continue
        clean_name = str(m_name).strip()
        m_role = str(info.get("role") or "worker").strip()
        if not clean_name:
            continue
        if clean_name.lower() == "coordinator" or m_role.lower() == "coordinator":
            coord_wake_mode = str(info.get("wake_mode") or "").strip().lower()
            continue
        m_cid = str(info.get("conversation_id") or "").strip()
        m_model = str(info.get("model") or fallback_model or "").strip()
        killed = bool(info.get("killed", False))
        is_helper = _is_swarm_helper(clean_name, m_role)
        wake_mode = str(info.get("wake_mode") or "").strip().lower()
        ws_mode = str(info.get("workspace_mode") or "inherit").strip() or "inherit"

        clone_parent_name = ""
        clone_tag = ""
        if not is_helper:
            explicit_parent = str(
                info.get("added_by") or info.get("forked_from") or info.get("parent") or ""
            ).strip()
            if (
                explicit_parent
                and explicit_parent.lower() not in ("coordinator", clean_name.lower())
                and explicit_parent.lower() in known_member_names
            ):
                clone_parent_name = known_member_names[explicit_parent.lower()]
            m_clone = SWARM_CLONE_NAME_RE.match(clean_name)
            if m_clone:
                prefix_low = m_clone.group(1).lower()
                suffix_raw = m_clone.group(2)
                if not clone_parent_name and prefix_low in known_member_names and prefix_low != clean_name.lower():
                    clone_parent_name = known_member_names[prefix_low]
                if clone_parent_name:
                    clone_tag = suffix_raw
            if clone_parent_name and not clone_tag:
                parts = re.split(r"[-_]+", clean_name)
                clone_tag = parts[-1] if parts else "1"
        is_clone = bool(clone_parent_name)

        tpath: Optional[Path] = None
        if m_cid:
            try:
                sibling_tp = swarm_dir.parents[2] / m_cid / ".system_generated" / "logs" / "transcript.jsonl"
                if sibling_tp.is_file():
                    tpath = sibling_tp
            except IndexError:
                pass
            if tpath is None:
                tpath = discover_transcript_path(m_cid)

        act: Optional[Dict[str, Any]] = None
        if not killed and tpath and tpath.is_file():
            act = parse_transcript_activity(tpath, limit=6)

        pending_perm: Optional[Dict[str, Any]] = None
        has_active_bg = bool(
            act is not None
            and (act.get("activeBackgroundTasks") or [])
        )
        if killed:
            status = "dismissed"
        elif wake_mode == "working":
            status = "working"
        elif has_active_bg:
            status = "working"
        elif wake_mode in ("mentions", "all", "any", "waiting", "idle", "stopped", "paused"):
            status = "idle"
        elif act is not None:
            status = "working" if act.get("isRunningHint") else "idle"
        else:
            status = "idle" if info.get("wait_since") else "working"

        if status == "working" and act is not None:
            pb = act.get("pendingToolBatch")
            if isinstance(pb, dict) and pb.get("likelyWaitingPermission"):
                pending_perm = pb

        current_activity = _extract_worker_current_activity(act) if status == "working" else ""
        last_activity_at = act.get("lastActivityAt") if isinstance(act, dict) else None

        parsed_members.append(
            {
                "swarmName": clean_name,
                "conversationId": m_cid,
                "role": m_role,
                "model": m_model,
                "workspaceMode": ws_mode,
                "killed": killed,
                "isHelper": is_helper,
                "isClone": is_clone,
                "cloneParentName": clone_parent_name,
                "cloneTag": clone_tag,
                "status": status,
                "wakeMode": wake_mode,
                "currentActivity": current_activity,
                "lastActivityAt": last_activity_at,
                "transcriptPath": str(tpath) if tpath else None,
                "avatarColor": AVATAR_PALETTE[idx % len(AVATAR_PALETTE)],
                "waitingPermission": pending_perm,
            }
        )

    posts: List[Dict[str, Any]] = []
    total_posts = 0
    if board_file.is_file():
        try:
            with board_file.open("r", encoding="utf-8", errors="replace") as fh:
                for line_idx, raw in enumerate(fh):
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    text = str(obj.get("text") or "").strip()
                    if not text:
                        continue
                    total_posts += 1
                    seq = obj.get("seq")
                    seq_int = int(seq) if isinstance(seq, int) else (line_idx + 1)
                    agent = str(obj.get("agent") or "unknown").strip()
                    ts = str(obj.get("time") or obj.get("created_at") or utc_now_iso()).strip()
                    mentions = [m.lower() for m in SWARM_MENTION_RE.findall(text)]
                    posts.append(
                        {
                            "seq": seq_int,
                            "agent": agent,
                            "text": text,
                            "time": ts,
                            "mentions": mentions,
                        }
                    )
        except OSError:
            pass

    active_workers = [m for m in parsed_members if not m["isHelper"] and not m["isClone"] and not m["killed"]]
    active_clones = [m for m in parsed_members if m["isClone"] and not m["killed"]]
    reclaimed_clones = [m for m in parsed_members if m["isClone"] and m["killed"]]
    worker_count = len(active_workers)
    helper_count = sum(1 for m in parsed_members if m["isHelper"] and not m["killed"])
    working_count = sum(1 for m in active_workers if m["status"] == "working")
    idle_count = sum(1 for m in active_workers if m["status"] == "idle")
    working_clone_count = sum(1 for m in active_clones if m["status"] == "working")
    coord_waiting = coord_wake_mode in ("mentions", "all", "any", "waiting")
    tail_posts = posts[-max(1, board_limit) :] if board_limit > 0 else posts
    return {
        "active": bool(parsed_members or total_posts or title),
        "defaultEnabled": SWARM_DEFAULT_ENABLED,
        "title": title,
        "dir": str(swarm_dir),
        "members": parsed_members,
        "posts": tail_posts,
        "memberCount": worker_count,
        "helperCount": helper_count,
        "workingCount": working_count,
        "idleCount": idle_count,
        "activeCloneCount": len(active_clones),
        "workingCloneCount": working_clone_count,
        "reclaimedCloneCount": len(reclaimed_clones),
        "coordinatorWakeMode": coord_wake_mode,
        "coordinatorWaiting": coord_waiting,
        "postCount": total_posts,
    }


def _normalize_text_key(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def parse_manager_chat_transcript(
    transcript_path: Optional[Path],
    *,
    limit: int = 120,
) -> Dict[str, Any]:
    if transcript_path is None or not transcript_path.is_file():
        return {
            "available": False,
            "path": str(transcript_path) if transcript_path else None,
            "totalSteps": 0,
            "lastActivityAt": None,
            "isRunningHint": False,
            "messages": [],
            "liveActivity": [],
        }

    messages: List[Dict[str, Any]] = []
    pending_tools: List[Dict[str, str]] = []
    current_turn_actions: List[Dict[str, Any]] = []
    total_steps = 0
    last_activity_at: Optional[str] = None
    last_status = ""
    last_step_type = ""

    try:
        stat = transcript_path.stat()
        mtime_iso = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        mtime_iso = None

    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line_idx, raw in enumerate(fh):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue

                total_steps += 1
                step_type = str(obj.get("type") or "")
                created_at = str(obj.get("created_at") or "")
                status = str(obj.get("status") or "")
                step_index = obj.get("step_index", line_idx)
                if created_at:
                    last_activity_at = created_at
                last_status = status
                last_step_type = step_type

                if step_type in ("USER_INPUT", "SYSTEM_MESSAGE"):
                    raw_content = obj.get("content") or ""
                    if not isinstance(raw_content, str):
                        raw_content = _clean_arg_value(raw_content)
                    truncated = obj.get("truncated_fields") or []
                    if isinstance(truncated, list) and "content" in truncated:
                        full_obj = _read_full_line(transcript_path, line_idx)
                        if full_obj and isinstance(full_obj.get("content"), str):
                            raw_content = full_obj["content"]

                    boss_text = extract_boss_message_text(
                        raw_content,
                        require_marker=(step_type == "SYSTEM_MESSAGE"),
                    )
                    if boss_text:
                        pending_tools = []
                        current_turn_actions = []
                        messages.append(
                            {
                                "id": f"tr-{line_idx}",
                                "lineIndex": line_idx,
                                "stepIndex": step_index,
                                "role": "boss",
                                "senderLabel": "维护者（你）",
                                "content": boss_text,
                                "createdAt": created_at or mtime_iso or utc_now_iso(),
                                "status": "delivered",
                                "tools": [],
                                "model": "",
                                "outboxId": None,
                                "error": "",
                            }
                        )
                elif step_type == "PLANNER_RESPONSE":
                    tools_raw = obj.get("tool_calls") or []
                    tools = [_summarize_tool_call(tc) for tc in tools_raw if isinstance(tc, dict)]
                    content = str(obj.get("content") or "").strip()
                    truncated = obj.get("truncated_fields") or []
                    if content and isinstance(truncated, list) and "content" in truncated:
                        full_obj = _read_full_line(transcript_path, line_idx)
                        if full_obj and isinstance(full_obj.get("content"), str) and full_obj["content"].strip():
                            content = full_obj["content"].strip()
                    thinking = str(obj.get("thinking") or "").strip()
                    model = str(obj.get("model") or "")

                    if content:
                        attached_tools = (pending_tools + tools)[-20:]
                        pending_tools = []
                        current_turn_actions = []
                        messages.append(
                            {
                                "id": f"tr-{line_idx}",
                                "lineIndex": line_idx,
                                "stepIndex": step_index,
                                "role": "manager",
                                "senderLabel": "最高管理员",
                                "content": content,
                                "createdAt": created_at or mtime_iso or utc_now_iso(),
                                "status": status or "DONE",
                                "tools": attached_tools,
                                "model": model,
                                "outboxId": None,
                                "error": "",
                            }
                        )
                    elif tools or thinking:
                        if tools:
                            pending_tools.extend(tools)
                            pending_tools = pending_tools[-12:]
                        current_turn_actions.append(
                            {
                                "stepIndex": step_index,
                                "createdAt": created_at,
                                "status": status,
                                "tools": tools,
                                "thinkingPreview": _truncate(thinking, 180) if thinking else "",
                            }
                        )
                        current_turn_actions = current_turn_actions[-8:]
    except OSError:
        return {
            "available": False,
            "path": str(transcript_path),
            "totalSteps": 0,
            "lastActivityAt": None,
            "isRunningHint": False,
            "messages": [],
            "liveActivity": [],
        }

    tail_msgs = messages[-max(1, limit) :] if limit > 0 else messages
    is_running_hint = (
        last_status not in ("DONE", "ERROR", "CANCELLED", "")
        or bool(current_turn_actions)
        or (last_step_type == "USER_INPUT")
    )
    return {
        "available": True,
        "path": str(transcript_path),
        "totalSteps": total_steps,
        "lastActivityAt": last_activity_at or mtime_iso,
        "isRunningHint": is_running_hint,
        "messages": tail_msgs,
        "liveActivity": current_turn_actions,
    }


def _content_fingerprint(employee_id: str, direction: str, content: str) -> str:
    norm = re.sub(r"\s+", " ", (content or "").strip())
    digest = hashlib.sha256(f"{employee_id}|{direction}|{norm}".encode("utf-8")).hexdigest()
    return digest[:24]


def _parse_iso(ts: str) -> Optional[datetime]:
    if not ts:
        return None
    try:
        if ts.endswith("Z"):
            return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def resolve_brain_root(explicit: Optional[Path] = None) -> Optional[Path]:
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    env_val = os.environ.get("AGENT_TEAM_BRAIN_DIR")
    if env_val is not None:
        cleaned = env_val.strip()
        if not cleaned:
            return None
        return Path(cleaned).expanduser().resolve()
    return (Path.home() / ".gemini" / "antigravity" / "brain").resolve()


def _extract_discovered_title(first_user: str, swarm_members_path: Path) -> str:
    tm = BOOTSTRAP_TITLE_RE.search(first_user or "")
    if tm:
        t = tm.group(1).strip()
        if t:
            return _truncate(t, 48)
    if swarm_members_path.is_file():
        try:
            sw = json.loads(swarm_members_path.read_text(encoding="utf-8"))
            if isinstance(sw, dict):
                t = str(sw.get("title") or "").strip()
                if t:
                    return _truncate(t, 48)
        except (OSError, json.JSONDecodeError):
            pass
    cleaned = extract_boss_message_text(first_user or "") or ""
    cleaned = re.sub(r"(?:^|\s)/(?:swarm|team-manager|ue-manager)\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if cleaned:
        return _truncate(cleaned, 32)
    return DEFAULT_MANAGER_TITLE


def discover_brain_manager_sessions(
    brain_root: Optional[Path] = None,
    *,
    max_sessions: int = 30,
) -> List[Dict[str, Any]]:
    """Read-only scan of Antigravity brain transcripts to recover past AI Team Chief Manager sessions."""
    root = resolve_brain_root(brain_root)
    if root is None or not root.is_dir():
        return []

    worker_cids: Set[str] = set()
    try:
        entries = list(root.iterdir())
    except OSError:
        return []

    for conv_dir in entries:
        if not conv_dir.is_dir():
            continue
        members_file = conv_dir / ".system_generated" / "swarm" / "members.json"
        if not members_file.is_file():
            continue
        try:
            data = json.loads(members_file.read_text(encoding="utf-8"))
            members = data.get("members") if isinstance(data, dict) else None
            if isinstance(members, dict):
                for m_name, m_info in members.items():
                    if str(m_name).strip().lower() == "coordinator":
                        continue
                    if isinstance(m_info, dict) and m_info.get("conversation_id"):
                        worker_cids.add(str(m_info["conversation_id"]).strip())
        except (OSError, json.JSONDecodeError):
            continue

    discovered: List[Dict[str, Any]] = []
    for conv_dir in entries:
        if not conv_dir.is_dir():
            continue
        cid = conv_dir.name.strip()
        if not cid or cid in worker_cids:
            continue
        tp = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        if not tp.is_file():
            continue
        try:
            st = tp.stat()
            if st.st_size <= 0:
                continue
        except OSError:
            continue

        first_user = ""
        first_at = ""
        seen_model = ""
        try:
            with tp.open("r", encoding="utf-8", errors="replace") as fh:
                for idx, raw in enumerate(fh):
                    if idx > 24 and first_user:
                        break
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    stype = str(obj.get("type") or "")
                    if stype == "USER_INPUT" and not first_user:
                        raw_content = str(obj.get("content") or "")
                        m = USER_REQUEST_RE.search(raw_content)
                        first_user = (m.group(1) if m else raw_content).strip()
                        first_at = str(obj.get("created_at") or "").strip()
                    elif stype == "PLANNER_RESPONSE" and not seen_model:
                        mdl = str(obj.get("model") or "").strip()
                        if mdl:
                            seen_model = mdl
        except OSError:
            continue

        if not first_user:
            continue
        if INTAKE_BOOTSTRAP_START in first_user or TEMP_BOOTSTRAP_START in first_user:
            continue
        is_bootstrap = (BOOTSTRAP_START in first_user) or (LEGACY_BOOTSTRAP_START in first_user)
        is_slash = bool(SLASH_MANAGER_RE.search(first_user[:300]))
        if not (is_bootstrap or is_slash):
            continue

        swarm_members_path = conv_dir / ".system_generated" / "swarm" / "members.json"
        title = _extract_discovered_title(first_user, swarm_members_path)
        mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        created_at = first_at or mtime_iso
        model = "" if (not seen_model or seen_model in LEGACY_TIER_ALIASES) else seen_model
        discovered.append(
            {
                "conversationId": cid,
                "title": title,
                "model": model,
                "source": "bridge" if is_bootstrap else "manual",
                "transcriptPath": str(tp),
                "createdAt": created_at,
                "updatedAt": mtime_iso,
            }
        )

    discovered.sort(key=lambda item: (item["updatedAt"], item["createdAt"]), reverse=True)
    return discovered[: max(1, max_sessions)]


class TeamStore:
    """Thread-safe / multi-process-safe SQLite store for global AI Team plugin."""

    def __init__(
        self,
        data_dir: Path,
        *,
        brain_root: Optional[Path] = None,
        auto_discover_brain: bool = False,
        state_dir: Optional[Path] = None,
        hidden_backup_path: Optional[Path] = None,
        backlog_backup_path: Optional[Path] = None,
    ) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "team.db"
        self.brain_root = brain_root
        self.auto_discover_brain = auto_discover_brain
        self.state_dir = resolve_state_dir(state_dir, enabled=auto_discover_brain)
        self._maybe_seed_from_legacy_ue_state()

        self.hidden_backup_path = self._resolve_state_file(
            explicit=hidden_backup_path,
            env_var="AGENT_TEAM_HIDDEN_FILE",
            filename="hidden_managers.json",
        )
        self.backlog_backup_path = self._resolve_state_file(
            explicit=backlog_backup_path,
            env_var="AGENT_TEAM_BACKLOG_FILE",
            filename="backlog.json",
        )
        self.settings_backup_path = self._resolve_state_file(
            explicit=None,
            env_var="AGENT_TEAM_SETTINGS_FILE",
            filename="settings.json",
        )
        self.custom_roles_backup_path = self._resolve_state_file(
            explicit=None,
            env_var="AGENT_TEAM_CUSTOM_ROLES_FILE",
            filename="custom_roles.json",
        )
        self.handovers_backup_path = self._resolve_state_file(
            explicit=None,
            env_var="AGENT_TEAM_HANDOVERS_FILE",
            filename="handovers.json",
        )
        self._last_brain_scan_mono: Optional[float] = None
        self._init_schema()

    def _resolve_state_file(
        self,
        *,
        explicit: Optional[Path],
        env_var: str,
        filename: str,
    ) -> Optional[Path]:
        if explicit is not None:
            return Path(explicit).expanduser().resolve()
        env_val = os.environ.get(env_var)
        if env_val is not None:
            cleaned = env_val.strip()
            return Path(cleaned).expanduser().resolve() if cleaned else None
        if self.state_dir is not None:
            return (self.state_dir / filename).resolve()
        return None

    def _maybe_seed_from_legacy_ue_state(self) -> None:
        """One-time non-destructive seed from legacy ~/.gemini/antigravity/ue_team_state/ if present."""
        if not self.auto_discover_brain or self.state_dir is None:
            return
        default_dir = (Path.home() / ".gemini" / "antigravity" / "agent_team_state").resolve()
        if self.state_dir != default_dir:
            return
        legacy_dir = (Path.home() / ".gemini" / "antigravity" / "ue_team_state").resolve()
        if not legacy_dir.is_dir():
            return
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            for fname in ("hidden_managers.json", "backlog.json"):
                src = legacy_dir / fname
                dst = self.state_dir / fname
                if src.is_file() and not dst.is_file():
                    shutil.copy2(src, dst)
        except OSError:
            pass

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS manager_sessions (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT 'AI 团队总控',
                    workspace_path TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    transcript_path TEXT,
                    run_state TEXT NOT NULL DEFAULT 'RUN_STATE_IDLE',
                    source TEXT NOT NULL DEFAULT 'manual',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS employees (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT UNIQUE NOT NULL,
                    manager_conversation_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    role_id TEXT NOT NULL DEFAULT 'custom',
                    role_title TEXT NOT NULL,
                    department TEXT NOT NULL DEFAULT '专项小组',
                    workspace_mode TEXT NOT NULL DEFAULT 'inherit',
                    responsibilities TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'working',
                    current_task_id TEXT,
                    transcript_path TEXT,
                    avatar_color TEXT NOT NULL DEFAULT '#6366F1',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_employees_manager
                    ON employees(manager_conversation_id);
                CREATE INDEX IF NOT EXISTS idx_employees_cid
                    ON employees(conversation_id);

                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    manager_conversation_id TEXT NOT NULL,
                    employee_id TEXT NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    priority TEXT NOT NULL DEFAULT 'normal',
                    status TEXT NOT NULL DEFAULT 'in_progress',
                    review_notes TEXT NOT NULL DEFAULT '',
                    boss_notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_tasks_employee
                    ON tasks(employee_id);

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    manager_conversation_id TEXT NOT NULL,
                    employee_id TEXT NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
                    employee_conversation_id TEXT NOT NULL,
                    task_id TEXT,
                    direction TEXT NOT NULL,
                    sender_label TEXT NOT NULL,
                    recipient_label TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'mcp',
                    dedupe_key TEXT,
                    content_hash TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_messages_employee
                    ON messages(employee_id, id);
                CREATE INDEX IF NOT EXISTS idx_messages_dedupe
                    ON messages(dedupe_key);

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS boss_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL DEFAULT 'send',
                    target_manager_id TEXT,
                    content TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    workspace_path TEXT NOT NULL DEFAULT '',
                    project_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    resolved_manager_id TEXT,
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    delivered_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_boss_outbox_status
                    ON boss_outbox(status, id);

                CREATE TABLE IF NOT EXISTS hidden_managers (
                    conversation_id TEXT PRIMARY KEY,
                    hidden_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS backlog_groups (
                    name TEXT PRIMARY KEY,
                    description TEXT NOT NULL DEFAULT '',
                    color TEXT NOT NULL DEFAULT '',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS backlog_items (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    priority TEXT NOT NULL DEFAULT 'normal',
                    status TEXT NOT NULL DEFAULT 'backlog',
                    group_name TEXT NOT NULL DEFAULT '',
                    project_name TEXT NOT NULL DEFAULT '',
                    workspace_path TEXT NOT NULL DEFAULT '',
                    source_manager_id TEXT NOT NULL DEFAULT '',
                    dispatched_manager_id TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_backlog_status
                    ON backlog_items(status, updated_at);

                CREATE TABLE IF NOT EXISTS handovers (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    source_manager_id TEXT NOT NULL DEFAULT '',
                    source_manager_title TEXT NOT NULL DEFAULT '',
                    project_name TEXT NOT NULL DEFAULT '',
                    workspace_path TEXT NOT NULL DEFAULT '',
                    summary_markdown TEXT NOT NULL DEFAULT '',
                    roster_snapshot_json TEXT NOT NULL DEFAULT '[]',
                    source_transcript_path TEXT NOT NULL DEFAULT '',
                    source_board_path TEXT NOT NULL DEFAULT '',
                    generation_mode TEXT NOT NULL DEFAULT 'auto',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS temp_consultants (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    persona_id TEXT NOT NULL DEFAULT 'architect',
                    workspace_path TEXT NOT NULL DEFAULT '',
                    project_name TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    handover_id TEXT NOT NULL DEFAULT '',
                    backlog_item_id TEXT NOT NULL DEFAULT '',
                    reference_role TEXT NOT NULL DEFAULT '',
                    spawned_by TEXT NOT NULL DEFAULT '',
                    auto_archive INTEGER NOT NULL DEFAULT 1,
                    sidebar_archived INTEGER NOT NULL DEFAULT 0,
                    run_state TEXT NOT NULL DEFAULT 'RUN_STATE_IDLE',
                    transcript_path TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dispatch_queue (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    target_ref TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    extra_instruction TEXT NOT NULL DEFAULT '',
                    manager_conversation_id TEXT NOT NULL DEFAULT '',
                    start_new_manager INTEGER NOT NULL DEFAULT 0,
                    require_approval INTEGER NOT NULL DEFAULT 0,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'queued',
                    error TEXT,
                    outbox_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    dispatched_at TEXT
                );
                """
            )
            self._ensure_columns(
                conn,
                "manager_sessions",
                (
                    ("model", "TEXT NOT NULL DEFAULT ''"),
                    ("transcript_path", "TEXT"),
                    ("run_state", "TEXT NOT NULL DEFAULT 'RUN_STATE_IDLE'"),
                    ("source", "TEXT NOT NULL DEFAULT 'manual'"),
                    ("sidebar_archived", "INTEGER NOT NULL DEFAULT 0"),
                    ("desired_archived", "INTEGER NOT NULL DEFAULT 0"),
                ),
            )
            self._ensure_columns(
                conn,
                "boss_outbox",
                (
                    ("workspace_path", "TEXT NOT NULL DEFAULT ''"),
                    ("project_id", "TEXT NOT NULL DEFAULT ''"),
                    ("channel", "TEXT NOT NULL DEFAULT 'manager'"),
                    ("auto_archive", "INTEGER"),
                ),
            )
            self._ensure_columns(
                conn,
                "backlog_items",
                (
                    ("group_name", "TEXT NOT NULL DEFAULT ''"),
                    ("project_name", "TEXT NOT NULL DEFAULT ''"),
                    ("workspace_path", "TEXT NOT NULL DEFAULT ''"),
                    ("item_type", "TEXT NOT NULL DEFAULT 'feature'"),
                    ("repro_steps", "TEXT NOT NULL DEFAULT ''"),
                    ("attachments_json", "TEXT NOT NULL DEFAULT '[]'"),
                ),
            )
            self._ensure_columns(
                conn,
                "temp_consultants",
                (
                    ("backlog_item_id", "TEXT NOT NULL DEFAULT ''"),
                    ("reference_role", "TEXT NOT NULL DEFAULT ''"),
                    ("spawned_by", "TEXT NOT NULL DEFAULT ''"),
                ),
            )

    @staticmethod
    def _ensure_columns(conn: sqlite3.Connection, table: str, specs: Tuple[Tuple[str, str], ...]) -> None:
        existing = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col_name, col_def in specs:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    def _next_code(self, conn: sqlite3.Connection, table: str, prefix: str, pad: int) -> str:
        rows = conn.execute(f"SELECT id FROM {table}").fetchall()
        max_num = 0
        pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
        for row in rows:
            m = pattern.match(str(row["id"]))
            if m:
                max_num = max(max_num, int(m.group(1)))
        return f"{prefix}-{max_num + 1:0{pad}d}"

    @staticmethod
    def _write_json_atomic(path: Optional[Path], payload: Any) -> None:
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    @staticmethod
    def _read_json_file(path: Optional[Path]) -> Any:
        if path is None or not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    # ---- Preferences (configurable model & collaboration policy) ----

    def get_preferences(self) -> Dict[str, Any]:
        raw = self.get_setting("preferences_json")
        stored: Dict[str, Any] = {}
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    stored = parsed
            except json.JSONDecodeError:
                stored = {}
        elif self.settings_backup_path is not None:
            backup = self._read_json_file(self.settings_backup_path)
            if isinstance(backup, dict):
                cand = backup.get("preferences") if isinstance(backup.get("preferences"), dict) else backup
                if isinstance(cand, dict):
                    stored = cand
                    self.set_setting("preferences_json", json.dumps(stored, ensure_ascii=False))

        merged = dict(DEFAULT_PREFERENCES)
        for key in DEFAULT_PREFERENCES:
            if key in stored and stored[key] is not None:
                merged[key] = stored[key]
        merged["defaultModel"] = str(merged.get("defaultModel") or "").strip()
        if merged["defaultModel"] in LEGACY_TIER_ALIASES:
            merged["defaultModel"] = ""
        merged["intakeModel"] = str(merged.get("intakeModel") or "").strip()
        if merged["intakeModel"] in LEGACY_TIER_ALIASES:
            merged["intakeModel"] = ""
        merged["enforceUniformModel"] = bool(merged.get("enforceUniformModel", False))
        merged["requireApprovalBeforeEdit"] = bool(merged.get("requireApprovalBeforeEdit", True))
        merged["enableParallelClones"] = bool(merged.get("enableParallelClones", True))
        merged["autoArchiveTeamSessions"] = bool(merged.get("autoArchiveTeamSessions", False))
        merged["defaultWorkspacePath"] = str(merged.get("defaultWorkspacePath") or "").strip()
        merged["defaultManagerTitle"] = (
            str(merged.get("defaultManagerTitle") or "").strip() or DEFAULT_MANAGER_TITLE
        )
        merged["defaultModelLabel"] = get_model_label(merged["defaultModel"])
        merged["intakeModelLabel"] = (
            get_model_label(merged["intakeModel"]) if merged["intakeModel"] else "跟随全局默认模型"
        )
        merged["modelPresets"] = [dict(p) for p in MODEL_PRESETS]
        merged["stateDir"] = str(self.state_dir) if self.state_dir else ""
        return merged

    def update_preferences(
        self,
        *,
        default_model: Optional[str] = None,
        intake_model: Optional[str] = None,
        enforce_uniform_model: Optional[bool] = None,
        require_approval_before_edit: Optional[bool] = None,
        enable_parallel_clones: Optional[bool] = None,
        auto_archive_team_sessions: Optional[bool] = None,
        default_workspace_path: Optional[str] = None,
        default_manager_title: Optional[str] = None,
    ) -> Dict[str, Any]:
        cur = self.get_preferences()
        clean: Dict[str, Any] = {k: cur[k] for k in DEFAULT_PREFERENCES}
        if default_model is not None:
            mdl = str(default_model).strip()
            clean["defaultModel"] = "" if mdl in LEGACY_TIER_ALIASES else mdl
        if intake_model is not None:
            imdl = str(intake_model).strip()
            clean["intakeModel"] = "" if imdl in LEGACY_TIER_ALIASES else imdl
        if enforce_uniform_model is not None:
            clean["enforceUniformModel"] = bool(enforce_uniform_model)
        if require_approval_before_edit is not None:
            clean["requireApprovalBeforeEdit"] = bool(require_approval_before_edit)
        if enable_parallel_clones is not None:
            clean["enableParallelClones"] = bool(enable_parallel_clones)
        if auto_archive_team_sessions is not None:
            clean["autoArchiveTeamSessions"] = bool(auto_archive_team_sessions)
        if default_workspace_path is not None:
            clean["defaultWorkspacePath"] = str(default_workspace_path).strip()
        if default_manager_title is not None:
            clean["defaultManagerTitle"] = str(default_manager_title).strip() or DEFAULT_MANAGER_TITLE

        self.set_settings(
            {
                "preferences_json": json.dumps(clean, ensure_ascii=False),
                "default_model": clean["defaultModel"],
            }
        )
        self._write_json_atomic(
            self.settings_backup_path,
            {"updatedAt": utc_now_iso(), "preferences": clean},
        )
        return self.get_preferences()

    def get_default_model(self) -> str:
        return str(self.get_preferences().get("defaultModel") or "")

    def set_default_model(self, model: str) -> str:
        updated = self.update_preferences(default_model=model)
        return str(updated["defaultModel"])

    # ---- Multi-project workspace registry ----

    def save_known_projects(self, projects: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        cleaned: List[Dict[str, Any]] = []
        seen_paths: Set[str] = set()
        now = utc_now_iso()
        for item in projects:
            if not isinstance(item, dict):
                continue
            ws_raw = str(item.get("workspacePath") or "").strip()
            proj_id = str(item.get("projectId") or "").strip()
            if not ws_raw and not proj_id:
                continue
            ws_norm = ""
            if ws_raw:
                try:
                    ws_norm = str(Path(ws_raw).expanduser().resolve())
                except OSError:
                    ws_norm = ws_raw
            dedupe_key = ws_norm.lower() if ws_norm else f"pid:{proj_id}"
            if dedupe_key in seen_paths:
                continue
            seen_paths.add(dedupe_key)
            name = str(item.get("name") or "").strip() or (Path(ws_norm).name if ws_norm else proj_id[:8])
            has_role_overlay = bool(
                ws_norm
                and (
                    (Path(ws_norm) / ".agents" / "team-roles.json").is_file()
                    or (Path(ws_norm) / ".agent" / "team-roles.json").is_file()
                )
            )
            cleaned.append(
                {
                    "projectId": proj_id,
                    "workspacePath": ws_norm,
                    "name": name,
                    "hasProjectRoles": has_role_overlay,
                    "lastSeenAt": str(item.get("lastSeenAt") or now),
                }
            )
        self.set_setting("known_projects_json", json.dumps(cleaned, ensure_ascii=False))
        return cleaned

    def get_known_projects(self) -> List[Dict[str, Any]]:
        raw = self.get_setting("known_projects_json")
        base: List[Dict[str, Any]] = []
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    base = [x for x in parsed if isinstance(x, dict)]
            except json.JSONDecodeError:
                base = []

        seen: Set[str] = set()
        out: List[Dict[str, Any]] = []

        def _push(ws_raw: str, proj_id: str = "", name: str = "", last_seen: str = "") -> None:
            ws_clean = (ws_raw or "").strip()
            pid_clean = (proj_id or "").strip()
            if not ws_clean and not pid_clean:
                return
            ws_norm = ""
            if ws_clean:
                try:
                    ws_norm = str(Path(ws_clean).expanduser().resolve())
                except OSError:
                    ws_norm = ws_clean
            key = ws_norm.lower() if ws_norm else f"pid:{pid_clean}"
            if key in seen:
                # Fill missing projectId on existing entry if available
                if pid_clean:
                    for existing in out:
                        if existing["workspacePath"].lower() == ws_norm.lower() and not existing["projectId"]:
                            existing["projectId"] = pid_clean
                return
            seen.add(key)
            has_overlay = bool(
                ws_norm
                and (
                    (Path(ws_norm) / ".agents" / "team-roles.json").is_file()
                    or (Path(ws_norm) / ".agent" / "team-roles.json").is_file()
                )
            )
            out.append(
                {
                    "projectId": pid_clean,
                    "workspacePath": ws_norm,
                    "name": (name or "").strip() or (Path(ws_norm).name if ws_norm else pid_clean[:8]),
                    "hasProjectRoles": has_overlay,
                    "lastSeenAt": last_seen or "",
                }
            )

        for item in base:
            _push(
                str(item.get("workspacePath") or ""),
                str(item.get("projectId") or ""),
                str(item.get("name") or ""),
                str(item.get("lastSeenAt") or ""),
            )

        # Merge default workspace & active manager workspaces
        pref_ws = str(self.get_preferences().get("defaultWorkspacePath") or "").strip()
        if pref_ws:
            _push(pref_ws)
        setting_ws = (self.get_setting("workspace_path") or "").strip()
        if setting_ws:
            _push(setting_ws, self.get_setting("project_id") or "")
        if self.db_path.is_file():
            try:
                with self._connect() as conn:
                    for row in conn.execute(
                        "SELECT DISTINCT workspace_path FROM manager_sessions WHERE workspace_path != '' ORDER BY updated_at DESC"
                    ).fetchall():
                        _push(str(row["workspace_path"]))
            except sqlite3.Error:
                pass
        return out

    # ---- 3-Tier Role Templates (builtin + custom + project overlay) ----

    def list_custom_roles(self) -> List[Dict[str, Any]]:
        raw = self.get_setting("custom_roles_json")
        raw_list: List[Any] = []
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    raw_list = parsed
            except json.JSONDecodeError:
                raw_list = []
        elif self.custom_roles_backup_path is not None:
            backup = self._read_json_file(self.custom_roles_backup_path)
            if isinstance(backup, dict) and isinstance(backup.get("roles"), list):
                raw_list = backup["roles"]
            elif isinstance(backup, list):
                raw_list = backup
            if raw_list:
                self.set_setting("custom_roles_json", json.dumps(raw_list, ensure_ascii=False))

        out: List[Dict[str, Any]] = []
        for idx, item in enumerate(raw_list):
            if isinstance(item, dict):
                norm = _normalize_role_dict(item, source="custom", fallback_idx=idx)
                if norm:
                    out.append(norm)
        return out

    def _save_custom_roles(self, roles: List[Dict[str, Any]]) -> None:
        self.set_setting("custom_roles_json", json.dumps(roles, ensure_ascii=False))
        self._write_json_atomic(
            self.custom_roles_backup_path,
            {"updatedAt": utc_now_iso(), "roles": roles},
        )

    def upsert_custom_role(
        self,
        *,
        role_id: str,
        role_title: str,
        department: str = "专项小组",
        color: str = "",
        short_code: str = "",
        writable: bool = True,
        default_workspace: str = "inherit",
        prefixes: Any = None,
        suggested_names: Any = None,
        responsibilities: str = "",
        system_prompt: str = "",
    ) -> Dict[str, Any]:
        norm = _normalize_role_dict(
            {
                "role_id": role_id,
                "role_title": role_title,
                "department": department,
                "color": color,
                "short_code": short_code,
                "writable": writable,
                "default_workspace": default_workspace,
                "prefixes": prefixes,
                "suggested_names": suggested_names,
                "responsibilities": responsibilities,
                "system_prompt": system_prompt,
            },
            source="custom",
            fallback_idx=len(self.list_custom_roles()),
        )
        if norm is None:
            raise ValueError("岗位 ID 与岗位名称不能为空。")
        roles = self.list_custom_roles()
        updated = False
        for i, existing in enumerate(roles):
            if existing["role_id"] == norm["role_id"]:
                roles[i] = norm
                updated = True
                break
        if not updated:
            roles.append(norm)
        self._save_custom_roles(roles)
        return {"role": norm, "customRoles": roles}

    def delete_custom_role(self, role_id: str) -> Dict[str, Any]:
        key = (role_id or "").strip().lower()
        if not key:
            raise ValueError("岗位 ID 不能为空。")
        roles = self.list_custom_roles()
        next_roles = [r for r in roles if r["role_id"].lower() != key]
        if len(next_roles) == len(roles):
            raise ValueError(f"未找到自定义岗位：{role_id}")
        self._save_custom_roles(next_roles)
        return {"deletedRoleId": key, "customRoles": next_roles}

    def _resolve_effective_workspace(self, workspace_path: Optional[str] = None) -> str:
        if (workspace_path or "").strip():
            return str(workspace_path).strip()
        if self.db_path.is_file():
            try:
                with self._connect() as conn:
                    row = conn.execute(
                        "SELECT workspace_path FROM manager_sessions WHERE is_active = 1 AND workspace_path != '' ORDER BY updated_at DESC LIMIT 1"
                    ).fetchone()
                    if row and str(row["workspace_path"]).strip():
                        return str(row["workspace_path"]).strip()
            except sqlite3.Error:
                pass
        pref_ws = str(self.get_preferences().get("defaultWorkspacePath") or "").strip()
        if pref_ws:
            return pref_ws
        return (self.get_setting("workspace_path") or "").strip()

    def get_role_catalog(self, workspace_path: Optional[str] = None) -> Dict[str, Any]:
        eff_ws = self._resolve_effective_workspace(workspace_path)
        overlay = load_project_role_overlay(eff_ws)
        custom_roles = self.list_custom_roles()

        merged_order: List[str] = []
        merged_map: Dict[str, Dict[str, Any]] = {}

        def _put(item: Dict[str, Any]) -> None:
            rid = item["role_id"]
            if rid not in merged_map:
                merged_order.append(rid)
            merged_map[rid] = dict(item)

        replace_builtins = bool(overlay and overlay.get("replaceBuiltins") and overlay.get("roles"))
        if not replace_builtins:
            for item in DEFAULT_ROLE_TEMPLATES:
                _put(item)
        for item in custom_roles:
            _put(item)
        if overlay and overlay.get("roles"):
            for item in overlay["roles"]:
                _put(item)

        final_roles = [merged_map[rid] for rid in merged_order]
        tags: List[str] = []
        if overlay and overlay.get("backlogTags"):
            tags.extend(overlay["backlogTags"])
        for t in DEFAULT_BACKLOG_TAGS:
            if t not in tags:
                tags.append(t)

        return {
            "roles": final_roles,
            "customRoleCount": len(custom_roles),
            "workspacePath": eff_ws,
            "projectOverlay": (
                {
                    "active": True,
                    "projectName": overlay["projectName"],
                    "configPath": overlay["configPath"],
                    "replaceBuiltins": overlay["replaceBuiltins"],
                    "roleCount": len(overlay["roles"]),
                }
                if overlay
                else {
                    "active": False,
                    "projectName": Path(eff_ws).name if eff_ws else "",
                    "configPath": "",
                    "replaceBuiltins": False,
                    "roleCount": 0,
                }
            ),
            "backlogTags": tags,
        }

    def list_role_templates(self, workspace_path: Optional[str] = None) -> List[Dict[str, Any]]:
        return self.get_role_catalog(workspace_path)["roles"]

    def get_allowed_file_roots(self) -> List[Path]:
        """Return trusted local root directories permitted for console file preview / open."""
        roots: List[Path] = []
        seen: Set[str] = set()

        def _add(p: Optional[Path]) -> None:
            if p is None:
                return
            try:
                rp = p.expanduser().resolve()
            except OSError:
                return
            key = str(rp)
            if key not in seen:
                seen.add(key)
                roots.append(rp)

        # 1. All known project workspaces
        for proj in self.get_known_projects():
            ws = str(proj.get("workspacePath") or "").strip()
            if ws:
                _add(Path(ws))
        # 2. Active settings / manager session workspaces
        ws_setting = self.get_setting("workspace_path")
        if ws_setting:
            _add(Path(ws_setting))
        if self.db_path.is_file():
            try:
                with self._connect() as conn:
                    for row in conn.execute(
                        "SELECT DISTINCT workspace_path FROM manager_sessions WHERE workspace_path != ''"
                    ).fetchall():
                        _add(Path(str(row["workspace_path"])))
            except sqlite3.Error:
                pass
        # 3. Antigravity brain root (HTML prototypes, artifacts, screenshots)
        br = resolve_brain_root(self.brain_root)
        if br is not None:
            _add(br)
        _add(Path.home() / ".gemini" / "antigravity" / "brain")
        # 4. Plugin data dir & state dir
        _add(self.data_dir)
        if self.state_dir is not None:
            _add(self.state_dir)
        return roots

    def open_local_file(
        self,
        path_or_uri: str,
        *,
        reveal: bool = False,
        dry_run: bool = False,
        allowed_roots: Optional[List[Path]] = None,
    ) -> Dict[str, Any]:
        return open_safe_local_file(
            path_or_uri,
            allowed_roots=allowed_roots if allowed_roots is not None else self.get_allowed_file_roots(),
            reveal=reveal,
            dry_run=dry_run,
        )

    def read_local_file(
        self,
        path_or_uri: str,
        *,
        start_line: Optional[int] = None,
        max_lines: int = 240,
        allowed_roots: Optional[List[Path]] = None,
    ) -> Dict[str, Any]:
        return read_safe_local_file(
            path_or_uri,
            allowed_roots=allowed_roots if allowed_roots is not None else self.get_allowed_file_roots(),
            start_line=start_line,
            max_lines=max_lines,
        )

    def _attachments_dir(self) -> Path:
        base = self.state_dir if self.state_dir is not None else self.data_dir
        target = (base / "attachments").resolve()
        target.mkdir(parents=True, exist_ok=True)
        return target

    def resolve_preview_dir(self, temp_id: str = "", *, create: bool = True) -> Path:
        base = self.state_dir if self.state_dir is not None else self.data_dir
        clean_tid = re.sub(r"[^A-Za-z0-9_-]", "", (temp_id or "").strip())
        target = (base / "previews" / clean_tid).resolve() if clean_tid else (base / "previews").resolve()
        if create:
            target.mkdir(parents=True, exist_ok=True)
        return target

    def resolve_reference_role_summary(self, reference_role: str, workspace_path: str = "") -> str:
        ref = (reference_role or "").strip()
        if not ref:
            return ""
        ref_low = ref.lower()
        roles = self.list_role_templates(workspace_path=workspace_path or None)
        matched_emp: Optional[Dict[str, Any]] = None
        matched_role: Optional[Dict[str, Any]] = None

        try:
            all_emps = self.get_dashboard(include_dismissed=False, message_limit=1).get("employees") or []
        except Exception:
            all_emps = []

        for emp in all_emps:
            if not isinstance(emp, dict) or emp.get("isClone") or emp.get("isSwarmHelper"):
                continue
            name = str(emp.get("name") or "")
            sname = str(emp.get("swarmName") or "")
            rid = str(emp.get("roleId") or "")
            rtitle = str(emp.get("roleTitle") or "")
            if ref_low in {name.lower(), sname.lower(), rid.lower(), rtitle.lower()} or (
                len(ref_low) >= 2 and (ref_low in name.lower() or ref_low in sname.lower() or ref_low in rtitle.lower())
            ):
                matched_emp = {
                    "name": name,
                    "swarmName": sname,
                    "roleId": rid,
                    "roleTitle": rtitle,
                    "department": str(emp.get("department") or ""),
                    "responsibilities": str(emp.get("responsibilities") or ""),
                }
                break

        for role in roles:
            rid = str(role.get("role_id") or "").lower()
            rtitle = str(role.get("role_title") or "").lower()
            code = str(role.get("short_code") or "").lower()
            sugg = [str(x).lower() for x in (role.get("suggested_names") or [])]
            if matched_emp and matched_emp.get("roleId") and rid == matched_emp["roleId"].lower():
                matched_role = role
                break
            if ref_low in {rid, rtitle, code} or ref_low in sugg or (
                len(ref_low) >= 2 and (ref_low in rtitle or any(ref_low in s for s in sugg))
            ):
                matched_role = role
                break

        lines = ["### 参考岗位 / 员工风格规范（只读参考，严禁打扰或唤醒对方）"]
        if matched_emp:
            tag = f"（`{matched_emp['swarmName']}`）" if matched_emp.get("swarmName") else ""
            dept = f" · {matched_emp['department']}" if matched_emp.get("department") else ""
            lines.append(f"- 参考在岗员工：{matched_emp['name']}{tag} — {matched_emp['roleTitle']}{dept}")
            if matched_emp.get("responsibilities"):
                lines.append(f"- 当前职责摘要：{matched_emp['responsibilities']}")
        if matched_role:
            lines.append(f"- 对应岗位模板：{matched_role.get('role_title', '')}（`{matched_role.get('role_id', '')}` · {matched_role.get('department', '')}）")
            prefixes = [str(p) for p in (matched_role.get("prefixes") or []) if str(p).strip()]
            if prefixes:
                lines.append(f"- 相关只读参考路径前缀：{', '.join(f'`{p}`' for p in prefixes)}")
            if matched_role.get("responsibilities"):
                lines.append(f"- 岗位规范与审美/边界要求：{matched_role['responsibilities']}")
        if not matched_emp and not matched_role:
            lines.append(f"- 用户指定参考风格/岗位：{ref}（请只读查阅仓库中与之相关的现有界面/代码风格保持一致）")
        lines.append("- 说明：以上仅作为你只读参考仓库既有风格的线索；严禁修改上述目录源码，也严禁通过 `swarm` 联系对方。")
        return "\n".join(lines)

    @staticmethod
    def _normalize_backlog_attachments(raw_att: Any) -> List[Dict[str, str]]:
        if raw_att is None:
            return []
        if isinstance(raw_att, str):
            raw_str = raw_att.strip()
            if not raw_str:
                return []
            try:
                parsed = json.loads(raw_str)
                items_raw = parsed if isinstance(parsed, list) else [raw_str]
            except json.JSONDecodeError:
                items_raw = [line.strip() for line in raw_str.splitlines() if line.strip()]
        elif isinstance(raw_att, (list, tuple)):
            items_raw = list(raw_att)
        else:
            return []

        out: List[Dict[str, str]] = []
        seen: Set[str] = set()
        for entry in items_raw:
            path_str = ""
            name_str = ""
            if isinstance(entry, str):
                path_str = entry.strip()
            elif isinstance(entry, dict):
                path_str = str(entry.get("path") or entry.get("uri") or "").strip()
                name_str = str(entry.get("name") or "").strip()
            if not path_str:
                continue
            if path_str.lower().startswith("file://"):
                clean_p, _, _ = _parse_local_path_and_lines(path_str)
                path_str = clean_p
            key = path_str.replace("\\", "/")
            if key in seen:
                continue
            seen.add(key)
            if not name_str:
                name_str = Path(path_str).name if ("/" in path_str or "\\" in path_str) else path_str
            try:
                uri = Path(path_str).expanduser().as_uri() if Path(path_str).is_absolute() else ""
            except ValueError:
                uri = ""
            out.append({"name": _truncate(name_str, 80), "path": path_str, "uri": uri})
            if len(out) >= 12:
                break
        return out

    def save_backlog_attachment(
        self,
        *,
        data_base64: str,
        filename: str = "screenshot.png",
        mime_type: str = "",
    ) -> Dict[str, Any]:
        raw_b64 = (data_base64 or "").strip()
        if not raw_b64:
            raise ValueError("截图内容不能为空。")
        detected_mime = (mime_type or "").strip().lower()
        if raw_b64.startswith("data:"):
            m_data = re.match(r"^data:([^;,]+);base64,(.*)$", raw_b64, re.DOTALL | re.IGNORECASE)
            if not m_data:
                raise ValueError("不支持的 data URL 格式（仅支持 base64 图片）。")
            detected_mime = m_data.group(1).strip().lower()
            raw_b64 = m_data.group(2).strip()

        try:
            payload = base64.b64decode(raw_b64, validate=True)
        except Exception as exc:
            raise ValueError(f"Base64 解码失败：{exc}") from exc
        if not payload:
            raise ValueError("图片数据为空。")
        if len(payload) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"单张截图不能超过 {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB。")

        ext = MIME_TO_IMAGE_EXT.get(detected_mime, "")
        orig_name = Path((filename or "screenshot.png").strip()).name
        orig_ext = Path(orig_name).suffix.lower()
        if not ext and orig_ext in ALLOWED_IMAGE_ATTACHMENT_EXTS:
            ext = orig_ext
        if not ext:
            if payload.startswith(b"\x89PNG\r\n\x1a\n"):
                ext = ".png"
            elif payload.startswith(b"\xff\xd8\xff"):
                ext = ".jpg"
            elif payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
                ext = ".webp"
            elif payload[:6] in (b"GIF87a", b"GIF89a"):
                ext = ".gif"
            else:
                raise ValueError("仅支持 PNG / JPG / WEBP / GIF 图片截图。")

        safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(orig_name).stem).strip("-._")[:32] or "shot"
        ts_tag = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        rand_hex = secrets.token_hex(3)
        final_name = f"{safe_stem}-{ts_tag}-{rand_hex}{ext}"
        att_dir = self._attachments_dir()
        target = (att_dir / final_name).resolve()
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(payload)
        tmp.replace(target)

        return {
            "name": final_name,
            "path": str(target),
            "uri": target.as_uri(),
            "sizeBytes": len(payload),
            "mimeType": ALLOWED_IMAGE_ATTACHMENT_EXTS.get(ext, "image/png"),
        }

    def get_attachment_preview(self, path_or_uri: str, *, max_bytes: int = 3 * 1024 * 1024) -> Dict[str, Any]:
        resolved, _, _ = resolve_safe_local_file(
            path_or_uri,
            allowed_roots=self.get_allowed_file_roots(),
            require_text=False,
        )
        ext = resolved.suffix.lower()
        mime = ALLOWED_IMAGE_ATTACHMENT_EXTS.get(ext)
        if not mime:
            raise PermissionError(f"不支持内嵌预览非图片附件：{ext or '无后缀'}")
        raw_bytes = resolved.read_bytes()
        if len(raw_bytes) > max_bytes:
            raise ValueError("图片体积超过内嵌预览限制，请点击用系统看图打开。")
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        return {
            "name": resolved.name,
            "path": str(resolved),
            "uri": resolved.as_uri(),
            "mimeType": mime,
            "dataUrl": f"data:{mime};base64,{b64}",
            "sizeBytes": len(raw_bytes),
        }

    # ---- Portable Export / Import (cross-machine / cross-account migration) ----

    def export_portable_state(self) -> Dict[str, Any]:
        prefs_full = self.get_preferences()
        prefs_clean = {k: prefs_full[k] for k in DEFAULT_PREFERENCES}
        custom_roles = self.list_custom_roles()
        backlog_items = self.list_backlog_items(include_archived=True)
        backlog_groups = self.list_backlog_groups()
        handovers = self.list_handovers()
        with self._connect() as conn:
            hidden_ids = sorted(self._load_hidden_ids(conn))
        return {
            "schemaVersion": 1,
            "plugin": PLUGIN_NAME,
            "exportedAt": utc_now_iso(),
            "preferences": prefs_clean,
            "customRoles": custom_roles,
            "backlogGroups": backlog_groups,
            "backlogItems": backlog_items,
            "handovers": handovers,
            "hiddenManagerIds": hidden_ids,
        }

    def import_portable_state(self, bundle: Dict[str, Any], *, merge: bool = True) -> Dict[str, Any]:
        if not isinstance(bundle, dict):
            raise ValueError("导入数据必须是合法的 JSON 对象。")

        imported_prefs = False
        raw_prefs = bundle.get("preferences")
        if isinstance(raw_prefs, dict):
            self.update_preferences(
                default_model=raw_prefs.get("defaultModel"),
                intake_model=raw_prefs.get("intakeModel"),
                enforce_uniform_model=raw_prefs.get("enforceUniformModel"),
                require_approval_before_edit=raw_prefs.get("requireApprovalBeforeEdit"),
                enable_parallel_clones=raw_prefs.get("enableParallelClones"),
                auto_archive_team_sessions=raw_prefs.get("autoArchiveTeamSessions"),
                default_workspace_path=raw_prefs.get("defaultWorkspacePath"),
                default_manager_title=raw_prefs.get("defaultManagerTitle"),
            )
            imported_prefs = True

        imported_roles = 0
        raw_roles = bundle.get("customRoles")
        if isinstance(raw_roles, list):
            existing_roles = self.list_custom_roles() if merge else []
            by_id = {r["role_id"]: r for r in existing_roles}
            order = [r["role_id"] for r in existing_roles]
            for idx, item in enumerate(raw_roles):
                if not isinstance(item, dict):
                    continue
                norm = _normalize_role_dict(item, source="custom", fallback_idx=idx)
                if norm:
                    if norm["role_id"] not in by_id:
                        order.append(norm["role_id"])
                    by_id[norm["role_id"]] = norm
                    imported_roles += 1
            self._save_custom_roles([by_id[k] for k in order])

        imported_groups = 0
        imported_backlog = 0
        raw_groups = bundle.get("backlogGroups")
        raw_backlog = bundle.get("backlogItems")
        if isinstance(raw_groups, list) or isinstance(raw_backlog, list):
            now = utc_now_iso()
            with self._connect() as conn:
                self._ensure_backlog_hydrated(conn)
                if not merge:
                    if isinstance(raw_backlog, list):
                        conn.execute("DELETE FROM backlog_items")
                    if isinstance(raw_groups, list):
                        conn.execute("DELETE FROM backlog_groups")
                if isinstance(raw_groups, list):
                    for idx, grp in enumerate(raw_groups):
                        if not isinstance(grp, dict):
                            continue
                        gname = self._normalize_group_name(grp.get("name"))
                        if not gname:
                            continue
                        self._ensure_backlog_group_in_conn(
                            conn,
                            gname,
                            description=str(grp.get("description") or "").strip(),
                            color=str(grp.get("color") or "").strip(),
                            sort_order=int(grp.get("sortOrder") or idx),
                            now=now,
                            overwrite_meta=True,
                        )
                        imported_groups += 1
                if isinstance(raw_backlog, list):
                    for it in raw_backlog:
                        if not isinstance(it, dict):
                            continue
                        title = str(it.get("title") or "").strip()
                        if not title:
                            continue
                        itype = str(it.get("itemType") or it.get("item_type") or "").strip().lower()
                        bid = str(it.get("id") or "").strip()
                        if itype not in VALID_BACKLOG_TYPES:
                            itype = "bug" if bid.upper().startswith("BUG-") else "feature"
                        if not bid:
                            bid = self._next_code(conn, "backlog_items", "BUG" if itype == "bug" else "REQ", 3)
                        tags = self._normalize_backlog_tags(it.get("tags"))
                        attachments = self._normalize_backlog_attachments(it.get("attachments"))
                        prio = str(it.get("priority") or "normal").strip().lower()
                        if prio not in VALID_PRIORITIES:
                            prio = "normal"
                        st = str(it.get("status") or "backlog").strip().lower()
                        if st not in VALID_BACKLOG_STATUSES:
                            st = "backlog"
                        gname = self._normalize_group_name(it.get("groupName"))
                        if gname:
                            self._ensure_backlog_group_in_conn(conn, gname, now=now)
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO backlog_items (
                                id, title, description, tags_json, priority, status,
                                group_name, project_name, workspace_path, source_manager_id,
                                dispatched_manager_id, notes, item_type, repro_steps,
                                attachments_json, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                bid,
                                title,
                                str(it.get("description") or "").strip(),
                                json.dumps(tags, ensure_ascii=False),
                                prio,
                                st,
                                gname,
                                str(it.get("projectName") or "").strip(),
                                str(it.get("workspacePath") or "").strip(),
                                str(it.get("sourceManagerId") or "").strip(),
                                str(it.get("dispatchedManagerId") or "").strip(),
                                str(it.get("notes") or "").strip(),
                                itype,
                                str(it.get("reproSteps") or it.get("repro_steps") or "").strip(),
                                json.dumps(attachments, ensure_ascii=False),
                                str(it.get("createdAt") or now),
                                str(it.get("updatedAt") or now),
                            ),
                        )
                        imported_backlog += 1
                all_items = self._fetch_all_backlog_in_conn(conn)
                all_groups = self._fetch_all_backlog_groups_in_conn(conn, items=all_items)
            self._write_backlog_backup(all_items, all_groups)

        imported_handovers = 0
        raw_handovers = bundle.get("handovers")
        if isinstance(raw_handovers, list):
            now = utc_now_iso()
            with self._connect() as conn:
                self._ensure_handovers_hydrated(conn)
                if not merge:
                    conn.execute("DELETE FROM handovers")
                for ho in raw_handovers:
                    if not isinstance(ho, dict):
                        continue
                    summary_md = str(ho.get("summaryMarkdown") or ho.get("summary_markdown") or "").strip()
                    title = str(ho.get("title") or "").strip()
                    if not title and not summary_md:
                        continue
                    hid = str(ho.get("id") or "").strip() or self._next_code(conn, "handovers", "HO", 3)
                    roster = self._normalize_handover_roster(ho.get("rosterSnapshot") or ho.get("roster_snapshot"))
                    mode = str(ho.get("generationMode") or ho.get("generation_mode") or "manual").strip().lower()
                    if mode not in ("auto", "ai_summary", "manual"):
                        mode = "manual"
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO handovers (
                            id, title, source_manager_id, source_manager_title,
                            project_name, workspace_path, summary_markdown,
                            roster_snapshot_json, source_transcript_path, source_board_path,
                            generation_mode, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            hid,
                            title or f"交接档案 {hid}",
                            str(ho.get("sourceManagerId") or "").strip(),
                            str(ho.get("sourceManagerTitle") or "").strip(),
                            str(ho.get("projectName") or "").strip(),
                            str(ho.get("workspacePath") or "").strip(),
                            summary_md,
                            json.dumps(roster, ensure_ascii=False),
                            str(ho.get("sourceTranscriptPath") or "").strip(),
                            str(ho.get("sourceBoardPath") or "").strip(),
                            mode,
                            str(ho.get("createdAt") or now),
                            str(ho.get("updatedAt") or now),
                        ),
                    )
                    imported_handovers += 1
                all_hos = self._fetch_all_handovers_in_conn(conn)
            self._write_handovers_backup(all_hos)

        imported_hidden = 0
        raw_hidden = bundle.get("hiddenManagerIds")
        if isinstance(raw_hidden, list):
            now = utc_now_iso()
            with self._connect() as conn:
                hidden_ids = self._load_hidden_ids(conn) if merge else set()
                if not merge:
                    conn.execute("DELETE FROM hidden_managers")
                for cid in raw_hidden:
                    c = str(cid).strip()
                    if c:
                        hidden_ids.add(c)
                        conn.execute(
                            "INSERT OR REPLACE INTO hidden_managers (conversation_id, hidden_at) VALUES (?, ?)",
                            (c, now),
                        )
                        imported_hidden += 1
            self._write_hidden_backup_ids(hidden_ids)

        return {
            "importedPreferences": imported_prefs,
            "importedRoles": imported_roles,
            "importedGroups": imported_groups,
            "importedBacklog": imported_backlog,
            "importedHandovers": imported_handovers,
            "importedHiddenManagers": imported_hidden,
            "merge": bool(merge),
        }

    # ---- Backlog (cross-project REQ-xxx task pool + grouping) ----

    @staticmethod
    def _normalize_group_name(raw_name: Any) -> str:
        text = re.sub(r"\s+", " ", str(raw_name or "")).strip()
        return _truncate(text, 40) if text else ""

    @staticmethod
    def _pick_group_color(name: str, explicit_color: str = "") -> str:
        clean = (explicit_color or "").strip()
        if re.match(r"^#[0-9a-fA-F]{6}$", clean):
            return clean
        digest = hashlib.sha256((name or "group").encode("utf-8")).digest()
        return AVATAR_PALETTE[digest[0] % len(AVATAR_PALETTE)]

    def _ensure_backlog_group_in_conn(
        self,
        conn: sqlite3.Connection,
        group_name: str,
        *,
        description: Optional[str] = None,
        color: Optional[str] = None,
        sort_order: Optional[int] = None,
        now: Optional[str] = None,
        overwrite_meta: bool = False,
    ) -> str:
        clean = self._normalize_group_name(group_name)
        if not clean:
            return ""
        ts = now or utc_now_iso()
        existing = conn.execute("SELECT * FROM backlog_groups WHERE name = ?", (clean,)).fetchone()
        if existing:
            if overwrite_meta:
                next_desc = description.strip() if isinstance(description, str) else str(existing["description"] or "")
                next_color = (
                    self._pick_group_color(clean, color)
                    if (isinstance(color, str) and color.strip())
                    else (str(existing["color"] or "") or self._pick_group_color(clean))
                )
                next_order = int(sort_order) if sort_order is not None else int(existing["sort_order"] or 0)
                conn.execute(
                    """
                    UPDATE backlog_groups
                    SET description = ?, color = ?, sort_order = ?, updated_at = ?
                    WHERE name = ?
                    """,
                    (next_desc, next_color, next_order, ts, clean),
                )
            return clean

        if sort_order is None:
            row_max = conn.execute("SELECT COALESCE(MAX(sort_order), -1) AS mx FROM backlog_groups").fetchone()
            next_order = (int(row_max["mx"]) + 1) if row_max else 0
        else:
            next_order = int(sort_order)
        final_color = self._pick_group_color(clean, color or "")
        conn.execute(
            """
            INSERT INTO backlog_groups (name, description, color, sort_order, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (clean, (description or "").strip(), final_color, next_order, ts, ts),
        )
        return clean

    @staticmethod
    def _normalize_backlog_tags(raw_tags: Any) -> List[str]:
        items: List[str] = []
        if isinstance(raw_tags, str):
            parts = re.split(r"[,，;；\n]+", raw_tags)
        elif isinstance(raw_tags, (list, tuple, set)):
            parts = [str(x) for x in raw_tags]
        else:
            parts = []
        seen: Set[str] = set()
        for part in parts:
            cleaned = _truncate(str(part).strip(), 28)
            if not cleaned:
                continue
            low = cleaned.lower()
            if low in seen:
                continue
            seen.add(low)
            items.append(cleaned)
            if len(items) >= 8:
                break
        return items

    def _row_to_backlog(self, row: sqlite3.Row) -> Dict[str, Any]:
        raw_tags_json = str(row["tags_json"] or "[]")
        try:
            parsed_tags = json.loads(raw_tags_json)
            if not isinstance(parsed_tags, list):
                parsed_tags = []
        except json.JSONDecodeError:
            parsed_tags = []
        keys = row.keys()
        ws = str(row["workspace_path"] or "") if "workspace_path" in keys else ""
        pname = str(row["project_name"] or "") if "project_name" in keys else ""
        gname = str(row["group_name"] or "") if "group_name" in keys else ""
        bid = str(row["id"])
        raw_itype = str(row["item_type"] or "").strip().lower() if "item_type" in keys else ""
        itype = raw_itype if raw_itype in VALID_BACKLOG_TYPES else ("bug" if bid.upper().startswith("BUG-") else "feature")
        repro = str(row["repro_steps"] or "") if "repro_steps" in keys else ""
        raw_att_json = str(row["attachments_json"] or "[]") if "attachments_json" in keys else "[]"
        attachments = self._normalize_backlog_attachments(raw_att_json)
        if not pname and ws:
            pname = Path(ws).name
        return {
            "id": bid,
            "itemType": itype,
            "title": str(row["title"]),
            "description": str(row["description"] or ""),
            "reproSteps": repro,
            "attachments": attachments,
            "tags": [str(t) for t in parsed_tags if isinstance(t, str) and t.strip()],
            "priority": str(row["priority"] or "normal"),
            "status": str(row["status"] or "backlog"),
            "groupName": gname,
            "projectName": pname,
            "workspacePath": ws,
            "sourceManagerId": str(row["source_manager_id"] or ""),
            "dispatchedManagerId": str(row["dispatched_manager_id"] or ""),
            "notes": str(row["notes"] or ""),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    def _read_backlog_backup(self) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        raw = self._read_json_file(self.backlog_backup_path)
        items_raw = raw.get("items") if isinstance(raw, dict) else raw
        groups_raw = raw.get("groups") if isinstance(raw, dict) else []
        items = (
            [it for it in items_raw if isinstance(it, dict) and str(it.get("id") or "").strip()]
            if isinstance(items_raw, list)
            else []
        )
        groups = (
            [g for g in groups_raw if isinstance(g, dict) and str(g.get("name") or "").strip()]
            if isinstance(groups_raw, list)
            else []
        )
        return items, groups

    def _write_backlog_backup(
        self,
        items: List[Dict[str, Any]],
        groups: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        clean_groups = [
            {
                "name": str(g.get("name") or ""),
                "description": str(g.get("description") or ""),
                "color": str(g.get("color") or ""),
                "sortOrder": int(g.get("sortOrder") or 0),
                "createdAt": str(g.get("createdAt") or ""),
                "updatedAt": str(g.get("updatedAt") or ""),
            }
            for g in (groups or [])
            if isinstance(g, dict) and str(g.get("name") or "").strip()
        ]
        self._write_json_atomic(
            self.backlog_backup_path,
            {"updatedAt": utc_now_iso(), "groups": clean_groups, "items": items},
        )

    def _ensure_backlog_hydrated(self, conn: sqlite3.Connection) -> None:
        cnt_items = int(conn.execute("SELECT COUNT(*) AS cnt FROM backlog_items").fetchone()["cnt"])
        cnt_groups = int(conn.execute("SELECT COUNT(*) AS cnt FROM backlog_groups").fetchone()["cnt"])
        if cnt_items > 0 or cnt_groups > 0:
            return
        backup_items, backup_groups = self._read_backlog_backup()
        if not backup_items and not backup_groups:
            return
        now = utc_now_iso()
        for idx, grp in enumerate(backup_groups):
            gname = self._normalize_group_name(grp.get("name"))
            if gname:
                self._ensure_backlog_group_in_conn(
                    conn,
                    gname,
                    description=str(grp.get("description") or ""),
                    color=str(grp.get("color") or ""),
                    sort_order=int(grp.get("sortOrder") if grp.get("sortOrder") is not None else idx),
                    now=str(grp.get("createdAt") or now),
                    overwrite_meta=True,
                )
        for it in backup_items:
            bid = str(it.get("id") or "").strip()
            title = str(it.get("title") or "").strip()
            if not bid or not title:
                continue
            itype = str(it.get("itemType") or it.get("item_type") or "").strip().lower()
            if itype not in VALID_BACKLOG_TYPES:
                itype = "bug" if bid.upper().startswith("BUG-") else "feature"
            tags = self._normalize_backlog_tags(it.get("tags"))
            attachments = self._normalize_backlog_attachments(it.get("attachments"))
            prio = str(it.get("priority") or "normal").strip()
            if prio not in VALID_PRIORITIES:
                prio = "normal"
            st = str(it.get("status") or "backlog").strip()
            if st not in VALID_BACKLOG_STATUSES:
                st = "backlog"
            gname = self._normalize_group_name(it.get("groupName"))
            if gname:
                self._ensure_backlog_group_in_conn(conn, gname, now=now)
            conn.execute(
                """
                INSERT OR IGNORE INTO backlog_items (
                    id, title, description, tags_json, priority, status,
                    group_name, project_name, workspace_path, source_manager_id,
                    dispatched_manager_id, notes, item_type, repro_steps,
                    attachments_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bid,
                    title,
                    str(it.get("description") or ""),
                    json.dumps(tags, ensure_ascii=False),
                    prio,
                    st,
                    gname,
                    str(it.get("projectName") or ""),
                    str(it.get("workspacePath") or ""),
                    str(it.get("sourceManagerId") or ""),
                    str(it.get("dispatchedManagerId") or ""),
                    str(it.get("notes") or ""),
                    itype,
                    str(it.get("reproSteps") or ""),
                    json.dumps(attachments, ensure_ascii=False),
                    str(it.get("createdAt") or now),
                    str(it.get("updatedAt") or now),
                ),
            )

    def _fetch_all_backlog_in_conn(self, conn: sqlite3.Connection) -> List[Dict[str, Any]]:
        self._ensure_backlog_hydrated(conn)
        rows = conn.execute(
            """
            SELECT * FROM backlog_items
            ORDER BY
                CASE status
                    WHEN 'ready' THEN 0
                    WHEN 'backlog' THEN 1
                    WHEN 'in_progress' THEN 2
                    WHEN 'done' THEN 3
                    WHEN 'archived' THEN 4
                    ELSE 5
                END,
                CASE priority
                    WHEN 'urgent' THEN 0
                    WHEN 'high' THEN 1
                    WHEN 'normal' THEN 2
                    WHEN 'low' THEN 3
                    ELSE 4
                END,
                updated_at DESC,
                id DESC
            """
        ).fetchall()
        return [self._row_to_backlog(r) for r in rows]

    def _fetch_all_backlog_groups_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        items: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        self._ensure_backlog_hydrated(conn)
        all_items = items if items is not None else self._fetch_all_backlog_in_conn(conn)
        # Ensure any group_name present on items has a backing group entry
        now = utc_now_iso()
        for it in all_items:
            gn = self._normalize_group_name(it.get("groupName"))
            if gn:
                self._ensure_backlog_group_in_conn(conn, gn, now=now)

        rows = conn.execute(
            "SELECT * FROM backlog_groups ORDER BY sort_order ASC, created_at ASC, name ASC"
        ).fetchall()
        counts: Dict[str, Dict[str, int]] = {}
        for it in all_items:
            gn = str(it.get("groupName") or "")
            if not gn:
                continue
            bucket = counts.setdefault(
                gn,
                {"total": 0, "open": 0, "in_progress": 0, "done": 0, "archived": 0},
            )
            bucket["total"] += 1
            st = it.get("status")
            if st in ("backlog", "ready"):
                bucket["open"] += 1
            elif st == "in_progress":
                bucket["in_progress"] += 1
            elif st == "done":
                bucket["done"] += 1
            elif st == "archived":
                bucket["archived"] += 1

        out: List[Dict[str, Any]] = []
        for r in rows:
            name = str(r["name"])
            c = counts.get(name, {"total": 0, "open": 0, "in_progress": 0, "done": 0, "archived": 0})
            out.append(
                {
                    "name": name,
                    "description": str(r["description"] or ""),
                    "color": str(r["color"] or "") or self._pick_group_color(name),
                    "sortOrder": int(r["sort_order"] or 0),
                    "totalCount": c["total"],
                    "openCount": c["open"],
                    "inProgressCount": c["in_progress"],
                    "doneCount": c["done"],
                    "archivedCount": c["archived"],
                    "createdAt": str(r["created_at"]),
                    "updatedAt": str(r["updated_at"]),
                }
            )
        return out

    def list_backlog_groups(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return self._fetch_all_backlog_groups_in_conn(conn)

    def upsert_backlog_group(
        self,
        *,
        name: str,
        description: str = "",
        color: str = "",
        old_name: str = "",
    ) -> Dict[str, Any]:
        new_clean = self._normalize_group_name(name)
        if not new_clean:
            raise ValueError("分组名称不能为空。")
        old_clean = self._normalize_group_name(old_name)
        now = utc_now_iso()

        with self._connect() as conn:
            self._ensure_backlog_hydrated(conn)
            if old_clean and old_clean != new_clean:
                old_row = conn.execute("SELECT * FROM backlog_groups WHERE name = ?", (old_clean,)).fetchone()
                target_exists = conn.execute("SELECT * FROM backlog_groups WHERE name = ?", (new_clean,)).fetchone()
                conn.execute(
                    "UPDATE backlog_items SET group_name = ?, updated_at = ? WHERE group_name = ?",
                    (new_clean, now, old_clean),
                )
                if target_exists:
                    # Merge into existing group and drop old row
                    conn.execute("DELETE FROM backlog_groups WHERE name = ?", (old_clean,))
                    if description or color:
                        self._ensure_backlog_group_in_conn(
                            conn,
                            new_clean,
                            description=description if description else str(target_exists["description"] or ""),
                            color=color if color else str(target_exists["color"] or ""),
                            now=now,
                            overwrite_meta=True,
                        )
                elif old_row:
                    next_desc = description.strip() if description != "" else str(old_row["description"] or "")
                    next_color = (
                        self._pick_group_color(new_clean, color)
                        if color.strip()
                        else (str(old_row["color"] or "") or self._pick_group_color(new_clean))
                    )
                    conn.execute(
                        """
                        UPDATE backlog_groups
                        SET name = ?, description = ?, color = ?, updated_at = ?
                        WHERE name = ?
                        """,
                        (new_clean, next_desc, next_color, now, old_clean),
                    )
                else:
                    self._ensure_backlog_group_in_conn(
                        conn,
                        new_clean,
                        description=description,
                        color=color,
                        now=now,
                        overwrite_meta=True,
                    )
            else:
                self._ensure_backlog_group_in_conn(
                    conn,
                    new_clean,
                    description=description,
                    color=color,
                    now=now,
                    overwrite_meta=True,
                )
            all_items = self._fetch_all_backlog_in_conn(conn)
            all_groups = self._fetch_all_backlog_groups_in_conn(conn, items=all_items)
            grp_obj = next(g for g in all_groups if g["name"] == new_clean)
        self._write_backlog_backup(all_items, all_groups)
        return {"group": grp_obj, "groups": all_groups}

    def delete_backlog_group(self, name: str) -> Dict[str, Any]:
        clean = self._normalize_group_name(name)
        if not clean:
            raise ValueError("分组名称不能为空。")
        now = utc_now_iso()
        with self._connect() as conn:
            self._ensure_backlog_hydrated(conn)
            cur = conn.execute(
                "UPDATE backlog_items SET group_name = '', updated_at = ? WHERE group_name = ?",
                (now, clean),
            )
            ungrouped_count = int(cur.rowcount or 0)
            conn.execute("DELETE FROM backlog_groups WHERE name = ?", (clean,))
            all_items = self._fetch_all_backlog_in_conn(conn)
            all_groups = self._fetch_all_backlog_groups_in_conn(conn, items=all_items)
        self._write_backlog_backup(all_items, all_groups)
        return {
            "deletedGroup": clean,
            "ungroupedCount": ungrouped_count,
            "groups": all_groups,
        }

    def batch_assign_backlog_group(
        self,
        item_ids: List[str],
        group_name: str = "",
    ) -> Dict[str, Any]:
        cleaned_ids = [str(x).strip() for x in (item_ids or []) if str(x).strip()]
        if not cleaned_ids:
            raise ValueError("请至少选择一条需求单。")
        target_group = self._normalize_group_name(group_name)
        now = utc_now_iso()
        updated_ids: List[str] = []
        with self._connect() as conn:
            self._ensure_backlog_hydrated(conn)
            if target_group:
                self._ensure_backlog_group_in_conn(conn, target_group, now=now)
            for raw_id in cleaned_ids:
                row = conn.execute(
                    "SELECT id FROM backlog_items WHERE UPPER(id) = UPPER(?)", (raw_id,)
                ).fetchone()
                if not row:
                    continue
                exact_id = str(row["id"])
                conn.execute(
                    "UPDATE backlog_items SET group_name = ?, updated_at = ? WHERE id = ?",
                    (target_group, now, exact_id),
                )
                updated_ids.append(exact_id)
            all_items = self._fetch_all_backlog_in_conn(conn)
            all_groups = self._fetch_all_backlog_groups_in_conn(conn, items=all_items)
        self._write_backlog_backup(all_items, all_groups)
        return {
            "groupName": target_group,
            "updatedIds": updated_ids,
            "updatedCount": len(updated_ids),
            "groups": all_groups,
        }

    def list_backlog_items(
        self,
        *,
        status: Optional[str] = None,
        item_type: Optional[str] = None,
        tag: Optional[str] = None,
        project: Optional[str] = None,
        group: Optional[str] = None,
        query: Optional[str] = None,
        include_archived: bool = True,
    ) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            items = self._fetch_all_backlog_in_conn(conn)

        st_filter = (status or "").strip().lower()
        type_filter = (item_type or "").strip().lower()
        tag_filter = (tag or "").strip().lower()
        proj_filter = (project or "").strip().lower()
        grp_filter = (group or "").strip().lower()
        q_filter = (query or "").strip().lower()
        out: List[Dict[str, Any]] = []
        for it in items:
            if not include_archived and it["status"] == "archived":
                continue
            if type_filter and type_filter != "all":
                if it.get("itemType", "feature") != type_filter:
                    continue
            if st_filter and st_filter != "all":
                if st_filter == "open":
                    if it["status"] not in ("backlog", "ready"):
                        continue
                elif it["status"] != st_filter:
                    continue
            if tag_filter and not any(tag_filter in t.lower() for t in it["tags"]):
                continue
            if proj_filter and proj_filter != "all":
                p_hay = f"{it['projectName']} {it['workspacePath']}".lower()
                if proj_filter not in p_hay:
                    continue
            if grp_filter and grp_filter != "all":
                g_val = (it.get("groupName") or "").lower()
                if grp_filter in ("__ungrouped__", "ungrouped", "未分组"):
                    if g_val:
                        continue
                elif grp_filter not in g_val:
                    continue
            if q_filter:
                hay = f"{it['id']} {it['itemType']} {it['title']} {it['description']} {it.get('reproSteps', '')} {' '.join(it['tags'])} {it['groupName']} {it['projectName']} {it['notes']}".lower()
                if q_filter not in hay:
                    continue
            out.append(it)
        return out

    def get_backlog_item(self, item_id: str) -> Dict[str, Any]:
        key = (item_id or "").strip()
        if not key:
            raise ValueError("需求单编号不能为空。")
        with self._connect() as conn:
            self._ensure_backlog_hydrated(conn)
            row = conn.execute(
                "SELECT * FROM backlog_items WHERE UPPER(id) = UPPER(?)", (key,)
            ).fetchone()
            if not row:
                raise ValueError(f"未找到需求单：{key}")
            return self._row_to_backlog(row)

    def create_backlog_item(
        self,
        *,
        title: str,
        description: str = "",
        item_type: str = "feature",
        repro_steps: str = "",
        attachments: Any = None,
        tags: Any = None,
        priority: str = "normal",
        status: str = "backlog",
        group_name: str = "",
        project_name: str = "",
        workspace_path: str = "",
        source_manager_id: str = "",
        notes: str = "",
    ) -> Dict[str, Any]:
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("标题不能为空。")
        clean_type = (item_type or "feature").strip().lower()
        if clean_type not in VALID_BACKLOG_TYPES:
            raise ValueError(f"非法条目类型：{clean_type}（仅支持 feature / bug）")
        clean_prio = (priority or "normal").strip().lower()
        if clean_prio not in VALID_PRIORITIES:
            raise ValueError(f"非法优先级：{clean_prio}")
        clean_status = (status or "backlog").strip().lower()
        if clean_status not in VALID_BACKLOG_STATUSES:
            raise ValueError(f"非法状态：{clean_status}")
        norm_tags = self._normalize_backlog_tags(tags)
        norm_atts = self._normalize_backlog_attachments(attachments)
        clean_group = self._normalize_group_name(group_name)
        now = utc_now_iso()

        with self._connect() as conn:
            self._ensure_backlog_hydrated(conn)
            if clean_group:
                self._ensure_backlog_group_in_conn(conn, clean_group, now=now)
            prefix = "BUG" if clean_type == "bug" else "REQ"
            item_id = self._next_code(conn, "backlog_items", prefix, 3)
            src_mgr = (source_manager_id or "").strip()
            clean_ws = (workspace_path or "").strip()
            clean_pname = (project_name or "").strip()
            if not src_mgr or not clean_ws:
                row_m = conn.execute(
                    "SELECT conversation_id, workspace_path FROM manager_sessions WHERE is_active = 1 ORDER BY updated_at DESC LIMIT 1"
                ).fetchone()
                if row_m:
                    if not src_mgr:
                        src_mgr = str(row_m["conversation_id"])
                    if not clean_ws and str(row_m["workspace_path"] or "").strip():
                        clean_ws = str(row_m["workspace_path"]).strip()
            if not clean_pname and clean_ws:
                clean_pname = Path(clean_ws).name
            conn.execute(
                """
                INSERT INTO backlog_items (
                    id, title, description, tags_json, priority, status,
                    group_name, project_name, workspace_path, source_manager_id,
                    dispatched_manager_id, notes, item_type, repro_steps,
                    attachments_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    clean_title,
                    (description or "").strip(),
                    json.dumps(norm_tags, ensure_ascii=False),
                    clean_prio,
                    clean_status,
                    clean_group,
                    clean_pname,
                    clean_ws,
                    src_mgr,
                    (notes or "").strip(),
                    clean_type,
                    (repro_steps or "").strip(),
                    json.dumps(norm_atts, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            all_items = self._fetch_all_backlog_in_conn(conn)
            all_groups = self._fetch_all_backlog_groups_in_conn(conn, items=all_items)
            created = next(x for x in all_items if x["id"] == item_id)
        self._write_backlog_backup(all_items, all_groups)
        return {"item": created}

    def update_backlog_item(
        self,
        item_id: str,
        *,
        title: Optional[str] = None,
        description: Optional[str] = None,
        item_type: Optional[str] = None,
        repro_steps: Optional[str] = None,
        attachments: Any = None,
        tags: Any = None,
        priority: Optional[str] = None,
        status: Optional[str] = None,
        group_name: Optional[str] = None,
        project_name: Optional[str] = None,
        workspace_path: Optional[str] = None,
        notes: Optional[str] = None,
        dispatched_manager_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        key = (item_id or "").strip()
        if not key:
            raise ValueError("单号不能为空。")
        now = utc_now_iso()
        with self._connect() as conn:
            self._ensure_backlog_hydrated(conn)
            row = conn.execute(
                "SELECT * FROM backlog_items WHERE UPPER(id) = UPPER(?)", (key,)
            ).fetchone()
            if not row:
                raise ValueError(f"未找到条目：{key}")
            exact_id = str(row["id"])
            next_title = title.strip() if title is not None else str(row["title"])
            if not next_title:
                raise ValueError("标题不能为空。")
            next_desc = description.strip() if description is not None else str(row["description"])
            cur_itype = str(row["item_type"] or "feature") if "item_type" in row.keys() else "feature"
            next_type = item_type.strip().lower() if item_type is not None else cur_itype
            if next_type not in VALID_BACKLOG_TYPES:
                raise ValueError(f"非法条目类型：{next_type}")
            cur_repro = str(row["repro_steps"] or "") if "repro_steps" in row.keys() else ""
            next_repro = repro_steps.strip() if repro_steps is not None else cur_repro
            cur_atts = str(row["attachments_json"] or "[]") if "attachments_json" in row.keys() else "[]"
            next_atts_json = (
                json.dumps(self._normalize_backlog_attachments(attachments), ensure_ascii=False)
                if attachments is not None
                else cur_atts
            )
            next_tags_json = (
                json.dumps(self._normalize_backlog_tags(tags), ensure_ascii=False)
                if tags is not None
                else str(row["tags_json"] or "[]")
            )
            next_prio = priority.strip().lower() if priority is not None else str(row["priority"])
            if next_prio not in VALID_PRIORITIES:
                raise ValueError(f"非法优先级：{next_prio}")
            next_status = status.strip().lower() if status is not None else str(row["status"])
            if next_status not in VALID_BACKLOG_STATUSES:
                raise ValueError(f"非法状态：{next_status}")
            next_group = (
                self._normalize_group_name(group_name)
                if group_name is not None
                else str(row["group_name"] or "")
            )
            if next_group:
                self._ensure_backlog_group_in_conn(conn, next_group, now=now)
            next_ws = workspace_path.strip() if workspace_path is not None else str(row["workspace_path"] or "")
            next_pname = (
                project_name.strip()
                if project_name is not None
                else (str(row["project_name"] or "") or (Path(next_ws).name if next_ws else ""))
            )
            next_notes = notes.strip() if notes is not None else str(row["notes"])
            next_disp = (
                dispatched_manager_id.strip()
                if dispatched_manager_id is not None
                else str(row["dispatched_manager_id"] or "")
            )
            conn.execute(
                """
                UPDATE backlog_items
                SET title = ?, description = ?, tags_json = ?, priority = ?,
                    status = ?, group_name = ?, project_name = ?, workspace_path = ?,
                    notes = ?, dispatched_manager_id = ?, item_type = ?, repro_steps = ?,
                    attachments_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    next_title,
                    next_desc,
                    next_tags_json,
                    next_prio,
                    next_status,
                    next_group,
                    next_pname,
                    next_ws,
                    next_notes,
                    next_disp,
                    next_type,
                    next_repro,
                    next_atts_json,
                    now,
                    exact_id,
                ),
            )
            all_items = self._fetch_all_backlog_in_conn(conn)
            all_groups = self._fetch_all_backlog_groups_in_conn(conn, items=all_items)
            updated = next(x for x in all_items if x["id"] == exact_id)
        self._write_backlog_backup(all_items, all_groups)
        return {"item": updated}

    def delete_backlog_item(self, item_id: str) -> Dict[str, Any]:
        key = (item_id or "").strip()
        if not key:
            raise ValueError("需求单编号不能为空。")
        with self._connect() as conn:
            self._ensure_backlog_hydrated(conn)
            row = conn.execute(
                "SELECT id FROM backlog_items WHERE UPPER(id) = UPPER(?)", (key,)
            ).fetchone()
            if not row:
                raise ValueError(f"未找到需求单：{key}")
            exact_id = str(row["id"])
            conn.execute("DELETE FROM backlog_items WHERE id = ?", (exact_id,))
            all_items = self._fetch_all_backlog_in_conn(conn)
            all_groups = self._fetch_all_backlog_groups_in_conn(conn, items=all_items)
        self._write_backlog_backup(all_items, all_groups)
        return {"deletedId": exact_id, "remainingCount": len(all_items)}

    def dispatch_backlog_item(
        self,
        item_id: str,
        *,
        extra_instruction: str = "",
        manager_conversation_id: Optional[str] = None,
        start_new: bool = False,
        require_approval: bool = False,
    ) -> Dict[str, Any]:
        item = self.get_backlog_item(item_id)
        prio_cn = {"low": "低", "normal": "中", "high": "高", "urgent": "紧急"}.get(item["priority"], item["priority"])
        tags_str = " / ".join(item["tags"]) if item["tags"] else "未分类"
        is_bug = item.get("itemType") == "bug"
        kind_cn = "Bug 缺陷单" if is_bug else "需求单"
        action_verb = "排查并修复" if is_bug else "开始实现并交付"
        if require_approval:
            approval_clause = "（本次需先只读调研并汇总《修改前说明》向我报批，未经我明确同意不得直接改代码）"
        else:
            approval_clause = f"（该{kind_cn}已在需求池定稿，本次派发即维护者明确批准直接开始实现，免二次确认）"
        lines = [
            f"请从需求池提取{kind_cn} **{item['id']}：《{item['title']}》** 并直接{action_verb}{approval_clause}：",
            "",
            f"- **单号**：`{item['id']}`（{'Bug 缺陷' if is_bug else '功能需求'}）",
            f"- **优先级**：{prio_cn}",
            f"- **关联标签**：{tags_str}",
        ]
        if item.get("groupName"):
            lines.append(f"- **所属分组**：{item['groupName']}")
        if item.get("projectName"):
            lines.append(f"- **目标项目**：{item['projectName']}")
        if item["description"]:
            lines.append("- **问题现象 / 详细上下文**：" if is_bug else "- **详细需求与上下文**：")
            lines.append(item["description"])
        if item.get("reproSteps"):
            lines.append("- **复现步骤与期望/实际表现**：")
            lines.append(item["reproSteps"])
        if item.get("attachments"):
            lines.append("- **关联截图 / 附件**（可用 `read_file` 直接查看图片细节）：")
            for att in item["attachments"]:
                lines.append(f"  - [{att['name']}]({att['uri'] or att['path']}) (`{att['path']}`)")
        if item["notes"]:
            lines.append(f"- **备注**：{item['notes']}")
        clean_extra = (extra_instruction or "").strip()
        if clean_extra:
            lines.append(f"- **本次补充要求**：{clean_extra}")
        lines.append("")
        if not require_approval:
            lines.append(
                f"> **开工授权（免二次确认）**：本条{kind_cn}已在需求池充分定稿并获我明确批准直接实施，请直接统筹并授权蜂群员工完成调研、编码实现与测试验收，无需停下来提交《修改前说明》等待二次确认（仅当发现严重架构冲突、破坏性变更或无法绕过的未决歧义时才暂停请示）。"
            )
            lines.append("")
        if is_bug:
            lines.append(
                f"请复现并定位根因、核对影响范围并补充回归测试，修复验收完成后同步将 `{item['id']}` 状态更新为 `done`。"
            )
        else:
            lines.append(f"完成交付验收后，请同步将需求单 `{item['id']}` 状态更新为 `done`。")

        enqueued = self.enqueue_boss_message(
            content="\n".join(lines),
            target_manager_id=manager_conversation_id,
            start_new=start_new,
            workspace_path=item.get("workspacePath") or "",
        )
        target_mgr = str(enqueued["outboxItem"].get("targetManagerId") or manager_conversation_id or "")
        updated = self.update_backlog_item(
            item["id"],
            status="in_progress",
            dispatched_manager_id=target_mgr,
        )
        return {
            "item": updated["item"],
            "outboxItem": enqueued["outboxItem"],
        }

    def dispatch_backlog_group(
        self,
        group_name: str,
        *,
        extra_instruction: str = "",
        manager_conversation_id: Optional[str] = None,
        start_new: bool = False,
        require_approval: bool = False,
    ) -> Dict[str, Any]:
        clean_group = self._normalize_group_name(group_name)
        if not clean_group:
            raise ValueError("分组名称不能为空。")
        open_items = [
            it
            for it in self.list_backlog_items(status="open", include_archived=False)
            if (it.get("groupName") or "") == clean_group
        ]
        if not open_items:
            raise ValueError(f"分组「{clean_group}」中没有处于待启动（搁置待做 / 已细化可做）状态的需求单。")

        prio_map = {"low": "低", "normal": "中", "high": "高", "urgent": "紧急"}
        if require_approval:
            approval_clause = "（本次需先只读调研并汇总统一的《修改前说明》向我报批，未经我明确同意不得直接改代码）"
        else:
            approval_clause = "（组内条目均已在需求池定稿，本次派发即维护者明确批准直接开始实现，免二次确认）"
        has_any_bug = any(it.get("itemType") == "bug" for it in open_items)
        lines = [
            f"请从需求池提取分组 **【{clean_group}】** 下的全部 {len(open_items)} 条待启动条目，统筹拆解依赖并直接推进实现{approval_clause}：",
            "",
        ]
        primary_ws = ""
        for idx, it in enumerate(open_items, start=1):
            if not primary_ws and it.get("workspacePath"):
                primary_ws = str(it["workspacePath"])
            prio_cn = prio_map.get(it["priority"], it["priority"])
            tags_str = " / ".join(it["tags"]) if it["tags"] else "未分类"
            proj_suffix = f" · 项目：{it['projectName']}" if it.get("projectName") else ""
            type_tag = "Bug 缺陷" if it.get("itemType") == "bug" else "功能需求"
            lines.append(
                f"### {idx}. `{it['id']}` [{type_tag}] 《{it['title']}》（优先级：{prio_cn} · 标签：{tags_str}{proj_suffix}）"
            )
            if it["description"]:
                lines.append(it["description"])
            if it.get("reproSteps"):
                lines.append(f"- 复现步骤：\n{it['reproSteps']}")
            if it.get("attachments"):
                att_links = "、".join(f"[{a['name']}]({a['uri'] or a['path']})" for a in it["attachments"])
                lines.append(f"- 关联截图（可 `read_file` 查看）：{att_links}")
            if it["notes"]:
                lines.append(f"- 备注：{it['notes']}")
            lines.append("")

        clean_extra = (extra_instruction or "").strip()
        if clean_extra:
            lines.append(f"- **本次补充要求**：{clean_extra}")
            lines.append("")
        if not require_approval:
            lines.append(
                "> **开工授权（免二次确认）**：本组需求/缺陷单均已在需求池充分定稿并获我明确批准直接实施，请直接统筹并授权蜂群员工并行推进实现与测试验收，无需停下来提交《修改前说明》等待二次确认（仅当发现严重架构冲突、破坏性变更或无法绕过的未决歧义时才暂停请示）。"
            )
            lines.append("")
        ids_str = "、".join(f"`{it['id']}`" for it in open_items)
        if has_any_bug:
            lines.append("注：包含 Bug 缺陷单时请先复现定位根因并补充回归测试。")
        lines.append(f"各项交付验收完成后，请同步将对应条目（{ids_str}）状态更新为 `done`。")

        enqueued = self.enqueue_boss_message(
            content="\n".join(lines),
            target_manager_id=manager_conversation_id,
            start_new=start_new,
            workspace_path=primary_ws,
        )
        target_mgr = str(enqueued["outboxItem"].get("targetManagerId") or manager_conversation_id or "")
        dispatched_items: List[Dict[str, Any]] = []
        for it in open_items:
            upd = self.update_backlog_item(
                it["id"],
                status="in_progress",
                dispatched_manager_id=target_mgr,
            )
            dispatched_items.append(upd["item"])
        return {
            "groupName": clean_group,
            "items": dispatched_items,
            "dispatchedCount": len(dispatched_items),
            "outboxItem": enqueued["outboxItem"],
        }

    # ---- Overnight Serial Auto-Dispatch Queue (DQ-xxx) ----

    @staticmethod
    def _row_to_dispatch_queue_item(
        row: sqlite3.Row,
        *,
        open_group_counts: Optional[Dict[str, int]] = None,
        item_lookup: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        kind = str(row["kind"] or "group")
        target_ref = str(row["target_ref"] or "")
        live_count = 0
        item_type = ""
        if kind == "group":
            if open_group_counts is not None:
                live_count = int(open_group_counts.get(target_ref, 0))
        else:
            if item_lookup is not None and target_ref in item_lookup:
                it = item_lookup[target_ref]
                item_type = str(it.get("itemType") or "feature")
                live_count = 1 if it.get("status") in ("backlog", "ready") else 0
        return {
            "id": str(row["id"]),
            "kind": kind,
            "targetRef": target_ref,
            "title": str(row["title"] or target_ref),
            "itemType": item_type,
            "openItemCount": live_count,
            "extraInstruction": str(row["extra_instruction"] or ""),
            "managerConversationId": str(row["manager_conversation_id"] or ""),
            "startNewManager": bool(row["start_new_manager"]),
            "requireApproval": bool(row["require_approval"]),
            "sortOrder": int(row["sort_order"] or 0),
            "status": str(row["status"] or "queued"),
            "error": row["error"],
            "outboxId": int(row["outbox_id"]) if row["outbox_id"] is not None else None,
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
            "dispatchedAt": row["dispatched_at"],
        }

    def list_dispatch_queue(self, *, include_history: bool = False) -> List[Dict[str, Any]]:
        all_items = self.list_backlog_items(status="all", include_archived=True)
        open_group_counts: Dict[str, int] = {}
        item_lookup: Dict[str, Dict[str, Any]] = {}
        for it in all_items:
            item_lookup[str(it["id"])] = it
            if it.get("status") in ("backlog", "ready"):
                gn = str(it.get("groupName") or "").strip()
                if gn:
                    open_group_counts[gn] = open_group_counts.get(gn, 0) + 1

        with self._connect() as conn:
            queued_rows = conn.execute(
                "SELECT * FROM dispatch_queue WHERE status = 'queued' ORDER BY sort_order ASC, created_at ASC, id ASC"
            ).fetchall()
            out = [
                self._row_to_dispatch_queue_item(r, open_group_counts=open_group_counts, item_lookup=item_lookup)
                for r in queued_rows
            ]
            if include_history:
                hist_rows = conn.execute(
                    "SELECT * FROM dispatch_queue WHERE status != 'queued' ORDER BY updated_at DESC, id DESC LIMIT 6"
                ).fetchall()
                out.extend(
                    self._row_to_dispatch_queue_item(r, open_group_counts=open_group_counts, item_lookup=item_lookup)
                    for r in hist_rows
                )
            return out

    def enqueue_dispatch_queue(
        self,
        *,
        kind: str,
        target_ref: str,
        extra_instruction: str = "",
        manager_conversation_id: Optional[str] = None,
        start_new_manager: bool = False,
        require_approval: bool = False,
    ) -> Dict[str, Any]:
        clean_kind = (kind or "").strip().lower()
        if clean_kind not in ("group", "item"):
            raise ValueError("kind 必须为 'group' 或 'item'。")
        clean_ref = (target_ref or "").strip()
        if not clean_ref:
            raise ValueError("排队目标不能为空。")

        if clean_kind == "group":
            clean_ref = self._normalize_group_name(clean_ref)
            open_items = [
                it
                for it in self.list_backlog_items(status="open", include_archived=False)
                if (it.get("groupName") or "") == clean_ref
            ]
            if not open_items:
                raise ValueError(f"分组「{clean_ref}」中没有处于待启动（搁置待做 / 已细化可做）状态的需求单。")
            title = f"整组【{clean_ref}】"
        else:
            item = self.get_backlog_item(clean_ref)
            clean_ref = str(item["id"])
            if item.get("status") not in ("backlog", "ready"):
                raise ValueError(f"条目 {clean_ref} 当前状态为「{item.get('status')}」，无需加入待启动排队。")
            title = f"{clean_ref}《{item['title']}》"

        now = utc_now_iso()
        with self._connect() as conn:
            dup = conn.execute(
                "SELECT id FROM dispatch_queue WHERE status = 'queued' AND kind = ? AND target_ref = ? LIMIT 1",
                (clean_kind, clean_ref),
            ).fetchone()
            if dup:
                raise ValueError(f"{title} 已经在自动派发队列中（{dup['id']}），无需重复添加。")
            max_row = conn.execute(
                "SELECT COALESCE(MAX(sort_order), 0) AS mx FROM dispatch_queue WHERE status = 'queued'"
            ).fetchone()
            next_sort = int(max_row["mx"] if max_row else 0) + 1
            qid = self._next_code(conn, "dispatch_queue", "DQ", 3)
            conn.execute(
                """
                INSERT INTO dispatch_queue (
                    id, kind, target_ref, title, extra_instruction, manager_conversation_id,
                    start_new_manager, require_approval, sort_order, status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (
                    qid,
                    clean_kind,
                    clean_ref,
                    title,
                    (extra_instruction or "").strip(),
                    (manager_conversation_id or "").strip(),
                    1 if start_new_manager else 0,
                    1 if require_approval else 0,
                    next_sort,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM dispatch_queue WHERE id = ?", (qid,)).fetchone()

        entry = self._row_to_dispatch_queue_item(row)
        return {"entry": entry, "dispatchQueue": self.get_dispatch_queue_state()}

    def remove_dispatch_queue_item(self, queue_id: str) -> Dict[str, Any]:
        clean_id = (queue_id or "").strip().upper()
        if not clean_id:
            raise ValueError("queue_id 不能为空。")
        now = utc_now_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT id FROM dispatch_queue WHERE UPPER(id) = ?", (clean_id,)).fetchone()
            if not row:
                raise ValueError(f"未找到排队条目：{clean_id}")
            real_id = str(row["id"])
            conn.execute(
                "UPDATE dispatch_queue SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (now, real_id),
            )
            rem = conn.execute("SELECT COUNT(*) AS cnt FROM dispatch_queue WHERE status = 'queued'").fetchone()
            if not rem or int(rem["cnt"]) == 0:
                conn.execute("DELETE FROM settings WHERE key IN ('dispatch_queue_idle_since', 'dispatch_queue_last_reason')")
        return {"removedId": real_id, "dispatchQueue": self.get_dispatch_queue_state()}

    def reorder_dispatch_queue_item(self, queue_id: str, direction: str) -> Dict[str, Any]:
        clean_id = (queue_id or "").strip().upper()
        clean_dir = (direction or "").strip().lower()
        if clean_dir not in ("up", "down", "top"):
            raise ValueError("direction 必须为 'up'、'down' 或 'top'。")
        now = utc_now_iso()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, sort_order FROM dispatch_queue WHERE status = 'queued' ORDER BY sort_order ASC, created_at ASC, id ASC"
            ).fetchall()
            ids = [str(r["id"]) for r in rows]
            idx = next((i for i, x in enumerate(ids) if x.upper() == clean_id), -1)
            if idx < 0:
                raise ValueError(f"未找到排队中的条目：{clean_id}")
            if clean_dir == "up" and idx > 0:
                ids[idx - 1], ids[idx] = ids[idx], ids[idx - 1]
            elif clean_dir == "down" and idx < len(ids) - 1:
                ids[idx + 1], ids[idx] = ids[idx], ids[idx + 1]
            elif clean_dir == "top" and idx > 0:
                moved = ids.pop(idx)
                ids.insert(0, moved)
            for pos, qid in enumerate(ids, start=1):
                conn.execute(
                    "UPDATE dispatch_queue SET sort_order = ?, updated_at = ? WHERE id = ?",
                    (pos, now, qid),
                )
        return {"queueId": clean_id, "dispatchQueue": self.get_dispatch_queue_state()}

    def set_dispatch_queue_paused(self, paused: bool) -> Dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at) VALUES ('dispatch_queue_paused', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                ("1" if paused else "0", now),
            )
            conn.execute("DELETE FROM settings WHERE key = 'dispatch_queue_idle_since'")
            reason = "队列已手动暂停" if paused else "队列已恢复，等待当前团队完工后自动接棒"
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at) VALUES ('dispatch_queue_last_reason', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (reason, now),
            )
        return {"paused": bool(paused), "dispatchQueue": self.get_dispatch_queue_state()}

    def set_dispatch_queue_options(self, *, require_all_done: Optional[bool] = None) -> Dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            if require_all_done is not None:
                conn.execute(
                    """
                    INSERT INTO settings (key, value, updated_at) VALUES ('dispatch_queue_require_all_done', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    ("1" if require_all_done else "0", now),
                )
        return {
            "requireAllDone": self.get_setting("dispatch_queue_require_all_done", "0") == "1",
            "dispatchQueue": self.get_dispatch_queue_state(),
        }

    def _execute_dispatch_queue_entry(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        qid = entry["id"]
        kind = entry["kind"]
        target_ref = entry["targetRef"]
        now = utc_now_iso()
        try:
            if kind == "group":
                res = self.dispatch_backlog_group(
                    target_ref,
                    extra_instruction=entry.get("extraInstruction") or "",
                    manager_conversation_id=entry.get("managerConversationId") or None,
                    start_new=bool(entry.get("startNewManager")),
                    require_approval=bool(entry.get("requireApproval")),
                )
            else:
                res = self.dispatch_backlog_item(
                    target_ref,
                    extra_instruction=entry.get("extraInstruction") or "",
                    manager_conversation_id=entry.get("managerConversationId") or None,
                    start_new=bool(entry.get("startNewManager")),
                    require_approval=bool(entry.get("requireApproval")),
                )
            outbox_id = int((res.get("outboxItem") or {}).get("id") or 0) or None
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE dispatch_queue
                    SET status = 'dispatched', error = NULL, outbox_id = ?, dispatched_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (outbox_id, now, now, qid),
                )
                conn.execute("DELETE FROM settings WHERE key = 'dispatch_queue_idle_since'")
                conn.execute(
                    """
                    INSERT INTO settings (key, value, updated_at) VALUES ('dispatch_queue_last_reason', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (f"已自动接棒派发：{entry['title']}", now),
                )
            return {"dispatched": True, "entryId": qid, "result": res}
        except ValueError as exc:
            # Target group/item no longer has open items (e.g. manually completed or dispatched earlier)
            with self._connect() as conn:
                conn.execute(
                    "UPDATE dispatch_queue SET status = 'cancelled', error = ?, updated_at = ? WHERE id = ?",
                    (str(exc), now, qid),
                )
                conn.execute("DELETE FROM settings WHERE key = 'dispatch_queue_idle_since'")
            return {"dispatched": False, "skipped": True, "entryId": qid, "error": str(exc)}
        except Exception as exc:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE dispatch_queue SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                    (str(exc), now, qid),
                )
                conn.execute(
                    """
                    INSERT INTO settings (key, value, updated_at) VALUES ('dispatch_queue_paused', '1', ?)
                    ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = excluded.updated_at
                    """,
                    (now,),
                )
                conn.execute("DELETE FROM settings WHERE key = 'dispatch_queue_idle_since'")
                conn.execute(
                    """
                    INSERT INTO settings (key, value, updated_at) VALUES ('dispatch_queue_last_reason', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (f"派发 {entry['title']} 异常，队列已自动暂停：{exc}", now),
                )
            return {"dispatched": False, "failed": True, "entryId": qid, "error": str(exc)}

    def dispatch_queue_item_now(self, queue_id: str) -> Dict[str, Any]:
        clean_id = (queue_id or "").strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM dispatch_queue WHERE UPPER(id) = ? AND status = 'queued'",
                (clean_id,),
            ).fetchone()
            if not row:
                raise ValueError(f"未找到排队中的条目：{clean_id}")
            entry = self._row_to_dispatch_queue_item(row)
        exec_res = self._execute_dispatch_queue_entry(entry)
        if not exec_res.get("dispatched"):
            raise ValueError(exec_res.get("error") or f"立即派发 {clean_id} 失败")
        return {
            "dispatchedEntry": entry,
            "result": exec_res["result"],
            "dispatchQueue": self.get_dispatch_queue_state(),
        }

    def evaluate_team_idle_for_queue(self) -> Dict[str, Any]:
        """Evaluate whether Chief Manager, swarm workers, and clones are all cleanly idle & unblocked."""
        with self._connect() as conn:
            pending_mgr = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM boss_outbox
                WHERE status IN ('pending', 'processing')
                  AND COALESCE(channel, 'manager') = 'manager'
                  AND action NOT IN ('delete_session', 'set_archived', 'restart_bridge')
                """
            ).fetchone()
            pending_mgr_cnt = int(pending_mgr["cnt"]) if pending_mgr else 0

        if pending_mgr_cnt > 0:
            return {
                "ready": False,
                "blocked": False,
                "reason": f"尚有 {pending_mgr_cnt} 条直聊指令正在投递给总控",
            }

        mgr_chat = self.get_manager_chat(message_limit=1, transcript_limit=10)
        active_mgr = mgr_chat.get("manager")
        active_mgr_cid = str((active_mgr or {}).get("conversationId") or "")
        is_running = bool(mgr_chat.get("isRunning"))
        mgr_phase = str(mgr_chat.get("managerPhase") or "idle")
        mgr_bg_tasks = mgr_chat.get("activeBackgroundTasks") or []
        swarm = mgr_chat.get("swarm") or {}
        working_workers = int(swarm.get("workingCount") or 0)
        working_clones = int(swarm.get("workingCloneCount") or 0)

        wait_perm_mgr = bool((mgr_chat.get("waitingPermission") or {}).get("likelyWaitingPermission"))
        wait_perm_workers = len(mgr_chat.get("workerWaitingPermissions") or [])
        perm_total = (1 if wait_perm_mgr else 0) + wait_perm_workers

        with self._connect() as conn:
            emp_rows = conn.execute(
                "SELECT status FROM employees WHERE status != 'dismissed'"
            ).fetchall()
            task_rows = conn.execute(
                "SELECT status FROM tasks WHERE status IN ('waiting_approval', 'blocked')"
            ).fetchall()
            if active_mgr_cid:
                in_prog_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM backlog_items WHERE status = 'in_progress' AND (dispatched_manager_id = ? OR dispatched_manager_id = '')",
                    (active_mgr_cid,),
                ).fetchone()
            else:
                in_prog_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM backlog_items WHERE status = 'in_progress'"
                ).fetchone()
        in_prog_cnt = int(in_prog_row["cnt"]) if in_prog_row else 0
        require_all_done = self.get_setting("dispatch_queue_require_all_done", "0") == "1"

        sql_working = sum(1 for r in emp_rows if str(r["status"]) == "working")
        sql_wait = sum(1 for r in emp_rows if str(r["status"]) == "waiting_approval") + sum(
            1 for r in task_rows if str(r["status"]) == "waiting_approval"
        )
        sql_blocked = sum(1 for r in emp_rows if str(r["status"]) == "blocked") + sum(
            1 for r in task_rows if str(r["status"]) == "blocked"
        )

        if perm_total > 0 or sql_wait > 0 or sql_blocked > 0:
            parts = []
            if perm_total > 0:
                parts.append(f"{perm_total} 项权限确认")
            if sql_wait > 0:
                parts.append(f"{sql_wait} 项待审批")
            if sql_blocked > 0:
                parts.append(f"{sql_blocked} 项阻塞")
            return {
                "ready": False,
                "blocked": True,
                "inProgressCount": in_prog_cnt,
                "requireAllDone": require_all_done,
                "reason": f"检测到卡点（{' / '.join(parts)}），队列已自动暂缓等待处理",
            }

        if mgr_bg_tasks:
            bg_title = str((mgr_bg_tasks[-1] or {}).get("title") or "后台构建/测试/打包")
            return {
                "ready": False,
                "blocked": False,
                "inProgressCount": in_prog_cnt,
                "requireAllDone": require_all_done,
                "reason": f"等待总控后台任务结束：{_truncate(bg_title, 48)}",
            }

        if is_running or mgr_phase == "thinking":
            return {
                "ready": False,
                "blocked": False,
                "inProgressCount": in_prog_cnt,
                "requireAllDone": require_all_done,
                "reason": "最高管理员正在思考与调度中",
            }

        eff_working = max(working_workers, sql_working)
        if eff_working > 0 or working_clones > 0 or mgr_phase != "idle":
            clone_note = f"、{working_clones} 个分身" if working_clones > 0 else ""
            return {
                "ready": False,
                "blocked": False,
                "inProgressCount": in_prog_cnt,
                "requireAllDone": require_all_done,
                "reason": f"等待当前团队完工（{eff_working} 位员工{clone_note}工作中）",
            }

        if active_mgr and str(active_mgr.get("runState") or "") == "RUN_STATE_RUNNING":
            return {
                "ready": False,
                "blocked": False,
                "inProgressCount": in_prog_cnt,
                "requireAllDone": require_all_done,
                "reason": "最高管理员仍在运行中",
            }

        if require_all_done and in_prog_cnt > 0:
            return {
                "ready": False,
                "blocked": False,
                "inProgressCount": in_prog_cnt,
                "requireAllDone": True,
                "reason": f"严格模式：等待 {in_prog_cnt} 条推进中需求单标为已完成（done）",
            }

        return {
            "ready": True,
            "blocked": False,
            "inProgressCount": in_prog_cnt,
            "requireAllDone": require_all_done,
            "reason": "总控与蜂群全员已空闲",
        }

    def tick_dispatch_queue(
        self,
        *,
        debounce_seconds: Optional[float] = None,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Background bridge tick: continuously tracks team_idle_since and safely dispatches next queued item."""
        queued = self.list_dispatch_queue(include_history=False)
        now_obj = now_dt if now_dt is not None else datetime.now(timezone.utc)
        now_iso = now_obj.strftime("%Y-%m-%dT%H:%M:%SZ")

        def _set_meta(idle_since: Optional[str], reason: str, *, touch_idle: bool = True) -> None:
            with self._connect() as conn:
                if touch_idle:
                    if idle_since is None:
                        conn.execute("DELETE FROM settings WHERE key = 'dispatch_queue_idle_since'")
                    else:
                        conn.execute(
                            """
                            INSERT INTO settings (key, value, updated_at) VALUES ('dispatch_queue_idle_since', ?, ?)
                            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                            """,
                            (idle_since, now_iso),
                        )
                if reason:
                    conn.execute(
                        """
                        INSERT INTO settings (key, value, updated_at) VALUES ('dispatch_queue_last_reason', ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                        """,
                        (reason, now_iso),
                    )
                else:
                    conn.execute("DELETE FROM settings WHERE key = 'dispatch_queue_last_reason'")

        # Always evaluate live idle status so team_idle_since stays accurate even before items are queued
        ev = self.evaluate_team_idle_for_queue()
        idle_since_raw = self.get_setting("dispatch_queue_idle_since", "")
        idle_since_dt = _parse_iso(idle_since_raw) if idle_since_raw else None

        if not ev["ready"]:
            _set_meta(None, ev["reason"] if queued else "")
            if not queued:
                return {"dispatched": False, "status": "empty"}
            if self.get_setting("dispatch_queue_paused", "0") == "1":
                _set_meta(None, "队列已手动暂停", touch_idle=False)
                return {"dispatched": False, "status": "paused"}
            return {
                "dispatched": False,
                "status": "blocked" if ev["blocked"] else "busy",
                "reason": ev["reason"],
            }

        # Team is genuinely idle & zero active background tasks -> preserve/start continuous idle clock
        if idle_since_dt is None:
            idle_since_raw = now_iso
            idle_since_dt = now_obj
            _set_meta(idle_since_raw, "" if not queued else ev["reason"])

        if not queued:
            _set_meta(idle_since_raw, "", touch_idle=False)
            return {"dispatched": False, "status": "empty"}

        if self.get_setting("dispatch_queue_paused", "0") == "1":
            _set_meta(None, "队列已手动暂停")
            return {"dispatched": False, "status": "paused"}

        in_prog_cnt = int(ev.get("inProgressCount") or 0)
        if debounce_seconds is not None:
            req_debounce = max(0.0, float(debounce_seconds))
        elif in_prog_cnt > 0:
            req_debounce = DISPATCH_QUEUE_IN_PROGRESS_DEBOUNCE_SECONDS
        else:
            req_debounce = DISPATCH_QUEUE_IDLE_DEBOUNCE_SECONDS

        elapsed = max(0.0, (now_obj - idle_since_dt).total_seconds())
        if elapsed < req_debounce:
            if in_prog_cnt > 0 and debounce_seconds is None:
                reason = f"尚有 {in_prog_cnt} 条推进中需求未标完成，延长防抖确认中（{int(elapsed)}/{int(req_debounce)}s）"
            else:
                reason = f"全员已空闲，防抖确认中（{int(elapsed)}/{int(req_debounce)}s）"
            _set_meta(idle_since_raw, reason)
            return {"dispatched": False, "status": "debouncing", "elapsedSec": elapsed, "reason": reason}

        next_entry = queued[0]
        exec_res = self._execute_dispatch_queue_entry(next_entry)
        return {
            "dispatched": bool(exec_res.get("dispatched")),
            "status": "dispatched" if exec_res.get("dispatched") else ("skipped" if exec_res.get("skipped") else "failed"),
            "entry": next_entry,
            "error": exec_res.get("error"),
        }

    def get_dispatch_queue_state(
        self,
        *,
        precomputed_busy: Optional[bool] = None,
        precomputed_blocked: Optional[bool] = None,
        precomputed_reason: Optional[str] = None,
        precomputed_in_progress: Optional[int] = None,
    ) -> Dict[str, Any]:
        all_q = self.list_dispatch_queue(include_history=True)
        queued = [x for x in all_q if x["status"] == "queued"]
        recent = [x for x in all_q if x["status"] != "queued"][:5]
        paused = self.get_setting("dispatch_queue_paused", "0") == "1"
        require_all_done = self.get_setting("dispatch_queue_require_all_done", "0") == "1"
        idle_since = self.get_setting("dispatch_queue_idle_since", "")
        last_reason = self.get_setting("dispatch_queue_last_reason", "")

        if precomputed_busy is None or precomputed_blocked is None:
            ev = self.evaluate_team_idle_for_queue()
            team_busy = not ev["ready"]
            blocked = bool(ev["blocked"])
            live_reason = ev["reason"]
            in_prog_cnt = int(ev.get("inProgressCount") or 0)
        else:
            team_busy = bool(precomputed_busy)
            blocked = bool(precomputed_blocked)
            live_reason = precomputed_reason or ""
            in_prog_cnt = int(precomputed_in_progress or 0)

        if not queued:
            eff_reason = last_reason or ""
        elif paused:
            eff_reason = "队列已手动暂停"
        elif blocked:
            eff_reason = live_reason or last_reason or "检测到待审批/阻塞卡点，队列已自动暂缓"
        else:
            eff_reason = last_reason or live_reason or "等待当前团队完工后自动接棒"

        eff_debounce = (
            int(DISPATCH_QUEUE_IN_PROGRESS_DEBOUNCE_SECONDS)
            if (in_prog_cnt > 0 and not require_all_done)
            else int(DISPATCH_QUEUE_IDLE_DEBOUNCE_SECONDS)
        )

        return {
            "paused": paused,
            "requireAllDone": require_all_done,
            "queuedCount": len(queued),
            "inProgressCount": in_prog_cnt,
            "items": queued,
            "recentHistory": recent,
            "idleSince": idle_since,
            "debounceSeconds": eff_debounce,
            "statusReason": eff_reason,
            "teamBusy": team_busy,
            "blocked": blocked,
        }

    # ---- Manager Handover / Context Succession System (HO-xxx) ----

    @staticmethod
    def _normalize_handover_roster(raw: Any) -> List[Dict[str, str]]:
        if not isinstance(raw, list):
            return []
        out: List[Dict[str, str]] = []
        seen: Set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            swarm_name = str(item.get("swarmName") or item.get("swarm_name") or "").strip()
            name = str(item.get("name") or swarm_name).strip()
            if not name:
                continue
            key = (swarm_name or name).lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "name": name,
                    "swarmName": swarm_name,
                    "roleTitle": str(item.get("roleTitle") or item.get("role_title") or "").strip(),
                    "department": str(item.get("department") or "").strip(),
                    "workspaceMode": str(item.get("workspaceMode") or item.get("workspace_mode") or "inherit").strip(),
                    "summary": _truncate(str(item.get("summary") or item.get("currentActivity") or "").strip(), 140),
                    "sourceTranscriptPath": str(
                        item.get("sourceTranscriptPath") or item.get("source_transcript_path") or ""
                    ).strip(),
                }
            )
            if len(out) >= 24:
                break
        return out

    def _row_to_handover(self, row: sqlite3.Row) -> Dict[str, Any]:
        try:
            raw_roster = json.loads(row["roster_snapshot_json"] or "[]")
        except json.JSONDecodeError:
            raw_roster = []
        roster = self._normalize_handover_roster(raw_roster)
        tpath = str(row["source_transcript_path"] or "")
        bpath = str(row["source_board_path"] or "")
        return {
            "id": str(row["id"]),
            "title": str(row["title"]),
            "sourceManagerId": str(row["source_manager_id"] or ""),
            "sourceManagerTitle": str(row["source_manager_title"] or ""),
            "projectName": str(row["project_name"] or ""),
            "workspacePath": str(row["workspace_path"] or ""),
            "summaryMarkdown": str(row["summary_markdown"] or ""),
            "rosterSnapshot": roster,
            "sourceTranscriptPath": tpath,
            "sourceBoardPath": bpath,
            "hasLocalLogs": bool((tpath and Path(tpath).is_file()) or (bpath and Path(bpath).is_file())),
            "generationMode": str(row["generation_mode"] or "auto"),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    def _fetch_all_handovers_in_conn(self, conn: sqlite3.Connection) -> List[Dict[str, Any]]:
        rows = conn.execute("SELECT * FROM handovers ORDER BY updated_at DESC, id DESC").fetchall()
        return [self._row_to_handover(r) for r in rows]

    def _write_handovers_backup(self, items: List[Dict[str, Any]]) -> None:
        self._write_json_atomic(
            self.handovers_backup_path,
            {"updatedAt": utc_now_iso(), "handovers": items},
        )

    def _ensure_handovers_hydrated(self, conn: sqlite3.Connection) -> None:
        cnt_row = conn.execute("SELECT COUNT(*) AS cnt FROM handovers").fetchone()
        if cnt_row and int(cnt_row["cnt"]) > 0:
            return
        if self.handovers_backup_path is None:
            return
        backup = self._read_json_file(self.handovers_backup_path)
        if not isinstance(backup, dict):
            return
        raw_list = backup.get("handovers")
        if not isinstance(raw_list, list):
            return
        now = utc_now_iso()
        for ho in raw_list:
            if not isinstance(ho, dict):
                continue
            hid = str(ho.get("id") or "").strip()
            title = str(ho.get("title") or "").strip()
            if not hid or not title:
                continue
            roster = self._normalize_handover_roster(ho.get("rosterSnapshot"))
            conn.execute(
                """
                INSERT OR IGNORE INTO handovers (
                    id, title, source_manager_id, source_manager_title,
                    project_name, workspace_path, summary_markdown,
                    roster_snapshot_json, source_transcript_path, source_board_path,
                    generation_mode, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    hid,
                    title,
                    str(ho.get("sourceManagerId") or "").strip(),
                    str(ho.get("sourceManagerTitle") or "").strip(),
                    str(ho.get("projectName") or "").strip(),
                    str(ho.get("workspacePath") or "").strip(),
                    str(ho.get("summaryMarkdown") or "").strip(),
                    json.dumps(roster, ensure_ascii=False),
                    str(ho.get("sourceTranscriptPath") or "").strip(),
                    str(ho.get("sourceBoardPath") or "").strip(),
                    str(ho.get("generationMode") or "auto").strip(),
                    str(ho.get("createdAt") or now),
                    str(ho.get("updatedAt") or now),
                ),
            )

    def list_handovers(self, *, project: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            self._ensure_handovers_hydrated(conn)
            items = self._fetch_all_handovers_in_conn(conn)
        clean_proj = (project or "").strip().lower()
        if clean_proj:
            items = [
                h
                for h in items
                if clean_proj in (h["projectName"] or "").lower()
                or clean_proj in (h["workspacePath"] or "").lower()
            ]
        return items

    def get_handover(self, handover_id: str) -> Dict[str, Any]:
        clean = (handover_id or "").strip()
        if not clean:
            raise ValueError("交接档案编号不能为空。")
        with self._connect() as conn:
            self._ensure_handovers_hydrated(conn)
            row = conn.execute(
                "SELECT * FROM handovers WHERE UPPER(id) = UPPER(?)", (clean,)
            ).fetchone()
            if not row:
                raise ValueError(f"未找到交接档案：{clean}")
            return self._row_to_handover(row)

    def save_handover(
        self,
        *,
        title: str,
        summary_markdown: str,
        handover_id: Optional[str] = None,
        source_manager_id: str = "",
        source_manager_title: str = "",
        project_name: str = "",
        workspace_path: str = "",
        roster_snapshot: Any = None,
        source_transcript_path: str = "",
        source_board_path: str = "",
        generation_mode: str = "manual",
    ) -> Dict[str, Any]:
        clean_title = (title or "").strip()
        clean_md = (summary_markdown or "").strip()
        if not clean_title and not clean_md:
            raise ValueError("交接档案标题和正文不能同时为空。")
        if not clean_title:
            clean_title = _truncate(clean_md.splitlines()[0].lstrip("#").strip(), 48) or "总控交接档案"

        clean_ws = (workspace_path or "").strip()
        clean_proj = (project_name or "").strip() or (Path(clean_ws).name if clean_ws else "")
        clean_src_id = (source_manager_id or "").strip()
        clean_src_title = (source_manager_title or "").strip()
        clean_tpath = (source_transcript_path or "").strip()
        clean_bpath = (source_board_path or "").strip()
        clean_mode = (generation_mode or "manual").strip().lower()
        if clean_mode not in ("auto", "ai_summary", "manual"):
            clean_mode = "manual"

        # Auto-enrich source paths & roster if source_manager_id was provided without them
        if clean_src_id and (not clean_tpath or not clean_bpath or not roster_snapshot):
            with self._connect() as conn:
                mrow = conn.execute(
                    "SELECT * FROM manager_sessions WHERE conversation_id = ?", (clean_src_id,)
                ).fetchone()
            if mrow:
                mobj = self._row_to_manager(mrow)
                if not clean_src_title:
                    clean_src_title = mobj["title"]
                if not clean_ws and mobj["workspacePath"]:
                    clean_ws = mobj["workspacePath"]
                    if not clean_proj:
                        clean_proj = Path(clean_ws).name
                if not clean_tpath and mobj.get("transcriptPath"):
                    clean_tpath = str(mobj["transcriptPath"])
            tp = discover_transcript_path(clean_src_id, clean_tpath or None)
            if tp and not clean_tpath:
                clean_tpath = str(tp)
            sdir = discover_swarm_dir(clean_src_id, clean_tpath or None)
            if sdir and not clean_bpath and (sdir / "board.jsonl").is_file():
                clean_bpath = str(sdir / "board.jsonl")
            if not roster_snapshot:
                roster_snapshot = self._collect_manager_roster_snapshot(clean_src_id, clean_tpath, clean_ws)

        norm_roster = self._normalize_handover_roster(roster_snapshot)
        now = utc_now_iso()
        clean_hid = (handover_id or "").strip()

        with self._connect() as conn:
            self._ensure_handovers_hydrated(conn)
            existing = (
                conn.execute("SELECT * FROM handovers WHERE UPPER(id) = UPPER(?)", (clean_hid,)).fetchone()
                if clean_hid
                else None
            )
            if existing:
                hid = str(existing["id"])
                conn.execute(
                    """
                    UPDATE handovers
                    SET title = ?,
                        source_manager_id = CASE WHEN ? != '' THEN ? ELSE source_manager_id END,
                        source_manager_title = CASE WHEN ? != '' THEN ? ELSE source_manager_title END,
                        project_name = CASE WHEN ? != '' THEN ? ELSE project_name END,
                        workspace_path = CASE WHEN ? != '' THEN ? ELSE workspace_path END,
                        summary_markdown = ?,
                        roster_snapshot_json = CASE WHEN ? != '[]' THEN ? ELSE roster_snapshot_json END,
                        source_transcript_path = CASE WHEN ? != '' THEN ? ELSE source_transcript_path END,
                        source_board_path = CASE WHEN ? != '' THEN ? ELSE source_board_path END,
                        generation_mode = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        clean_title,
                        clean_src_id,
                        clean_src_id,
                        clean_src_title,
                        clean_src_title,
                        clean_proj,
                        clean_proj,
                        clean_ws,
                        clean_ws,
                        clean_md,
                        json.dumps(norm_roster, ensure_ascii=False),
                        json.dumps(norm_roster, ensure_ascii=False),
                        clean_tpath,
                        clean_tpath,
                        clean_bpath,
                        clean_bpath,
                        clean_mode,
                        now,
                        hid,
                    ),
                )
            else:
                hid = clean_hid or self._next_code(conn, "handovers", "HO", 3)
                conn.execute(
                    """
                    INSERT INTO handovers (
                        id, title, source_manager_id, source_manager_title,
                        project_name, workspace_path, summary_markdown,
                        roster_snapshot_json, source_transcript_path, source_board_path,
                        generation_mode, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        hid,
                        clean_title,
                        clean_src_id,
                        clean_src_title,
                        clean_proj,
                        clean_ws,
                        clean_md,
                        json.dumps(norm_roster, ensure_ascii=False),
                        clean_tpath,
                        clean_bpath,
                        clean_mode,
                        now,
                        now,
                    ),
                )
            row = conn.execute("SELECT * FROM handovers WHERE id = ?", (hid,)).fetchone()
            all_hos = self._fetch_all_handovers_in_conn(conn)
            saved = self._row_to_handover(row)

        self._write_handovers_backup(all_hos)
        return {"handover": saved}

    def delete_handover(self, handover_id: str) -> Dict[str, Any]:
        clean = (handover_id or "").strip()
        if not clean:
            raise ValueError("交接档案编号不能为空。")
        with self._connect() as conn:
            self._ensure_handovers_hydrated(conn)
            row = conn.execute(
                "SELECT id FROM handovers WHERE UPPER(id) = UPPER(?)", (clean,)
            ).fetchone()
            if not row:
                raise ValueError(f"未找到交接档案：{clean}")
            target_id = str(row["id"])
            conn.execute("DELETE FROM handovers WHERE id = ?", (target_id,))
            all_hos = self._fetch_all_handovers_in_conn(conn)
        self._write_handovers_backup(all_hos)
        return {"deletedId": target_id}

    def _collect_manager_roster_snapshot(
        self,
        manager_cid: str,
        transcript_path: Optional[str] = None,
        workspace_path: str = "",
    ) -> List[Dict[str, str]]:
        swarm_state = parse_swarm_state(
            manager_cid,
            transcript_path=transcript_path,
            board_limit=160,
        )
        role_templates = self.list_role_templates(workspace_path or None)
        roster: List[Dict[str, str]] = []
        posts = swarm_state.get("posts") or []
        for sm in swarm_state.get("members") or []:
            if sm.get("killed") or sm.get("isHelper") or sm.get("isClone"):
                continue
            s_name = sm["swarmName"]
            low = s_name.lower()
            related = [
                p for p in posts
                if p["agent"].lower() == low or low in p.get("mentions", [])
            ]
            prof = self._infer_swarm_employee_profile(
                s_name, False, sm["role"], related, sm["avatarColor"], role_templates=role_templates
            )
            clean_nick = re.sub(rf"\s*\({re.escape(s_name)}\)\s*$", "", str(prof["displayName"] or "")).strip() or s_name
            last_note = sm.get("currentActivity") or (related[-1]["text"] if related else "")
            roster.append(
                {
                    "name": clean_nick,
                    "swarmName": s_name,
                    "roleTitle": prof["roleTitle"],
                    "department": prof["department"],
                    "workspaceMode": str(sm.get("workspaceMode") or "inherit"),
                    "summary": _truncate(re.sub(r"\s+", " ", str(last_note or "")).strip(), 120),
                    "sourceTranscriptPath": str(sm.get("transcriptPath") or "").strip(),
                }
            )
        return self._normalize_handover_roster(roster)

    def extract_handover_draft(
        self,
        manager_conversation_id: Optional[str] = None,
        *,
        save_immediately: bool = False,
    ) -> Dict[str, Any]:
        target_cid = (manager_conversation_id or "").strip() or (self.get_active_manager_id() or "")
        mgr_obj: Optional[Dict[str, Any]] = None
        if target_cid:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM manager_sessions WHERE conversation_id = ?", (target_cid,)
                ).fetchone()
                if row:
                    mgr_obj = self._row_to_manager(row)

        src_title = (mgr_obj["title"] if mgr_obj else "") or DEFAULT_MANAGER_TITLE
        ws_path = (mgr_obj["workspacePath"] if mgr_obj else "") or str(self.get_preferences().get("defaultWorkspacePath") or "")
        proj_name = Path(ws_path).name if ws_path else ""
        tpath = discover_transcript_path(target_cid, mgr_obj.get("transcriptPath") if mgr_obj else None) if target_cid else None
        tpath_str = str(tpath) if tpath and tpath.is_file() else ""
        sdir = discover_swarm_dir(target_cid, tpath_str or None) if target_cid else None
        bpath_str = str(sdir / "board.jsonl") if (sdir and (sdir / "board.jsonl").is_file()) else ""

        roster = self._collect_manager_roster_snapshot(target_cid, tpath_str or None, ws_path) if target_cid else []
        parsed_chat = parse_manager_chat_transcript(tpath, limit=60) if tpath and tpath.is_file() else {"messages": [], "totalSteps": 0}
        msgs = parsed_chat.get("messages") or []
        boss_msgs = [m for m in msgs if m.get("role") == "boss" and str(m.get("content") or "").strip()]
        mgr_msgs = [m for m in msgs if m.get("role") == "manager" and str(m.get("content") or "").strip()]

        open_backlog = self.list_backlog_items(status="open", include_archived=False)
        if proj_name:
            proj_backlog = [b for b in open_backlog if (b.get("projectName") or "").lower() == proj_name.lower() or not b.get("projectName")]
            if proj_backlog:
                open_backlog = proj_backlog

        date_tag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        draft_title = f"{src_title} · 上下文交接 ({date_tag})"
        lines: List[str] = [
            f"## 1. 项目概况与继任来源",
            f"- **前任总控**：{src_title}（`{target_cid[:8] if target_cid else '无'}`，累计 {parsed_chat.get('totalSteps', 0)} 步）",
            f"- **目标项目**：{proj_name or '未指定'}" + (f"（`{ws_path}`）" if ws_path else ""),
            "",
            "## 2. 原班团队花名与分工（后续招人请优先沿用）",
        ]
        if roster:
            for r in roster:
                extra = f" — 近期进展：{r['summary']}" if r.get("summary") else ""
                lines.append(
                    f"- **{r['name']}**（`{r['swarmName']}` · {r['roleTitle']} / {r['department']}，ws:`{r['workspaceMode']}`）{extra}"
                )
        else:
            lines.append("- 当前暂无活跃蜂群花名册，后续按项目生效岗位模板招聘即可。")

        lines.extend(["", "## 3. 近期关键用户指令与决策要点"])
        if boss_msgs:
            for m in boss_msgs[-8:]:
                one_line = _truncate(re.sub(r"\s+", " ", str(m["content"])).strip(), 180)
                lines.append(f"- [{m.get('createdAt', '')[:16]}] {one_line}")
        else:
            lines.append("- （暂无解析到近期用户对话记录，可手动补充关键背景。）")

        lines.extend(["", "## 4. 前任总控关键结论与阶段交付"])
        if mgr_msgs:
            for m in mgr_msgs[-5:]:
                snippet = _truncate(re.sub(r"\s+", " ", str(m["content"])).strip(), 260)
                lines.append(f"- {snippet}")
        else:
            lines.append("- （暂无前任总控结论摘要。）")

        lines.extend(["", "## 5. 当前关联待排需求与未修 Bug"])
        if open_backlog:
            for b in open_backlog[:10]:
                tag = "BUG" if b.get("itemType") == "bug" else "REQ"
                grp = f"【{b['groupName']}】" if b.get("groupName") else ""
                lines.append(f"- `{b['id']}` [{tag} / {b['priority']}] {grp}{b['title']}")
            if len(open_backlog) > 10:
                lines.append(f"- …另有 {len(open_backlog) - 10} 条，可调用 `list_backlog` 随时查阅。")
        else:
            lines.append("- 当前无待启动条目。")

        lines.extend(
            [
                "",
                "## 6. 踩坑教训与维护者协作偏好（可在此补充或让老总控深度述职覆盖）",
                "- 严守项目根目录 `AGENTS.md` / `GEMINI.md` 规范，写代码前先呈报《修改前说明》待明确同意后实施。",
                "- 交付 HTML 原型或关键文档时附 `[文件名](file:///绝对路径)` 便于控制台一键直开。",
            ]
        )

        summary_md = "\n".join(lines)
        if save_immediately:
            return self.save_handover(
                title=draft_title,
                summary_markdown=summary_md,
                source_manager_id=target_cid,
                source_manager_title=src_title,
                project_name=proj_name,
                workspace_path=ws_path,
                roster_snapshot=roster,
                source_transcript_path=tpath_str,
                source_board_path=bpath_str,
                generation_mode="auto",
            )

        return {
            "draft": {
                "title": draft_title,
                "sourceManagerId": target_cid,
                "sourceManagerTitle": src_title,
                "projectName": proj_name,
                "workspacePath": ws_path,
                "summaryMarkdown": summary_md,
                "rosterSnapshot": roster,
                "sourceTranscriptPath": tpath_str,
                "sourceBoardPath": bpath_str,
                "generationMode": "auto",
            }
        }

    def request_ai_handover(
        self,
        manager_conversation_id: Optional[str] = None,
        *,
        extra_focus: str = "",
    ) -> Dict[str, Any]:
        target_cid = (manager_conversation_id or "").strip() or (self.get_active_manager_id() or "")
        if not target_cid:
            raise ValueError("当前没有可述职的最高管理员会话。")
        mgr_title = DEFAULT_MANAGER_TITLE
        ws_path = ""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM manager_sessions WHERE conversation_id = ?", (target_cid,)
            ).fetchone()
            if row:
                mgr_title = str(row["title"] or DEFAULT_MANAGER_TITLE)
                ws_path = str(row["workspace_path"] or "")
        proj_name = Path(ws_path).name if ws_path else ""
        focus_line = f"\n- **用户特别关注**：{extra_focus.strip()}" if (extra_focus or "").strip() else ""
        prompt = (
            "我准备启动一位全新的「继任最高管理员」来接替你的上下文（用于上下文瘦身、项目迁移或跨设备继承）。\n"
            "请不要修改代码、不要拉起新员工，直接将你当前掌握的核心上下文浓缩成一份高密度《总控述职交接报告》，"
            "然后立即调用 MCP 工具 `save_handover_brief` 将它持久化保存到交接档案库中。\n\n"
            "交接报告（`summary_markdown`）请精炼覆盖以下 5 个部分（总字数建议 800–2500 字，去掉过程流水账，保留高价值决策）：\n"
            "1. **项目核心架构与已拍板决策**：不可违背的设计约束、接口边界与近期重大改动；\n"
            "2. **原班蜂群团队花名与职责边界**：每位核心成员的花名、岗位、代号前缀及各自负责的目录/模块（便于新总控原班延续）；\n"
            "3. **当前阶段进度与未完事项**：已完成里程碑、进行中或待验证项；\n"
            "4. **踩过的坑与关键注意事项**：环境限制、易错点、构建/测试要点；\n"
            "5. **维护者沟通与协作偏好**：我强调过的习惯与禁忌。"
            f"{focus_line}\n\n"
            f"调用 `save_handover_brief` 时请传入：`source_manager_id=\"{target_cid}\"`、`source_manager_title=\"{mgr_title}\"`"
            + (f"、`project_name=\"{proj_name}\"`、`workspace_path=\"{ws_path}\"`" if ws_path else "")
            + "、`generation_mode=\"ai_summary\"`。落盘完成后只简洁回复生成的 `HO-xxx` 档案编号即可。"
        )
        enqueued = self.enqueue_boss_message(
            content=prompt,
            target_manager_id=target_cid,
            start_new=False,
        )
        return {
            "targetManagerId": target_cid,
            "outboxItem": enqueued["outboxItem"],
        }

    def launch_successor_manager(
        self,
        handover_id: str,
        *,
        workspace_path: str = "",
        project_id: str = "",
        title: str = "",
        model: Optional[str] = None,
        extra_instruction: str = "",
        archive_source: bool = False,
        restore_roster: bool = True,
        roster_swarm_names: Optional[List[str]] = None,
        auto_archive_successor: Optional[bool] = None,
    ) -> Dict[str, Any]:
        ho = self.get_handover(handover_id)
        prefs = self.get_preferences()
        eff_ws = (workspace_path or "").strip() or ho.get("workspacePath") or str(prefs.get("defaultWorkspacePath") or "")
        eff_proj = Path(eff_ws).name if eff_ws else (ho.get("projectName") or "")
        eff_title = (
            (title or "").strip()
            or (f"{eff_proj} 研发总控" if eff_proj else "")
            or ho.get("sourceManagerTitle")
            or str(prefs.get("defaultManagerTitle") or DEFAULT_MANAGER_TITLE)
        )

        body_md = ho["summaryMarkdown"].strip()
        if len(body_md) > 14000:
            body_md = body_md[:14000].rstrip() + "\n\n（正文已截断以保持精炼上下文）"

        lines: List[str] = [
            f"你作为**继任最高管理员**正式接管本团队，以下为你继承的精炼上下文交接档案 **`{ho['id']}`：《{ho['title']}》**（来源前任总控：{ho['sourceManagerTitle'] or '前任总控'}）：",
            "",
            body_md,
            "",
        ]
        roster = ho.get("rosterSnapshot") or []
        selected_roster: List[Dict[str, str]] = []
        if restore_roster and roster:
            if roster_swarm_names is not None:
                allow_set = {str(x).strip().lower() for x in roster_swarm_names if str(x).strip()}
                selected_roster = [
                    r
                    for r in roster
                    if (r.get("swarmName") or r.get("name") or "").strip().lower() in allow_set
                ]
            else:
                selected_roster = list(roster)

        if selected_roster:
            lines.append(f"### 原班蜂群团队一键复编清单（共 {len(selected_roster)} 位，请立即复编待命）")
            lines.append(
                "由于 Antigravity 原生蜂群按总控会话隔离，为避免新总控丢失团队班底并帮原班员工完成上下文瘦身，"
                f"请你立刻调用 `swarm(action=\"title\", title=\"{eff_title}\")`，"
                "然后按下方清单**并行一次性调用 `swarm(action=\"add\", name=\"<原代号>\", workspace=\"inherit\", brief=\"...\")`**（`model` 留空继承）复编全部原班成员："
            )
            for r in selected_roster:
                s_name = (r.get("swarmName") or r.get("name") or "").strip()
                nick = (r.get("name") or s_name).strip()
                role_txt = " / ".join(x for x in (r.get("roleTitle"), r.get("department")) if x)
                sum_txt = f"；近期进展：{r['summary']}" if r.get("summary") else ""
                tp_raw = str(r.get("sourceTranscriptPath") or "").strip()
                tp_txt = f"；同机前世只读日志（按需检索，切勿全文读入）：`{tp_raw}`" if (tp_raw and Path(tp_raw).is_file()) else ""
                lines.append(f"- `{s_name}` | 花名：**{nick}**（{role_txt or '原班成员'}）{sum_txt}{tp_txt}")
            lines.append("")
            lines.append("**复编每名员工的 `brief` 必须包含**：")
            lines.append("1. 首行写明 `花名：<原花名>`、岗位边界与上方交接档案中与其模块相关的核心架构约束/近期成果；")
            lines.append("2. 明确赋能**主动并行分身机制**：后续接到含 2+ 互不冲突子模块/文件面的任务时，主动调用 `swarm(action=\"add\", name=\"<代号>-sub-<序号>\", fork=\"<代号>\", workspace=\"share\"|\"inherit\", brief=\"...\")` 派生并行分身提速，完工合入主工作区并 `kill` 回收；")
            lines.append("3. 明确**本次仅做原班复编入职报到**：用 1–2 句话在消息板 `@coordinator` 确认已就位即刻进入 `waiting` 零消耗待命态，**严禁修改任何代码、配置或运行构建/测试命令**。")
            lines.append("")
        elif roster:
            lines.append("### 团队原班花名延续约束")
            lines.append("后续需要通过 `swarm(action=\"add\")` 招人时，请优先沿用上述原班花名、岗位代号前缀与模块边界，保持团队连续性。")
            lines.append("")

        local_refs: List[str] = []
        src_tp = str(ho.get("sourceTranscriptPath") or "").strip()
        src_bp = str(ho.get("sourceBoardPath") or "").strip()
        if src_tp and Path(src_tp).is_file():
            local_refs.append(f"- 前任总控对话日志：`{src_tp}`")
        if src_bp and Path(src_bp).is_file():
            local_refs.append(f"- 前任蜂群消息板：`{src_bp}`")
        if local_refs:
            lines.append("### 同机只读溯源参考（按需查阅，严禁全文读入）")
            lines.extend(local_refs)
            lines.append("仅当上方交接摘要缺少某个具体细节时，再按需检索对应片段，切勿全量读入以免污染新会话上下文。")
            lines.append("")

        clean_extra = (extra_instruction or "").strip()
        if clean_extra:
            lines.append(f"### 本次交接附加指令\n{clean_extra}\n")

        if selected_roster:
            lines.append(
                f"请先并行调用 `swarm(action=\"add\")` 完成上述 {len(selected_roster)} 位原班员工的复编入职待命（全员只报到不改码），"
                "然后用精炼中文向我汇报接班就位情况（简短复述核心项目背景、关键架构约束、已复编花名册与当前首要待办），等待我的下一步指令。"
            )
        else:
            lines.append(
                "请先用精炼中文确认你已完整接班（简短复述核心项目背景、关键架构约束、原班分工与当前首要待办），**不要立即拉起蜂群员工或修改代码**，等待我的下一步指令。"
            )

        eff_auto_arch = (
            bool(auto_archive_successor)
            if auto_archive_successor is not None
            else bool(prefs.get("autoArchiveTeamSessions", False))
        )
        enqueued = self.enqueue_boss_message(
            content="\n".join(lines),
            model=model,
            start_new=True,
            title=eff_title,
            workspace_path=eff_ws,
            project_id=project_id,
            auto_archive=eff_auto_arch,
        )
        archived_source_outbox = None
        if archive_source and ho.get("sourceManagerId"):
            archived_source_outbox = self.enqueue_set_archived(ho["sourceManagerId"], archived=True)
        return {
            "handover": ho,
            "restoredRosterCount": len(selected_roster),
            "autoArchiveSuccessor": eff_auto_arch,
            "outboxItem": enqueued["outboxItem"],
            "archivedSource": archived_source_outbox,
        }

    # ---- Tracking / settings ----

    def is_tracked_conversation(self, conversation_id: str) -> bool:
        cid = (conversation_id or "").strip()
        if not cid or not self.db_path.is_file():
            return False
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM manager_sessions WHERE conversation_id = ?
                UNION ALL
                SELECT 1 FROM employees WHERE conversation_id = ?
                LIMIT 1
                """,
                (cid, cid),
            ).fetchone()
            return row is not None

    def get_active_manager_id(self) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT conversation_id FROM manager_sessions WHERE is_active = 1 ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            if row:
                return str(row["conversation_id"])
            row = conn.execute(
                "SELECT conversation_id FROM manager_sessions ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            return str(row["conversation_id"]) if row else None

    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.set_settings({key: value})

    def set_settings(self, mapping: Dict[str, str]) -> None:
        if not mapping:
            return
        now = utc_now_iso()
        with self._connect() as conn:
            for k, v in mapping.items():
                conn.execute(
                    """
                    INSERT INTO settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (str(k), str(v), now),
                )

    def update_bridge_heartbeat(
        self,
        *,
        pid: int,
        status: str = "ready",
        detail: str = "",
        project_id: Optional[str] = None,
        workspace_path: Optional[str] = None,
        version: str = "1.0.0",
    ) -> None:
        updates: Dict[str, str] = {
            "bridge_heartbeat_at": utc_now_iso(),
            "bridge_pid": str(pid),
            "bridge_status": (status or "ready").strip(),
            "bridge_detail": (detail or "").strip(),
            "bridge_version": version,
        }
        if project_id:
            updates["project_id"] = project_id.strip()
        if workspace_path:
            updates["workspace_path"] = workspace_path.strip()
        self.set_settings(updates)

    def get_bridge_status(self, sidecar_config_path: Optional[Path] = None) -> Dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            cfg = {str(r["key"]): str(r["value"]) for r in rows}
            pending_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM boss_outbox WHERE status IN ('pending', 'processing') AND action NOT IN ('delete_session', 'set_archived', 'restart_bridge')"
            ).fetchone()
            failed_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM boss_outbox WHERE status = 'failed' AND action NOT IN ('delete_session', 'set_archived', 'restart_bridge')"
            ).fetchone()

        prefs = self.get_preferences()
        hb_iso = cfg.get("bridge_heartbeat_at", "")
        hb_dt = _parse_iso(hb_iso)
        age_sec: Optional[float] = None
        if hb_dt is not None:
            age_sec = max(0.0, (datetime.now(timezone.utc) - hb_dt).total_seconds())

        raw_status = cfg.get("bridge_status", "offline")
        online = (
            hb_dt is not None
            and age_sec is not None
            and age_sec <= BRIDGE_HEARTBEAT_TTL_SECONDS
            and raw_status not in ("stopped", "offline")
        )

        sc_path = sidecar_config_path or resolve_sidecar_config_path()
        sidecar_installed = sc_path.is_file()
        install_script = (Path(__file__).resolve().parent / "install_local.py").resolve()

        if online:
            effective_status = raw_status if raw_status in ("ready", "degraded", "starting") else "ready"
            detail = cfg.get("bridge_detail") or "直聊桥接在线，可直接与最高管理员对话"
        elif sidecar_installed:
            effective_status = "offline"
            detail = f"直聊桥接未开启：请在左侧 Automations 面板启用「{SIDECAR_DISPLAY_NAME}」（插件已内置，仅需开启一次）"
        else:
            effective_status = "not_installed"
            detail = f"尚未检测到内置桥接配置，请运行 python3 {install_script} 重新安装插件"

        return {
            "online": online,
            "status": effective_status,
            "detail": detail,
            "heartbeatAt": hb_iso or None,
            "heartbeatAgeSec": round(age_sec, 1) if age_sec is not None else None,
            "pid": int(cfg["bridge_pid"]) if cfg.get("bridge_pid", "").isdigit() else None,
            "version": cfg.get("bridge_version") or None,
            "sidecarId": SIDECAR_ID,
            "sidecarDisplayName": SIDECAR_DISPLAY_NAME,
            "sidecarInstalled": sidecar_installed,
            "sidecarConfigPath": str(sc_path),
            "installCommand": f"python3 \"{install_script}\"",
            "projectId": cfg.get("project_id") or None,
            "workspacePath": cfg.get("workspace_path") or None,
            "defaultModel": prefs["defaultModel"],
            "defaultModelLabel": prefs["defaultModelLabel"],
            "enforceUniformModel": prefs["enforceUniformModel"],
            "swarmDefaultEnabled": SWARM_DEFAULT_ENABLED,
            "pendingCount": int(pending_row["cnt"]) if pending_row else 0,
            "failedCount": int(failed_row["cnt"]) if failed_row else 0,
        }

    # ---- Manager sessions & outbox ----

    def _row_to_manager(self, row: sqlite3.Row) -> Dict[str, Any]:
        cid = str(row["conversation_id"])
        keys = row.keys()
        saved_tp = row["transcript_path"] if "transcript_path" in keys else None
        tpath = discover_transcript_path(cid, saved_tp)
        raw_model = str(row["model"]) if ("model" in keys and row["model"]) else ""
        model = "" if raw_model in LEGACY_TIER_ALIASES else raw_model
        run_state = str(row["run_state"]) if ("run_state" in keys and row["run_state"]) else "RUN_STATE_IDLE"
        source = str(row["source"]) if ("source" in keys and row["source"]) else "manual"
        ws = str(row["workspace_path"] or "")
        return {
            "conversationId": cid,
            "conversationUri": f"conversation://{cid}",
            "title": str(row["title"]),
            "workspacePath": ws,
            "projectName": Path(ws).name if ws else "",
            "isActive": bool(row["is_active"]),
            "model": model,
            "modelLabel": get_model_label(model),
            "runState": run_state,
            "source": source,
            "sidebarArchived": bool(row["sidebar_archived"]) if "sidebar_archived" in keys else False,
            "desiredArchived": bool(row["desired_archived"]) if "desired_archived" in keys else False,
            "transcriptAvailable": bool(tpath and tpath.is_file()),
            "transcriptPath": str(tpath) if tpath else None,
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    def init_manager_session(
        self,
        conversation_id: str,
        title: Optional[str] = None,
        workspace_path: Optional[str] = None,
        *,
        model: Optional[str] = None,
        source: Optional[str] = None,
        run_state: Optional[str] = None,
        transcript_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        cid = (conversation_id or "").strip()
        if not cid:
            raise ValueError("conversation_id 不能为空，请传入当前最高管理员会话的 Conversation ID。")
        now = utc_now_iso()
        prefs = self.get_preferences()
        clean_title = (title or "").strip() or prefs["defaultManagerTitle"]
        clean_ws = (workspace_path or "").strip()
        clean_model = (model or "").strip() if model is not None else prefs["defaultModel"]
        if clean_model in LEGACY_TIER_ALIASES:
            clean_model = ""
        clean_source = (source or "").strip()
        clean_run_state = (run_state or "").strip()
        tpath = discover_transcript_path(cid, transcript_path)
        tpath_str = str(tpath) if tpath else ((transcript_path or "").strip() or None)

        unhidden_ids: Optional[Set[str]] = None
        with self._connect() as conn:
            hidden_ids = self._load_hidden_ids(conn)
            if cid in hidden_ids:
                hidden_ids.discard(cid)
                conn.execute("DELETE FROM hidden_managers WHERE conversation_id = ?", (cid,))
                unhidden_ids = hidden_ids
            conn.execute("UPDATE manager_sessions SET is_active = 0 WHERE conversation_id != ?", (cid,))
            existing = conn.execute(
                "SELECT * FROM manager_sessions WHERE conversation_id = ?", (cid,)
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE manager_sessions
                    SET title = COALESCE(NULLIF(?, ''), title),
                        workspace_path = COALESCE(NULLIF(?, ''), workspace_path),
                        model = CASE WHEN ? != '' THEN ? ELSE model END,
                        source = COALESCE(NULLIF(?, ''), source),
                        run_state = COALESCE(NULLIF(?, ''), run_state),
                        transcript_path = COALESCE(NULLIF(?, ''), transcript_path),
                        is_active = 1,
                        updated_at = ?
                    WHERE conversation_id = ?
                    """,
                    (
                        (title or "").strip(),
                        clean_ws,
                        clean_model,
                        clean_model,
                        clean_source,
                        clean_run_state,
                        tpath_str or "",
                        now,
                        cid,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO manager_sessions (
                        conversation_id, title, workspace_path, model, transcript_path,
                        run_state, source, is_active, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        cid,
                        clean_title,
                        clean_ws,
                        clean_model,
                        tpath_str,
                        clean_run_state or "RUN_STATE_IDLE",
                        clean_source or "manual",
                        now,
                        now,
                    ),
                )

        if unhidden_ids is not None:
            self._write_hidden_backup_ids(unhidden_ids)

        dashboard = self.get_dashboard(manager_conversation_id=cid)
        current_emps = [e for e in dashboard["employees"] if e["isCurrentManager"] and e["status"] != "dismissed"]
        legacy_emps = [e for e in dashboard["employees"] if not e["isCurrentManager"] and e["status"] != "dismissed"]
        return {
            "managerConversationId": cid,
            "title": clean_title,
            "workspacePath": clean_ws,
            "currentManagerEmployees": current_emps,
            "previousSessionEmployees": legacy_emps,
            "roleTemplates": self.list_role_templates(clean_ws or None),
        }

    def select_manager_session(self, conversation_id: str) -> Dict[str, Any]:
        cid = (conversation_id or "").strip()
        if not cid:
            raise ValueError("conversation_id 不能为空。")
        now = utc_now_iso()
        unhidden_ids: Optional[Set[str]] = None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM manager_sessions WHERE conversation_id = ?", (cid,)
            ).fetchone()
            if not row:
                raise ValueError(f"未找到最高管理员会话：{cid}")
            hidden_ids = self._load_hidden_ids(conn)
            if cid in hidden_ids:
                hidden_ids.discard(cid)
                conn.execute("DELETE FROM hidden_managers WHERE conversation_id = ?", (cid,))
                unhidden_ids = hidden_ids
            conn.execute("UPDATE manager_sessions SET is_active = 0 WHERE conversation_id != ?", (cid,))
            conn.execute(
                "UPDATE manager_sessions SET is_active = 1, updated_at = ? WHERE conversation_id = ?",
                (now, cid),
            )
            row = conn.execute(
                "SELECT * FROM manager_sessions WHERE conversation_id = ?", (cid,)
            ).fetchone()
            manager_obj = self._row_to_manager(row)
        if unhidden_ids is not None:
            self._write_hidden_backup_ids(unhidden_ids)
        return {"manager": manager_obj}

    def update_manager_runtime(
        self,
        conversation_id: str,
        *,
        run_state: Optional[str] = None,
        transcript_path: Optional[str] = None,
        model: Optional[str] = None,
        title: Optional[str] = None,
        workspace_path: Optional[str] = None,
        sidebar_archived: Optional[bool] = None,
        desired_archived: Optional[bool] = None,
    ) -> bool:
        cid = (conversation_id or "").strip()
        if not cid:
            return False
        now = utc_now_iso()
        arch_val = None if sidebar_archived is None else (1 if sidebar_archived else 0)
        des_val = None if desired_archived is None else (1 if desired_archived else 0)
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT 1 FROM manager_sessions WHERE conversation_id = ?", (cid,)
            ).fetchone()
            if not existing:
                return False
            conn.execute(
                """
                UPDATE manager_sessions
                SET run_state = COALESCE(NULLIF(?, ''), run_state),
                    transcript_path = COALESCE(NULLIF(?, ''), transcript_path),
                    model = COALESCE(NULLIF(?, ''), model),
                    title = COALESCE(NULLIF(?, ''), title),
                    workspace_path = COALESCE(NULLIF(?, ''), workspace_path),
                    sidebar_archived = COALESCE(?, sidebar_archived),
                    desired_archived = COALESCE(?, desired_archived),
                    updated_at = ?
                WHERE conversation_id = ?
                """,
                (
                    (run_state or "").strip(),
                    (transcript_path or "").strip(),
                    (model or "").strip(),
                    (title or "").strip(),
                    (workspace_path or "").strip(),
                    arch_val,
                    des_val,
                    now,
                    cid,
                ),
            )
            return True

    def _row_to_outbox(self, row: sqlite3.Row) -> Dict[str, Any]:
        keys = row.keys()
        raw_aa = row["auto_archive"] if "auto_archive" in keys else None
        return {
            "id": int(row["id"]),
            "channel": str(row["channel"] or "manager") if "channel" in keys else "manager",
            "action": str(row["action"]),
            "targetManagerId": row["target_manager_id"],
            "content": str(row["content"]),
            "model": str(row["model"] or ""),
            "title": str(row["title"] or ""),
            "workspacePath": str(row["workspace_path"] or "") if "workspace_path" in keys else "",
            "projectId": str(row["project_id"] or "") if "project_id" in keys else "",
            "autoArchive": None if raw_aa is None else bool(raw_aa),
            "status": str(row["status"]),
            "resolvedManagerId": row["resolved_manager_id"],
            "error": str(row["error"]),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
            "deliveredAt": row["delivered_at"],
        }

    def enqueue_boss_message(
        self,
        *,
        content: str,
        attachments: Any = None,
        model: Optional[str] = None,
        target_manager_id: Optional[str] = None,
        start_new: bool = False,
        title: str = "",
        workspace_path: str = "",
        project_id: str = "",
        auto_archive: Optional[bool] = None,
    ) -> Dict[str, Any]:
        clean_content = (content or "").strip()
        norm_atts = self._normalize_backlog_attachments(attachments)
        if not clean_content and not norm_atts:
            raise ValueError("消息内容与截图不能同时为空。")
        if not clean_content:
            clean_content = "请查看我附带的截图/图片并结合当前上下文分析处理。"
        if norm_atts:
            att_lines = ["", "附带截图/图片（可用 `read_file` 直接查看）："]
            for a in norm_atts:
                att_lines.append(f"- [{a['name']}]({a['uri'] or a['path']}) (`{a['path']}`)")
            clean_content = clean_content + "\n" + "\n".join(att_lines)
        prefs = self.get_preferences()
        if model is not None:
            clean_model = str(model).strip()
            if clean_model in LEGACY_TIER_ALIASES:
                clean_model = ""
        else:
            clean_model = str(prefs.get("defaultModel") or "").strip()
        clean_title = (title or "").strip()
        clean_ws = (workspace_path or "").strip() or str(prefs.get("defaultWorkspacePath") or "").strip()
        clean_pid = (project_id or "").strip()
        aa_val = None if auto_archive is None else (1 if auto_archive else 0)
        action = "new_session" if start_new else "send"
        now = utc_now_iso()

        with self._connect() as conn:
            target = (target_manager_id or "").strip()
            if start_new:
                target = ""
            elif not target:
                row = conn.execute(
                    "SELECT conversation_id FROM manager_sessions WHERE is_active = 1 ORDER BY updated_at DESC LIMIT 1"
                ).fetchone()
                if row:
                    target = str(row["conversation_id"])

            cur = conn.execute(
                """
                INSERT INTO boss_outbox (
                    action, target_manager_id, content, model, title,
                    workspace_path, project_id, auto_archive, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    action,
                    target or None,
                    clean_content,
                    clean_model,
                    clean_title,
                    clean_ws,
                    clean_pid,
                    aa_val,
                    now,
                    now,
                ),
            )
            conn.execute("DELETE FROM settings WHERE key = 'dispatch_queue_idle_since'")
            outbox_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM boss_outbox WHERE id = ?", (outbox_id,)).fetchone()
            return {"outboxItem": self._row_to_outbox(row)}

    def claim_next_outbox_item(self, *, stale_processing_seconds: int = 120) -> Optional[Dict[str, Any]]:
        now = utc_now_iso()
        now_dt = datetime.now(timezone.utc)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("BEGIN IMMEDIATE")
            stale_rows = conn.execute(
                "SELECT id, updated_at FROM boss_outbox WHERE status = 'processing'"
            ).fetchall()
            for srow in stale_rows:
                prev_dt = _parse_iso(str(srow["updated_at"]))
                if prev_dt and (now_dt - prev_dt).total_seconds() > stale_processing_seconds:
                    conn.execute(
                        """
                        UPDATE boss_outbox
                        SET status = 'failed',
                            error = '桥接进程在处理该消息时意外中断，请点击重试。',
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, srow["id"]),
                    )

            row = conn.execute(
                "SELECT * FROM boss_outbox WHERE status = 'pending' ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if not row:
                conn.execute("COMMIT")
                return None

            conn.execute(
                "UPDATE boss_outbox SET status = 'processing', error = '', updated_at = ? WHERE id = ?",
                (now, row["id"]),
            )
            claimed = conn.execute("SELECT * FROM boss_outbox WHERE id = ?", (row["id"],)).fetchone()
            conn.execute("COMMIT")
            return self._row_to_outbox(claimed) if claimed else None
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def complete_outbox_item(self, item_id: int, *, resolved_manager_id: str) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE boss_outbox
                SET status = 'delivered',
                    resolved_manager_id = ?,
                    error = '',
                    delivered_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (resolved_manager_id, now, now, item_id),
            )

    def fail_outbox_item(self, item_id: int, error: str) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE boss_outbox
                SET status = 'failed',
                    error = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (_truncate(error or "投递失败", 400), now, item_id),
            )

    def retry_outbox_item(self, item_id: int) -> Dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM boss_outbox WHERE id = ?", (item_id,)).fetchone()
            if not row:
                raise ValueError(f"未找到发件记录 #{item_id}")
            if str(row["status"]) == "delivered":
                return {"outboxItem": self._row_to_outbox(row)}
            conn.execute(
                "UPDATE boss_outbox SET status = 'pending', error = '', updated_at = ? WHERE id = ?",
                (now, item_id),
            )
            updated = conn.execute("SELECT * FROM boss_outbox WHERE id = ?", (item_id,)).fetchone()
            return {"outboxItem": self._row_to_outbox(updated)}

    def cancel_outbox_item(self, item_id: int) -> Dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM boss_outbox WHERE id = ?", (item_id,)).fetchone()
            if not row:
                raise ValueError(f"未找到发件记录 #{item_id}")
            if str(row["status"]) in ("pending", "failed"):
                conn.execute(
                    "UPDATE boss_outbox SET status = 'cancelled', updated_at = ? WHERE id = ?",
                    (now, item_id),
                )
            updated = conn.execute("SELECT * FROM boss_outbox WHERE id = ?", (item_id,)).fetchone()
            return {"outboxItem": self._row_to_outbox(updated)}

    def list_outbox_items(
        self,
        *,
        limit: int = 30,
        manager_conversation_id: Optional[str] = None,
        channel: str = "manager",
    ) -> List[Dict[str, Any]]:
        raw_ch = (channel or "").strip()
        low_ch = raw_ch.lower()
        if low_ch == "intake":
            clean_ch = "intake"
        elif low_ch.startswith("temp:"):
            clean_ch = raw_ch
        else:
            clean_ch = "manager"
        with self._connect() as conn:
            if manager_conversation_id:
                rows = conn.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM boss_outbox
                        WHERE status != 'cancelled'
                          AND action NOT IN ('delete_session', 'set_archived', 'restart_bridge')
                          AND COALESCE(NULLIF(channel, ''), 'manager') = ?
                          AND (
                            resolved_manager_id = ?
                            OR target_manager_id = ?
                            OR (resolved_manager_id IS NULL AND target_manager_id IS NULL)
                          )
                        ORDER BY id DESC LIMIT ?
                    ) sub ORDER BY id ASC
                    """,
                    (clean_ch, manager_conversation_id, manager_conversation_id, max(1, limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM boss_outbox
                        WHERE status != 'cancelled'
                          AND action NOT IN ('delete_session', 'set_archived', 'restart_bridge')
                          AND COALESCE(NULLIF(channel, ''), 'manager') = ?
                        ORDER BY id DESC LIMIT ?
                    ) sub ORDER BY id ASC
                    """,
                    (clean_ch, max(1, limit)),
                ).fetchall()
            return [self._row_to_outbox(r) for r in rows]

    # ---- Dedicated Backlog Intake Assistant (isolated from Chief Manager & Swarm) ----

    def get_intake_session(self) -> Optional[Dict[str, Any]]:
        raw = self.get_setting("intake_session_json")
        if not raw:
            return None
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(obj, dict) or not str(obj.get("conversationId") or "").strip():
            return None
        cid = str(obj["conversationId"]).strip()
        tpath = discover_transcript_path(cid, obj.get("transcriptPath"))
        mdl = str(obj.get("model") or "").strip()
        return {
            "conversationId": cid,
            "conversationUri": f"conversation://{cid}",
            "title": str(obj.get("title") or DEFAULT_INTAKE_TITLE),
            "workspacePath": str(obj.get("workspacePath") or ""),
            "model": "" if mdl in LEGACY_TIER_ALIASES else mdl,
            "modelLabel": get_model_label("" if mdl in LEGACY_TIER_ALIASES else mdl),
            "runState": str(obj.get("runState") or "RUN_STATE_IDLE"),
            "sidebarArchived": bool(obj.get("sidebarArchived", False)),
            "desiredArchived": bool(obj.get("desiredArchived", False)),
            "transcriptPath": str(tpath) if tpath else (str(obj.get("transcriptPath") or "") or None),
            "createdAt": str(obj.get("createdAt") or ""),
            "updatedAt": str(obj.get("updatedAt") or ""),
        }

    def save_intake_session(
        self,
        conversation_id: str,
        *,
        title: Optional[str] = None,
        workspace_path: Optional[str] = None,
        model: Optional[str] = None,
        run_state: Optional[str] = None,
        transcript_path: Optional[str] = None,
        sidebar_archived: Optional[bool] = None,
        desired_archived: Optional[bool] = None,
    ) -> Dict[str, Any]:
        cid = (conversation_id or "").strip()
        if not cid:
            raise ValueError("conversation_id 不能为空。")
        now = utc_now_iso()
        cur = self.get_intake_session()
        same = cur is not None and cur["conversationId"] == cid
        tpath = discover_transcript_path(cid, transcript_path or (cur.get("transcriptPath") if same else None))
        payload = {
            "conversationId": cid,
            "title": (title or "").strip() or (cur["title"] if same else DEFAULT_INTAKE_TITLE),
            "workspacePath": (
                workspace_path.strip()
                if isinstance(workspace_path, str) and workspace_path.strip()
                else (cur["workspacePath"] if same else "")
            ),
            "model": (
                model.strip()
                if isinstance(model, str) and model.strip()
                else (cur["model"] if same else "")
            ),
            "runState": (
                run_state.strip()
                if isinstance(run_state, str) and run_state.strip()
                else (cur["runState"] if same else "RUN_STATE_IDLE")
            ),
            "sidebarArchived": (
                bool(sidebar_archived)
                if sidebar_archived is not None
                else (bool(cur.get("sidebarArchived", False)) if same else False)
            ),
            "desiredArchived": (
                bool(desired_archived)
                if desired_archived is not None
                else (bool(cur.get("desiredArchived", False)) if same else False)
            ),
            "transcriptPath": str(tpath) if tpath else ((transcript_path or "").strip() or ""),
            "createdAt": (cur["createdAt"] if same and cur.get("createdAt") else now),
            "updatedAt": now,
        }
        self.set_setting("intake_session_json", json.dumps(payload, ensure_ascii=False))
        return self.get_intake_session() or payload

    def enqueue_set_archived(
        self,
        conversation_id: str,
        *,
        archived: bool,
    ) -> Dict[str, Any]:
        cid = (conversation_id or "").strip()
        if not cid:
            raise ValueError("conversation_id 不能为空。")
        want = bool(archived)
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO boss_outbox (
                    channel, action, target_manager_id, content, model, title, status, created_at, updated_at
                ) VALUES ('manager', 'set_archived', ?, ?, '', '', 'pending', ?, ?)
                """,
                (cid, "true" if want else "false", now, now),
            )
            outbox_id = int(cur.lastrowid)
            conn.execute(
                "UPDATE manager_sessions SET sidebar_archived = ?, desired_archived = ?, updated_at = ? WHERE conversation_id = ?",
                (1 if want else 0, 1 if want else 0, now, cid),
            )
            conn.execute(
                "UPDATE temp_consultants SET sidebar_archived = ?, auto_archive = ?, updated_at = ? WHERE conversation_id = ?",
                (1 if want else 0, 1 if want else 0, now, cid),
            )
            row = conn.execute("SELECT * FROM boss_outbox WHERE id = ?", (outbox_id,)).fetchone()
            outbox_item = self._row_to_outbox(row)
        intake_sess = self.get_intake_session()
        if intake_sess and intake_sess["conversationId"] == cid:
            self.save_intake_session(cid, sidebar_archived=want, desired_archived=want)
        return {
            "conversationId": cid,
            "archived": want,
            "outboxItem": outbox_item,
        }

    def enqueue_restart_bridge(self) -> Dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO boss_outbox (
                    channel, action, target_manager_id, content, model, title, status, created_at, updated_at
                ) VALUES ('manager', 'restart_bridge', NULL, 'restart_bridge', '', '', 'pending', ?, ?)
                """,
                (now, now),
            )
            outbox_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM boss_outbox WHERE id = ?", (outbox_id,)).fetchone()
            return {"queued": True, "outboxItem": self._row_to_outbox(row)}

    def clear_intake_session(self) -> Dict[str, Any]:
        prev = self.get_intake_session()
        self.set_setting("intake_session_json", "")
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE boss_outbox
                SET status = 'cancelled', updated_at = ?
                WHERE COALESCE(NULLIF(channel, ''), 'manager') = 'intake'
                  AND status IN ('pending', 'failed')
                """,
                (now,),
            )
        return {"cleared": True, "previousConversationId": prev["conversationId"] if prev else None}

    def enqueue_intake_message(
        self,
        *,
        content: str,
        attachments: Any = None,
        model: Optional[str] = None,
        start_new: bool = False,
        workspace_path: str = "",
    ) -> Dict[str, Any]:
        clean_content = (content or "").strip()
        norm_atts = self._normalize_backlog_attachments(attachments)
        if not clean_content and not norm_atts:
            raise ValueError("消息内容与截图不能同时为空。")
        if not clean_content:
            clean_content = "请根据我附带的截图帮我整理并记录到需求池。"
        if norm_atts:
            att_lines = ["", "附带截图/文件（可用 `read_file` 直接看图，并在创建条目时写入 `attachments`）："]
            for a in norm_atts:
                att_lines.append(f"- [{a['name']}]({a['uri'] or a['path']}) (`{a['path']}`)")
            clean_content = clean_content + "\n" + "\n".join(att_lines)

        prefs = self.get_preferences()
        if model is not None:
            clean_model = str(model).strip()
            if clean_model in LEGACY_TIER_ALIASES:
                clean_model = ""
        else:
            clean_model = str(prefs.get("intakeModel") or prefs.get("defaultModel") or "").strip()
        clean_ws = (workspace_path or "").strip() or str(prefs.get("defaultWorkspacePath") or "").strip()
        existing = None if start_new else self.get_intake_session()
        target_cid = existing["conversationId"] if existing else ""
        action = "new_session" if (start_new or not target_cid) else "send"
        now = utc_now_iso()

        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO boss_outbox (
                    channel, action, target_manager_id, content, model, title,
                    workspace_path, project_id, status, created_at, updated_at
                ) VALUES ('intake', ?, ?, ?, ?, ?, ?, '', 'pending', ?, ?)
                """,
                (
                    action,
                    target_cid or None,
                    clean_content,
                    clean_model,
                    DEFAULT_INTAKE_TITLE,
                    clean_ws,
                    now,
                    now,
                ),
            )
            outbox_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM boss_outbox WHERE id = ?", (outbox_id,)).fetchone()
            return {"outboxItem": self._row_to_outbox(row)}

    def get_intake_chat(self, *, message_limit: int = 80) -> Dict[str, Any]:
        session = self.get_intake_session()
        prefs = self.get_preferences()
        bridge = self.get_bridge_status()
        outbox = self.list_outbox_items(
            limit=30,
            manager_conversation_id=session["conversationId"] if session else None,
            channel="intake",
        )

        parsed = {
            "available": False,
            "path": None,
            "totalSteps": 0,
            "lastActivityAt": None,
            "isRunningHint": False,
            "messages": [],
            "liveActivity": [],
        }
        if session:
            tpath = discover_transcript_path(session["conversationId"], session.get("transcriptPath"))
            if tpath and tpath.is_file():
                parsed = parse_manager_chat_transcript(tpath, limit=message_limit)

        merged_messages: List[Dict[str, Any]] = []
        for m in parsed["messages"]:
            item = dict(m)
            if item.get("role") == "manager":
                item["senderLabel"] = "需求池助理"
            merged_messages.append(item)

        seen_boss_keys = [
            _normalize_text_key(m["content"])
            for m in merged_messages
            if m.get("role") == "boss"
        ]
        now_dt = datetime.now(timezone.utc)
        pending_count = 0
        for item in outbox:
            if session is None and (item.get("resolvedManagerId") or item.get("targetManagerId")):
                continue
            st = item["status"]
            if st in ("pending", "processing"):
                pending_count += 1
            norm_key = _normalize_text_key(item["content"])
            already_in = norm_key in seen_boss_keys[-6:]
            if st == "delivered":
                if already_in:
                    continue
                deliv_dt = _parse_iso(item.get("deliveredAt") or item.get("updatedAt") or "")
                if deliv_dt and (now_dt - deliv_dt).total_seconds() > 30:
                    continue
            elif st in ("pending", "processing") and already_in:
                continue
            merged_messages.append(
                {
                    "id": f"intake-outbox-{item['id']}",
                    "lineIndex": None,
                    "stepIndex": None,
                    "role": "boss",
                    "senderLabel": "维护者（你）",
                    "content": item["content"],
                    "createdAt": item["createdAt"],
                    "status": st,
                    "tools": [],
                    "model": item["model"],
                    "outboxId": item["id"],
                    "error": item["error"],
                }
            )

        is_running = False
        if session:
            if session.get("runState") == "RUN_STATE_RUNNING":
                is_running = True
            elif parsed.get("isRunningHint") and session.get("runState") != "RUN_STATE_IDLE":
                is_running = True
        if pending_count > 0:
            is_running = True

        eff_model = str(prefs.get("intakeModel") or prefs.get("defaultModel") or "").strip()
        return {
            "generatedAt": utc_now_iso(),
            "session": session,
            "bridge": bridge,
            "preferences": prefs,
            "intakeModel": prefs.get("intakeModel") or "",
            "intakeModelLabel": prefs.get("intakeModelLabel") or "跟随全局默认模型",
            "effectiveModel": eff_model,
            "effectiveModelLabel": get_model_label(eff_model),
            "isRunning": is_running,
            "pendingCount": pending_count,
            "messages": merged_messages[-max(1, message_limit) :],
            "liveActivity": parsed.get("liveActivity") or [],
            "outbox": outbox,
        }

    # ---- Temporary Consultants (ad-hoc read-only topic advisors, hire -> discuss -> distill -> dismiss) ----

    def _row_to_temp_consultant(self, row: sqlite3.Row) -> Dict[str, Any]:
        keys = row.keys()
        tid = str(row["id"])
        cid = str(row["conversation_id"] or "")
        pid = str(row["persona_id"] or "architect").strip().lower()
        persona = TEMP_CONSULTANT_PERSONAS.get(pid, TEMP_CONSULTANT_PERSONAS["architect"])
        tpath = discover_transcript_path(cid, row["transcript_path"]) if cid else None
        mdl = str(row["model"] or "").strip()
        if mdl in LEGACY_TIER_ALIASES:
            mdl = ""
        ws = str(row["workspace_path"] or "")
        proj = str(row["project_name"] or "") or (Path(ws).name if ws else "")
        return {
            "id": tid,
            "channelKey": f"TEMP:{tid}",
            "conversationId": cid,
            "conversationUri": f"conversation://{cid}" if cid else "",
            "title": str(row["title"]),
            "personaId": persona["id"],
            "personaLabel": persona["label"],
            "shortCode": persona["shortCode"],
            "avatarColor": persona["color"],
            "workspacePath": ws,
            "projectName": proj,
            "model": mdl,
            "modelLabel": get_model_label(mdl),
            "handoverId": str(row["handover_id"] or ""),
            "backlogItemId": str(row["backlog_item_id"] or "") if "backlog_item_id" in keys else "",
            "referenceRole": str(row["reference_role"] or "") if "reference_role" in keys else "",
            "spawnedBy": str(row["spawned_by"] or "") if "spawned_by" in keys else "",
            "previewDir": str(self.resolve_preview_dir(tid, create=False)),
            "autoArchive": bool(row["auto_archive"]),
            "sidebarArchived": bool(row["sidebar_archived"]),
            "runState": str(row["run_state"] or "RUN_STATE_IDLE"),
            "transcriptPath": str(tpath) if tpath else (str(row["transcript_path"] or "") or None),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    def list_temp_consultants(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM temp_consultants ORDER BY updated_at DESC, id DESC"
            ).fetchall()
            return [self._row_to_temp_consultant(r) for r in rows]

    def get_temp_consultant(self, temp_id: str) -> Dict[str, Any]:
        clean = (temp_id or "").strip()
        if clean.upper().startswith("TEMP:"):
            clean = clean[5:]
        if not clean:
            raise ValueError("临时顾问编号不能为空。")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM temp_consultants WHERE UPPER(id) = UPPER(?) OR conversation_id = ?",
                (clean, clean),
            ).fetchone()
            if not row:
                raise ValueError(f"未找到临时顾问：{clean}")
            return self._row_to_temp_consultant(row)

    def create_temp_consultant(
        self,
        *,
        title: str,
        persona_id: str = "architect",
        workspace_path: str = "",
        project_name: str = "",
        model: Optional[str] = None,
        handover_id: str = "",
        backlog_item_id: str = "",
        reference_role: str = "",
        spawned_by: str = "",
        auto_archive: bool = True,
        initial_message: str = "",
        attachments: Any = None,
    ) -> Dict[str, Any]:
        pid = (persona_id or "architect").strip().lower()
        if pid not in TEMP_CONSULTANT_PERSONAS:
            pid = "architect"
        persona = TEMP_CONSULTANT_PERSONAS[pid]
        clean_bl = (backlog_item_id or "").strip().upper()
        linked_bl: Optional[Dict[str, Any]] = None
        if clean_bl:
            linked_bl = self.get_backlog_item(clean_bl)
            clean_bl = str(linked_bl["id"])
        clean_title = (title or "").strip() or (
            f"评审 {linked_bl['id']} · {linked_bl['title'][:28]}" if linked_bl else f"{persona['label']}专题讨论"
        )
        prefs = self.get_preferences()
        clean_ws = (
            (workspace_path or "").strip()
            or (str(linked_bl.get("workspacePath") or "").strip() if linked_bl else "")
            or str(prefs.get("defaultWorkspacePath") or "").strip()
        )
        clean_proj = (
            (project_name or "").strip()
            or (str(linked_bl.get("projectName") or "").strip() if linked_bl else "")
            or (Path(clean_ws).name if clean_ws else "")
        )
        if model is not None:
            clean_model = str(model).strip()
            if clean_model in LEGACY_TIER_ALIASES:
                clean_model = ""
        else:
            clean_model = str(prefs.get("defaultModel") or "").strip()
        clean_ho = (handover_id or "").strip()
        if clean_ho:
            # Verify handover exists if explicitly specified
            self.get_handover(clean_ho)
        clean_ref = (reference_role or "").strip()[:80]
        clean_spawned_by = (spawned_by or "").strip().upper()[:32]
        now = utc_now_iso()
        with self._connect() as conn:
            tid = self._next_code(conn, "temp_consultants", "TMP", 3)
            conn.execute(
                """
                INSERT INTO temp_consultants (
                    id, conversation_id, title, persona_id, workspace_path, project_name,
                    model, handover_id, backlog_item_id, reference_role, spawned_by,
                    auto_archive, sidebar_archived, run_state, transcript_path, created_at, updated_at
                ) VALUES (?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'RUN_STATE_IDLE', NULL, ?, ?)
                """,
                (
                    tid,
                    clean_title,
                    pid,
                    clean_ws,
                    clean_proj,
                    clean_model,
                    clean_ho,
                    clean_bl,
                    clean_ref,
                    clean_spawned_by,
                    1 if auto_archive else 0,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM temp_consultants WHERE id = ?", (tid,)).fetchone()
            consultant = self._row_to_temp_consultant(row)

        self.resolve_preview_dir(tid, create=True)
        outbox_item = None
        if (initial_message or "").strip() or attachments:
            enq = self.enqueue_temp_message(
                tid,
                content=initial_message,
                attachments=attachments,
                model=clean_model,
            )
            outbox_item = enq["outboxItem"]
            consultant = self.get_temp_consultant(tid)

        return {"consultant": consultant, "outboxItem": outbox_item}

    def update_temp_consultant_runtime(
        self,
        temp_id: str,
        *,
        conversation_id: Optional[str] = None,
        run_state: Optional[str] = None,
        transcript_path: Optional[str] = None,
        sidebar_archived: Optional[bool] = None,
        model: Optional[str] = None,
    ) -> bool:
        clean = (temp_id or "").strip()
        if clean.upper().startswith("TEMP:"):
            clean = clean[5:]
        if not clean:
            return False
        now = utc_now_iso()
        arch_val = None if sidebar_archived is None else (1 if sidebar_archived else 0)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM temp_consultants WHERE UPPER(id) = UPPER(?) OR conversation_id = ?",
                (clean, clean),
            ).fetchone()
            if not row:
                return False
            real_id = str(row["id"])
            conn.execute(
                """
                UPDATE temp_consultants
                SET conversation_id = COALESCE(NULLIF(?, ''), conversation_id),
                    run_state = COALESCE(NULLIF(?, ''), run_state),
                    transcript_path = COALESCE(NULLIF(?, ''), transcript_path),
                    sidebar_archived = COALESCE(?, sidebar_archived),
                    model = COALESCE(NULLIF(?, ''), model),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    (conversation_id or "").strip(),
                    (run_state or "").strip(),
                    (transcript_path or "").strip(),
                    arch_val,
                    (model or "").strip(),
                    now,
                    real_id,
                ),
            )
            return True

    def enqueue_temp_message(
        self,
        temp_id: str,
        *,
        content: str,
        attachments: Any = None,
        model: Optional[str] = None,
    ) -> Dict[str, Any]:
        tc = self.get_temp_consultant(temp_id)
        real_id = tc["id"]
        clean_content = (content or "").strip()
        norm_atts = self._normalize_backlog_attachments(attachments)
        if not clean_content and not norm_atts:
            raise ValueError("消息内容与截图不能同时为空。")
        if not clean_content:
            clean_content = "请结合我附带的截图继续讨论并给出分析建议。"
        if norm_atts:
            att_lines = ["", "附带截图/文件（可用 `read_file` 直接看图，沉淀到需求池时一并写入 `attachments`）："]
            for a in norm_atts:
                att_lines.append(f"- [{a['name']}]({a['uri'] or a['path']}) (`{a['path']}`)")
            clean_content = clean_content + "\n" + "\n".join(att_lines)

        if model is not None:
            clean_model = str(model).strip()
            if clean_model in LEGACY_TIER_ALIASES:
                clean_model = ""
        else:
            clean_model = tc["model"]

        cid = tc["conversationId"]
        action = "send" if cid else "new_session"
        now = utc_now_iso()
        channel = f"temp:{real_id}"
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO boss_outbox (
                    channel, action, target_manager_id, content, model, title,
                    workspace_path, project_id, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, '', 'pending', ?, ?)
                """,
                (
                    channel,
                    action,
                    cid or None,
                    clean_content,
                    clean_model,
                    f"临时顾问 · {tc['title']}",
                    tc["workspacePath"],
                    now,
                    now,
                ),
            )
            outbox_id = int(cur.lastrowid)
            conn.execute(
                "UPDATE temp_consultants SET updated_at = ? WHERE id = ?",
                (now, real_id),
            )
            row = conn.execute("SELECT * FROM boss_outbox WHERE id = ?", (outbox_id,)).fetchone()
            return {"consultant": tc, "outboxItem": self._row_to_outbox(row)}

    def distill_temp_to_backlog(
        self,
        temp_id: str,
        *,
        group_name: str = "",
        item_type: str = "feature",
        target_item_id: str = "",
        extra_note: str = "",
    ) -> Dict[str, Any]:
        tc = self.get_temp_consultant(temp_id)
        clean_type = "bug" if (item_type or "").strip().lower() == "bug" else "feature"
        clean_grp = (group_name or "").strip()
        clean_target = (target_item_id or "").strip().upper()
        extra_clause = f"\n- **补充要求**：{extra_note.strip()}" if (extra_note or "").strip() else ""

        if clean_target:
            target_item = self.get_backlog_item(clean_target)
            real_target_id = target_item["id"]
            grp_clause = f"；同时将其归入分组「{clean_grp}」" if clean_grp else ""
            prompt = (
                f"本轮专题讨论已基本达成一致，请帮我**原地更新**需求池中已有条目 `{real_target_id}`《{target_item['title']}》：\n"
                f"- 先调用 `get_backlog_item(item_id=\"{real_target_id}\")` 核对当前最新内容，再直接调用 `update_backlog_item(item_id=\"{real_target_id}\", ...)` 原地修订（不要重复创建新需求单）{grp_clause}；\n"
                "- 将我们刚才敲定的方案要点、边界约束、涉及的相关文件路径，以及本轮产出的隔离 HTML 预览文件绝对路径或截图附件一并合并写入正文与 `attachments`（如有建议落地岗位也请在备注写明）；\n"
                f"- 严禁修改任何仓库代码或拉起蜂群；更新完成后简洁列出 `{real_target_id}` 的关键变更摘要，方便我确认后辞退本临时会话。{extra_clause}"
            )
        else:
            grp_clause = f"，归入需求分组「{clean_grp}」" if clean_grp else "（按主题合理归入已有或新建分组）"
            proj_clause = f"、项目 `{tc['projectName']}`（`{tc['workspacePath']}`）" if tc["workspacePath"] else ""
            prompt = (
                "本轮专题讨论已基本达成一致，请帮我把我们刚才敲定的最终方案浓缩沉淀进跨项目需求池：\n"
                f"- 直接调用 `create_backlog_item`（默认 `item_type=\"{clean_type}\"`{grp_clause}{proj_clause}；"
                "若结论包含多个独立子需求或 Bug，可拆分为多条分别落单；若本轮其实是在修订已有条目，也可改用 `update_backlog_item` 原地更新）；\n"
                "- 在需求单正文中写清楚：核心目标、已敲定方案要点、关键约束/边界及涉及的相关文件路径（若讨论中附带了截图或产出了隔离 HTML 预览文件路径，请一并写入正文与 `attachments`）；\n"
                f"- 严禁修改任何仓库代码或拉起蜂群；落盘完成后只简洁列出生成或更新的 `REQ-xxx` / `BUG-xxx` 编号与标题，方便我确认后辞退本临时会话。{extra_clause}"
            )
        return self.enqueue_temp_message(tc["id"], content=prompt)

    def dismiss_temp_consultant(
        self,
        temp_id: str,
        *,
        delete_remote: bool = True,
    ) -> Dict[str, Any]:
        tc = self.get_temp_consultant(temp_id)
        real_id = tc["id"]
        cid = tc["conversationId"]
        channel = f"temp:{real_id}"
        now = utc_now_iso()
        delete_outbox_id: Optional[int] = None
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE boss_outbox
                SET status = 'cancelled', error = '临时顾问已辞退', updated_at = ?
                WHERE channel = ? AND status IN ('pending', 'processing', 'failed')
                """,
                (now, channel),
            )
            conn.execute("DELETE FROM temp_consultants WHERE id = ?", (real_id,))
            if delete_remote and cid:
                cur = conn.execute(
                    """
                    INSERT INTO boss_outbox (
                        channel, action, target_manager_id, content, model, title, status, created_at, updated_at
                    ) VALUES ('manager', 'delete_session', ?, 'delete_session', '', '', 'pending', ?, ?)
                    """,
                    (cid, now, now),
                )
                delete_outbox_id = int(cur.lastrowid)
        return {
            "dismissedId": real_id,
            "conversationId": cid or None,
            "deleteQueued": bool(delete_remote and delete_outbox_id is not None),
            "deleteOutboxId": delete_outbox_id,
        }

    def get_temp_chat(
        self,
        temp_id: str,
        *,
        message_limit: int = 120,
        transcript_limit: int = 40,
    ) -> Dict[str, Any]:
        tc = self.get_temp_consultant(temp_id)
        real_id = tc["id"]
        cid = tc["conversationId"]
        bridge = self.get_bridge_status()
        outbox = self.list_outbox_items(limit=30, channel=f"temp:{real_id}")

        parsed = {
            "available": False,
            "path": None,
            "totalSteps": 0,
            "lastActivityAt": None,
            "isRunningHint": False,
            "messages": [],
            "liveActivity": [],
        }
        transcript: Dict[str, Any] = {
            "available": False,
            "path": None,
            "totalSteps": 0,
            "events": [],
            "touchedFiles": [],
            "recentCommands": [],
            "steps": [],
            "currentFocus": "",
        }
        if cid:
            tpath = discover_transcript_path(cid, tc.get("transcriptPath"))
            if tpath and tpath.is_file():
                parsed = parse_manager_chat_transcript(tpath, limit=message_limit)
                transcript = parse_transcript_activity(tpath, limit=transcript_limit)

        merged_messages: List[Dict[str, Any]] = []
        for m in parsed["messages"]:
            item = dict(m)
            if item.get("role") == "manager":
                item["senderLabel"] = f"{tc['personaLabel']} · {tc['title']}"
            merged_messages.append(item)

        seen_boss_keys = [
            _normalize_text_key(m["content"])
            for m in merged_messages
            if m.get("role") == "boss"
        ]
        now_dt = datetime.now(timezone.utc)
        pending_count = 0
        for item in outbox:
            st = item["status"]
            if st in ("pending", "processing"):
                pending_count += 1
            norm_key = _normalize_text_key(item["content"])
            already_in = norm_key in seen_boss_keys[-6:]
            if st == "delivered":
                if already_in:
                    continue
                deliv_dt = _parse_iso(item.get("deliveredAt") or item.get("updatedAt") or "")
                if deliv_dt and (now_dt - deliv_dt).total_seconds() > 30:
                    continue
            elif st in ("pending", "processing") and already_in:
                continue
            merged_messages.append(
                {
                    "id": f"temp-outbox-{item['id']}",
                    "lineIndex": None,
                    "stepIndex": None,
                    "role": "boss",
                    "senderLabel": "维护者（你）",
                    "content": item["content"],
                    "createdAt": item["createdAt"],
                    "status": st,
                    "tools": [],
                    "model": item["model"],
                    "outboxId": item["id"],
                    "error": item["error"],
                }
            )

        is_running = False
        if tc.get("runState") == "RUN_STATE_RUNNING":
            is_running = True
        elif parsed.get("isRunningHint") and tc.get("runState") != "RUN_STATE_IDLE":
            is_running = True
        if pending_count > 0:
            is_running = True

        return {
            "generatedAt": utc_now_iso(),
            "consultant": tc,
            "bridge": bridge,
            "isRunning": is_running,
            "pendingCount": pending_count,
            "messages": merged_messages[-max(1, message_limit) :],
            "liveActivity": parsed.get("liveActivity") or [],
            "transcript": transcript,
            "outbox": outbox,
        }

    # ---- Hidden managers (anti-resurrection cleanup) ----

    def _read_hidden_backup_ids(self) -> Set[str]:
        raw = self._read_json_file(self.hidden_backup_path)
        items = raw.get("hiddenConversationIds") if isinstance(raw, dict) else raw
        if isinstance(items, list):
            return {str(x).strip() for x in items if isinstance(x, str) and x.strip()}
        return set()

    def _write_hidden_backup_ids(self, hidden_ids: Set[str]) -> None:
        self._write_json_atomic(
            self.hidden_backup_path,
            {"updatedAt": utc_now_iso(), "hiddenConversationIds": sorted(hidden_ids)},
        )

    def _load_hidden_ids(self, conn: sqlite3.Connection) -> Set[str]:
        rows = conn.execute("SELECT conversation_id FROM hidden_managers").fetchall()
        db_ids = {str(r["conversation_id"]).strip() for r in rows if r["conversation_id"]}
        file_ids = self._read_hidden_backup_ids()
        missing_in_db = file_ids - db_ids
        if missing_in_db:
            now = utc_now_iso()
            for cid in missing_in_db:
                conn.execute(
                    "INSERT OR IGNORE INTO hidden_managers (conversation_id, hidden_at) VALUES (?, ?)",
                    (cid, now),
                )
        return db_ids | file_ids

    def is_manager_hidden(self, conversation_id: str) -> bool:
        cid = (conversation_id or "").strip()
        if not cid:
            return False
        with self._connect() as conn:
            return cid in self._load_hidden_ids(conn)

    def get_hidden_manager_count(self) -> int:
        with self._connect() as conn:
            return len(self._load_hidden_ids(conn))

    def remove_manager_session(
        self,
        conversation_id: str,
        *,
        delete_remote: bool = False,
    ) -> Dict[str, Any]:
        cid = (conversation_id or "").strip()
        if not cid:
            raise ValueError("conversation_id 不能为空。")
        now = utc_now_iso()
        delete_outbox_id: Optional[int] = None

        with self._connect() as conn:
            hidden_ids = self._load_hidden_ids(conn)
            hidden_ids.add(cid)
            conn.execute(
                "INSERT OR REPLACE INTO hidden_managers (conversation_id, hidden_at) VALUES (?, ?)",
                (cid, now),
            )
            conn.execute(
                """
                UPDATE boss_outbox
                SET status = 'cancelled', error = '目标总控会话已被移除', updated_at = ?
                WHERE status IN ('pending', 'processing')
                  AND action != 'delete_session'
                  AND (target_manager_id = ? OR resolved_manager_id = ?)
                """,
                (now, cid, cid),
            )
            row = conn.execute(
                "SELECT is_active FROM manager_sessions WHERE conversation_id = ?", (cid,)
            ).fetchone()
            was_active = bool(row and row["is_active"])
            conn.execute("DELETE FROM manager_sessions WHERE conversation_id = ?", (cid,))

            if was_active:
                next_row = conn.execute(
                    "SELECT conversation_id FROM manager_sessions ORDER BY updated_at DESC LIMIT 1"
                ).fetchone()
                if next_row:
                    conn.execute(
                        "UPDATE manager_sessions SET is_active = 1 WHERE conversation_id = ?",
                        (next_row["conversation_id"],),
                    )

            if delete_remote:
                cur = conn.execute(
                    """
                    INSERT INTO boss_outbox (
                        action, target_manager_id, content, model, title, status, created_at, updated_at
                    ) VALUES ('delete_session', ?, 'delete_session', '', '', 'pending', ?, ?)
                    """,
                    (cid, now, now),
                )
                delete_outbox_id = int(cur.lastrowid)

            active_row = conn.execute(
                "SELECT conversation_id FROM manager_sessions WHERE is_active = 1 ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            next_active = str(active_row["conversation_id"]) if active_row else None

        self._write_hidden_backup_ids(hidden_ids)
        return {
            "removedConversationId": cid,
            "deleteQueued": bool(delete_remote and delete_outbox_id is not None),
            "deleteOutboxId": delete_outbox_id,
            "activeManagerId": next_active,
            "hiddenCount": len(hidden_ids),
        }

    def clear_inactive_manager_sessions(self) -> Dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            hidden_ids = self._load_hidden_ids(conn)
            rows = conn.execute(
                "SELECT conversation_id FROM manager_sessions WHERE is_active = 0"
            ).fetchall()
            removed = [str(r["conversation_id"]).strip() for r in rows if r["conversation_id"]]
            for cid in removed:
                hidden_ids.add(cid)
                conn.execute(
                    "INSERT OR REPLACE INTO hidden_managers (conversation_id, hidden_at) VALUES (?, ?)",
                    (cid, now),
                )
            if removed:
                conn.execute("DELETE FROM manager_sessions WHERE is_active = 0")
        if removed:
            self._write_hidden_backup_ids(hidden_ids)
        return {
            "removedIds": removed,
            "removedCount": len(removed),
            "hiddenCount": len(hidden_ids),
        }

    def restore_hidden_manager_sessions(self) -> Dict[str, Any]:
        with self._connect() as conn:
            prev_hidden = self._load_hidden_ids(conn)
            conn.execute("DELETE FROM hidden_managers")
        self._write_hidden_backup_ids(set())
        restored = self.reconcile_brain_manager_sessions(force=True)
        return {
            "clearedHiddenCount": len(prev_hidden),
            "restoredCount": restored,
            "hiddenCount": 0,
        }

    def sync_discovered_manager(
        self,
        *,
        conversation_id: str,
        title: Optional[str] = None,
        workspace_path: str = "",
        model: Optional[str] = None,
        source: str = "bridge",
        run_state: Optional[str] = None,
        transcript_path: Optional[str] = None,
        created_at: Optional[str] = None,
        updated_at: Optional[str] = None,
        activate_if_none: bool = True,
    ) -> bool:
        cid = (conversation_id or "").strip()
        if not cid:
            return False
        now = utc_now_iso()
        clean_title = (title or "").strip() or DEFAULT_MANAGER_TITLE
        clean_model = (model or "").strip()
        if clean_model in LEGACY_TIER_ALIASES:
            clean_model = ""
        clean_source = (source or "").strip() or "bridge"
        clean_run = (run_state or "").strip() or "RUN_STATE_IDLE"
        tpath = discover_transcript_path(cid, transcript_path)
        tpath_str = str(tpath) if tpath else ((transcript_path or "").strip() or None)
        c_at = (created_at or "").strip() or now
        u_at = (updated_at or "").strip() or c_at

        with self._connect() as conn:
            if cid in self._load_hidden_ids(conn):
                return False
            existing = conn.execute(
                "SELECT * FROM manager_sessions WHERE conversation_id = ?", (cid,)
            ).fetchone()
            if existing:
                old_updated = str(existing["updated_at"] or "")
                next_updated = u_at if u_at > old_updated else old_updated
                old_title = str(existing["title"] or "")
                next_title = (
                    clean_title
                    if (title and title.strip() and (not old_title or old_title == DEFAULT_MANAGER_TITLE))
                    else old_title
                )
                conn.execute(
                    """
                    UPDATE manager_sessions
                    SET title = ?,
                        workspace_path = COALESCE(NULLIF(?, ''), workspace_path),
                        model = COALESCE(NULLIF(?, ''), model),
                        run_state = COALESCE(NULLIF(?, ''), run_state),
                        transcript_path = COALESCE(NULLIF(?, ''), transcript_path),
                        updated_at = ?
                    WHERE conversation_id = ?
                    """,
                    (
                        next_title,
                        (workspace_path or "").strip(),
                        clean_model,
                        (run_state or "").strip(),
                        tpath_str or "",
                        next_updated,
                        cid,
                    ),
                )
                return False

            has_active = conn.execute(
                "SELECT 1 FROM manager_sessions WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            make_active = 1 if (activate_if_none and not has_active) else 0
            conn.execute(
                """
                INSERT INTO manager_sessions (
                    conversation_id, title, workspace_path, model, transcript_path,
                    run_state, source, is_active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    clean_title,
                    (workspace_path or "").strip(),
                    clean_model,
                    tpath_str,
                    clean_run,
                    clean_source,
                    make_active,
                    c_at,
                    u_at,
                ),
            )
            return True

    def reconcile_brain_manager_sessions(
        self,
        *,
        force: bool = False,
        brain_root: Optional[Path] = None,
    ) -> int:
        now_mono = time.monotonic()
        with self._connect() as conn:
            cnt_row = conn.execute("SELECT COUNT(*) AS cnt FROM manager_sessions").fetchone()
            is_empty = int(cnt_row["cnt"]) == 0 if cnt_row else True

        if (
            not force
            and not is_empty
            and self._last_brain_scan_mono is not None
            and (now_mono - self._last_brain_scan_mono) < BRAIN_SCAN_TTL_SECONDS
        ):
            return 0
        self._last_brain_scan_mono = now_mono

        effective_root = brain_root if brain_root is not None else self.brain_root
        found = discover_brain_manager_sessions(effective_root)
        if not found:
            return 0

        added = 0
        for item in found:
            inserted = self.sync_discovered_manager(
                conversation_id=item["conversationId"],
                title=item["title"],
                model=item["model"],
                source=item["source"],
                transcript_path=item["transcriptPath"],
                created_at=item["createdAt"],
                updated_at=item["updatedAt"],
                activate_if_none=True,
            )
            if inserted:
                added += 1
        return added

    def get_manager_chat(
        self,
        *,
        manager_conversation_id: Optional[str] = None,
        message_limit: int = 120,
        transcript_limit: int = 40,
    ) -> Dict[str, Any]:
        if self.auto_discover_brain:
            self.reconcile_brain_manager_sessions(force=False)
        with self._connect() as conn:
            mgr_rows = conn.execute(
                "SELECT * FROM manager_sessions ORDER BY is_active DESC, updated_at DESC"
            ).fetchall()
            managers = [self._row_to_manager(r) for r in mgr_rows]

            target_cid = (manager_conversation_id or "").strip()
            active_mgr_obj: Optional[Dict[str, Any]] = None
            if target_cid:
                active_mgr_obj = next((m for m in managers if m["conversationId"] == target_cid), None)
            if active_mgr_obj is None and managers:
                active_mgr_obj = managers[0]

        prefs = self.get_preferences()
        bridge = self.get_bridge_status()
        outbox = self.list_outbox_items(
            limit=30,
            manager_conversation_id=active_mgr_obj["conversationId"] if active_mgr_obj else None,
        )

        parsed = {
            "available": False,
            "path": None,
            "totalSteps": 0,
            "lastActivityAt": None,
            "isRunningHint": False,
            "messages": [],
            "liveActivity": [],
        }
        transcript_activity = {
            "available": False,
            "path": None,
            "totalSteps": 0,
            "lastActivityAt": None,
            "isRunningHint": False,
            "events": [],
        }
        if active_mgr_obj:
            tpath = discover_transcript_path(
                active_mgr_obj["conversationId"],
                active_mgr_obj.get("transcriptPath"),
            )
            if tpath and tpath.is_file():
                parsed = parse_manager_chat_transcript(tpath, limit=message_limit)
                transcript_activity = parse_transcript_activity(tpath, limit=transcript_limit)

        merged_messages: List[Dict[str, Any]] = list(parsed["messages"])
        seen_boss_keys = [
            _normalize_text_key(m["content"])
            for m in merged_messages
            if m.get("role") == "boss"
        ]

        now_dt = datetime.now(timezone.utc)
        pending_count = 0
        for item in outbox:
            st = item["status"]
            if st in ("pending", "processing"):
                pending_count += 1
            norm_key = _normalize_text_key(item["content"])
            already_in_transcript = norm_key in seen_boss_keys[-6:]
            if st == "delivered":
                if already_in_transcript:
                    continue
                deliv_dt = _parse_iso(item.get("deliveredAt") or item.get("updatedAt") or "")
                if deliv_dt and (now_dt - deliv_dt).total_seconds() > 30:
                    continue
            elif st in ("pending", "processing") and already_in_transcript:
                continue

            merged_messages.append(
                {
                    "id": f"outbox-{item['id']}",
                    "lineIndex": None,
                    "stepIndex": None,
                    "role": "boss",
                    "senderLabel": "维护者（你）",
                    "content": item["content"],
                    "createdAt": item["createdAt"],
                    "status": st,
                    "tools": [],
                    "model": item["model"],
                    "outboxId": item["id"],
                    "error": item["error"],
                }
            )

        mgr_bg_tasks = transcript_activity.get("activeBackgroundTasks") or []
        is_running = False
        if active_mgr_obj:
            if active_mgr_obj.get("runState") == "RUN_STATE_RUNNING":
                is_running = True
            elif mgr_bg_tasks:
                is_running = True
            elif parsed.get("isRunningHint") and active_mgr_obj.get("runState") != "RUN_STATE_IDLE":
                is_running = True
        if pending_count > 0:
            is_running = True

        waiting_permission: Optional[Dict[str, Any]] = None
        if active_mgr_obj and is_running:
            pb = transcript_activity.get("pendingToolBatch")
            if isinstance(pb, dict) and pb.get("likelyWaitingPermission"):
                waiting_permission = {
                    "targetLabel": "最高管理员",
                    "conversationId": active_mgr_obj["conversationId"],
                    "conversationUri": active_mgr_obj["conversationUri"],
                    "tools": pb.get("tools") or [],
                    "waitSeconds": pb.get("waitSeconds") or 0,
                    "since": pb.get("since"),
                }

        swarm_summary = {
            "active": False,
            "defaultEnabled": SWARM_DEFAULT_ENABLED,
            "title": "",
            "memberCount": 0,
            "helperCount": 0,
            "workingCount": 0,
            "idleCount": 0,
            "activeCloneCount": 0,
            "workingCloneCount": 0,
            "reclaimedCloneCount": 0,
            "coordinatorWakeMode": "",
            "coordinatorWaiting": False,
            "postCount": 0,
        }
        worker_waiting_permissions: List[Dict[str, Any]] = []
        if active_mgr_obj:
            sw = parse_swarm_state(
                active_mgr_obj["conversationId"],
                transcript_path=active_mgr_obj.get("transcriptPath"),
                board_limit=20,
                fallback_model=active_mgr_obj.get("model") or prefs["defaultModel"],
            )
            swarm_summary = {
                "active": sw["active"],
                "defaultEnabled": sw["defaultEnabled"],
                "title": sw["title"],
                "memberCount": sw["memberCount"],
                "helperCount": sw["helperCount"],
                "workingCount": sw["workingCount"],
                "idleCount": sw["idleCount"],
                "activeCloneCount": sw["activeCloneCount"],
                "workingCloneCount": sw["workingCloneCount"],
                "reclaimedCloneCount": sw["reclaimedCloneCount"],
                "coordinatorWakeMode": sw["coordinatorWakeMode"],
                "coordinatorWaiting": sw["coordinatorWaiting"],
                "postCount": sw["postCount"],
            }
            for sm in sw["members"]:
                wp = sm.get("waitingPermission")
                if isinstance(wp, dict) and wp.get("likelyWaitingPermission") and sm.get("conversationId"):
                    worker_waiting_permissions.append(
                        {
                            "targetLabel": f"员工 @{sm['swarmName']}",
                            "conversationId": sm["conversationId"],
                            "conversationUri": f"conversation://{sm['conversationId']}",
                            "tools": wp.get("tools") or [],
                            "waitSeconds": wp.get("waitSeconds") or 0,
                            "since": wp.get("since"),
                        }
                    )

        live_acts = parsed.get("liveActivity") or []
        latest_live_tools = {
            str(tc.get("name") or "").strip()
            for act_item in live_acts[-2:]
            for tc in (act_item.get("tools") or [])
            if isinstance(tc, dict) and tc.get("name")
        }
        polling_only_tools = bool(latest_live_tools) and latest_live_tools.issubset(
            {"swarm_wait", "read_board", "swarm", "update_focus", "update_steps"}
        )
        workers_working = int(swarm_summary.get("workingCount") or 0) + int(swarm_summary.get("workingCloneCount") or 0)
        coord_waiting = bool(swarm_summary.get("coordinatorWaiting"))

        if pending_count > 0:
            manager_phase = "thinking"
        elif workers_working > 0 and (coord_waiting or not is_running or polling_only_tools):
            manager_phase = "waiting_workers"
        elif is_running:
            manager_phase = "thinking"
        else:
            manager_phase = "idle"

        return {
            "generatedAt": utc_now_iso(),
            "manager": active_mgr_obj,
            "managers": managers,
            "hiddenManagerCount": self.get_hidden_manager_count(),
            "bridge": bridge,
            "swarm": swarm_summary,
            "preferences": prefs,
            "defaultModel": prefs["defaultModel"],
            "defaultModelLabel": prefs["defaultModelLabel"],
            "enforceUniformModel": prefs["enforceUniformModel"],
            "modelLocked": False,
            "isRunning": is_running,
            "managerPhase": manager_phase,
            "activeBackgroundTasks": mgr_bg_tasks,
            "waitingPermission": waiting_permission,
            "workerWaitingPermissions": worker_waiting_permissions,
            "pendingCount": pending_count,
            "messages": merged_messages[-max(1, message_limit) :],
            "liveActivity": live_acts,
            "transcript": transcript_activity,
            "outbox": outbox,
        }

    # ---- Employees, tasks, messages & hooks ----

    def _row_to_employee(
        self,
        row: sqlite3.Row,
        active_manager_id: Optional[str],
        msg_counts: Optional[Dict[str, int]] = None,
        last_msg_map: Optional[Dict[str, Dict[str, Any]]] = None,
        task_map: Optional[Dict[str, Dict[str, Any]]] = None,
        role_map: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        emp_id = str(row["id"])
        cid = str(row["conversation_id"])
        mgr_cid = str(row["manager_conversation_id"])
        role_id = str(row["role_id"])
        tpl = (role_map or ROLE_TEMPLATE_MAP).get(role_id)
        tpath = discover_transcript_path(cid, row["transcript_path"])
        current_task_id = row["current_task_id"]
        current_task = task_map.get(current_task_id) if (task_map and current_task_id) else None
        last_msg = last_msg_map.get(emp_id) if last_msg_map else None

        return {
            "id": emp_id,
            "conversationId": cid,
            "conversationUri": f"conversation://{cid}",
            "managerConversationId": mgr_cid,
            "isCurrentManager": bool(active_manager_id and mgr_cid == active_manager_id),
            "name": str(row["name"]),
            "roleId": role_id,
            "roleTitle": str(row["role_title"]),
            "department": str(row["department"]),
            "shortCode": tpl["short_code"] if tpl else (str(row["name"])[:2] or "EM"),
            "workspaceMode": str(row["workspace_mode"]),
            "responsibilities": str(row["responsibilities"]),
            "status": str(row["status"]),
            "currentTaskId": current_task_id,
            "currentTaskTitle": current_task["title"] if current_task else "",
            "currentTaskStatus": current_task["status"] if current_task else "",
            "avatarColor": str(row["avatar_color"]),
            "transcriptAvailable": bool(tpath and tpath.is_file()),
            "transcriptPath": str(tpath) if tpath else None,
            "messageCount": (msg_counts or {}).get(emp_id, 0),
            "lastMessagePreview": _truncate(last_msg["content"], 84) if last_msg else "",
            "lastMessageDirection": last_msg["direction"] if last_msg else "",
            "lastMessageAt": last_msg["createdAt"] if last_msg else str(row["updated_at"]),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    def _row_to_task(self, row: sqlite3.Row, emp_names: Optional[Dict[str, Dict[str, str]]] = None) -> Dict[str, Any]:
        emp_id = str(row["employee_id"])
        emp_info = (emp_names or {}).get(emp_id, {})
        return {
            "id": str(row["id"]),
            "managerConversationId": str(row["manager_conversation_id"]),
            "employeeId": emp_id,
            "employeeName": emp_info.get("name", emp_id),
            "employeeRoleTitle": emp_info.get("roleTitle", ""),
            "employeeConversationId": emp_info.get("conversationId", ""),
            "title": str(row["title"]),
            "description": str(row["description"]),
            "priority": str(row["priority"]),
            "status": str(row["status"]),
            "reviewNotes": str(row["review_notes"]),
            "bossNotes": str(row["boss_notes"]),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    def _row_to_message(self, row: sqlite3.Row, emp_names: Optional[Dict[str, Dict[str, str]]] = None) -> Dict[str, Any]:
        emp_id = str(row["employee_id"])
        emp_info = (emp_names or {}).get(emp_id, {})
        return {
            "id": int(row["id"]),
            "managerConversationId": str(row["manager_conversation_id"]),
            "employeeId": emp_id,
            "employeeName": emp_info.get("name", emp_id),
            "employeeRoleTitle": emp_info.get("roleTitle", ""),
            "employeeColor": emp_info.get("avatarColor", "#6366F1"),
            "employeeConversationId": str(row["employee_conversation_id"]),
            "taskId": row["task_id"],
            "direction": str(row["direction"]),
            "senderLabel": str(row["sender_label"]),
            "recipientLabel": str(row["recipient_label"]),
            "content": str(row["content"]),
            "source": str(row["source"]),
            "createdAt": str(row["created_at"]),
        }

    def _lookup_employee_row(self, conn: sqlite3.Connection, ref: str) -> Optional[sqlite3.Row]:
        key = (ref or "").strip()
        if not key:
            return None
        row = conn.execute(
            "SELECT * FROM employees WHERE id = ? OR conversation_id = ? LIMIT 1",
            (key, key),
        ).fetchone()
        if row:
            return row
        return conn.execute(
            """
            SELECT * FROM employees
            WHERE name = ?
            ORDER BY CASE WHEN status = 'dismissed' THEN 1 ELSE 0 END, updated_at DESC
            LIMIT 1
            """,
            (key,),
        ).fetchone()

    def _insert_message_deduped(
        self,
        conn: sqlite3.Connection,
        *,
        manager_conversation_id: str,
        employee_id: str,
        employee_conversation_id: str,
        direction: str,
        sender_label: str,
        recipient_label: str,
        content: str,
        source: str,
        task_id: Optional[str] = None,
        dedupe_key: Optional[str] = None,
        created_at: Optional[str] = None,
    ) -> Tuple[int, bool]:
        text = (content or "").strip()
        if not text:
            return (0, False)
        if direction not in VALID_DIRECTIONS:
            direction = "system_event"
        now = created_at or utc_now_iso()
        c_hash = _content_fingerprint(employee_id, direction, text)

        if dedupe_key:
            existing = conn.execute(
                "SELECT id, task_id FROM messages WHERE dedupe_key = ? LIMIT 1", (dedupe_key,)
            ).fetchone()
            if existing:
                if task_id and not existing["task_id"]:
                    conn.execute("UPDATE messages SET task_id = ? WHERE id = ?", (task_id, existing["id"]))
                return (int(existing["id"]), False)

        recent = conn.execute(
            """
            SELECT id, content_hash, task_id, created_at
            FROM messages
            WHERE employee_id = ? AND direction = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (employee_id, direction),
        ).fetchone()
        if recent and recent["content_hash"] == c_hash:
            prev_dt = _parse_iso(str(recent["created_at"]))
            curr_dt = _parse_iso(now)
            if prev_dt and curr_dt and abs((curr_dt - prev_dt).total_seconds()) <= 120:
                if task_id and not recent["task_id"]:
                    conn.execute("UPDATE messages SET task_id = ? WHERE id = ?", (task_id, recent["id"]))
                return (int(recent["id"]), False)

        cur = conn.execute(
            """
            INSERT INTO messages (
                manager_conversation_id, employee_id, employee_conversation_id,
                task_id, direction, sender_label, recipient_label,
                content, source, dedupe_key, content_hash, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                manager_conversation_id,
                employee_id,
                employee_conversation_id,
                task_id,
                direction,
                sender_label,
                recipient_label,
                text,
                source,
                dedupe_key,
                c_hash,
                now,
            ),
        )
        return (int(cur.lastrowid), True)

    def register_employee(
        self,
        *,
        conversation_id: str,
        name: str,
        role_title: Optional[str] = None,
        role_id: Optional[str] = None,
        department: Optional[str] = None,
        manager_conversation_id: Optional[str] = None,
        workspace_mode: str = "inherit",
        responsibilities: Optional[str] = None,
        initial_task_title: Optional[str] = None,
        initial_prompt: Optional[str] = None,
        priority: str = "normal",
    ) -> Dict[str, Any]:
        cid = (conversation_id or "").strip()
        if not cid:
            raise ValueError("conversation_id（员工子会话 ID）不能为空。")
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("name（员工花名/姓名）不能为空。")

        role_map = {r["role_id"]: r for r in self.list_role_templates()}
        tpl = role_map.get((role_id or "").strip())
        clean_role_id = tpl["role_id"] if tpl else ((role_id or "").strip() or "custom")
        clean_role_title = (role_title or "").strip() or (tpl["role_title"] if tpl else "通用研发工程师")
        clean_dept = (department or "").strip() or (tpl["department"] if tpl else "专项小组")
        clean_resp = (responsibilities or "").strip() or (tpl["responsibilities"] if tpl else "")
        clean_ws = workspace_mode if workspace_mode in VALID_WORKSPACES else "inherit"
        clean_priority = priority if priority in VALID_PRIORITIES else "normal"
        now = utc_now_iso()

        with self._connect() as conn:
            mgr_cid = (manager_conversation_id or "").strip()
            if not mgr_cid:
                row = conn.execute(
                    "SELECT conversation_id FROM manager_sessions WHERE is_active = 1 ORDER BY updated_at DESC LIMIT 1"
                ).fetchone()
                mgr_cid = str(row["conversation_id"]) if row else "default-manager"
            mgr_exists = conn.execute(
                "SELECT 1 FROM manager_sessions WHERE conversation_id = ?", (mgr_cid,)
            ).fetchone()
            if not mgr_exists:
                conn.execute("UPDATE manager_sessions SET is_active = 0")
                conn.execute(
                    """
                    INSERT INTO manager_sessions (conversation_id, title, workspace_path, is_active, created_at, updated_at)
                    VALUES (?, ?, '', 1, ?, ?)
                    """,
                    (mgr_cid, DEFAULT_MANAGER_TITLE, now, now),
                )

            existing = conn.execute(
                "SELECT * FROM employees WHERE conversation_id = ?", (cid,)
            ).fetchone()
            if existing:
                emp_id = str(existing["id"])
                conn.execute(
                    """
                    UPDATE employees
                    SET manager_conversation_id = ?,
                        name = ?,
                        role_id = ?,
                        role_title = ?,
                        department = ?,
                        workspace_mode = ?,
                        responsibilities = ?,
                        status = 'working',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        mgr_cid,
                        clean_name,
                        clean_role_id,
                        clean_role_title,
                        clean_dept,
                        clean_ws,
                        clean_resp,
                        now,
                        emp_id,
                    ),
                )
            else:
                emp_id = self._next_code(conn, "employees", "EMP", 2)
                count_row = conn.execute("SELECT COUNT(*) AS cnt FROM employees").fetchone()
                color = tpl["color"] if tpl else AVATAR_PALETTE[int(count_row["cnt"]) % len(AVATAR_PALETTE)]
                tpath = discover_transcript_path(cid)
                conn.execute(
                    """
                    INSERT INTO employees (
                        id, conversation_id, manager_conversation_id, name, role_id,
                        role_title, department, workspace_mode, responsibilities,
                        status, transcript_path, avatar_color, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'working', ?, ?, ?, ?)
                    """,
                    (
                        emp_id,
                        cid,
                        mgr_cid,
                        clean_name,
                        clean_role_id,
                        clean_role_title,
                        clean_dept,
                        clean_ws,
                        clean_resp,
                        str(tpath) if tpath else None,
                        color,
                        now,
                        now,
                    ),
                )

            task_obj: Optional[Dict[str, Any]] = None
            task_id: Optional[str] = None
            if (initial_task_title or "").strip() or (initial_prompt or "").strip():
                t_title = (initial_task_title or "").strip() or _truncate(initial_prompt or "", 48)
                t_desc = (initial_prompt or "").strip()
                task_id = self._next_code(conn, "tasks", "TASK", 3)
                conn.execute(
                    """
                    INSERT INTO tasks (
                        id, manager_conversation_id, employee_id, title, description,
                        priority, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'in_progress', ?, ?)
                    """,
                    (task_id, mgr_cid, emp_id, t_title, t_desc, clean_priority, now, now),
                )
                conn.execute(
                    "UPDATE employees SET current_task_id = ?, updated_at = ? WHERE id = ?",
                    (task_id, now, emp_id),
                )
                task_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                task_obj = self._row_to_task(
                    task_row,
                    {emp_id: {"name": clean_name, "roleTitle": clean_role_title, "conversationId": cid}},
                )

            if (initial_prompt or "").strip():
                self._insert_message_deduped(
                    conn,
                    manager_conversation_id=mgr_cid,
                    employee_id=emp_id,
                    employee_conversation_id=cid,
                    direction="manager_to_employee",
                    sender_label="最高管理员",
                    recipient_label=f"{clean_name}（{clean_role_title}）",
                    content=initial_prompt or "",
                    source="mcp",
                    task_id=task_id,
                    created_at=now,
                )

            emp_row = conn.execute("SELECT * FROM employees WHERE id = ?", (emp_id,)).fetchone()
            employee_obj = self._row_to_employee(emp_row, mgr_cid, role_map=role_map)

        return {"employee": employee_obj, "task": task_obj}

    def assign_task(
        self,
        *,
        employee_ref: str,
        title: str,
        prompt: str = "",
        priority: str = "normal",
        task_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_title = (title or "").strip()
        clean_prompt = (prompt or "").strip()
        if not clean_title and not clean_prompt:
            raise ValueError("title 和 prompt 不能同时为空。")
        if not clean_title:
            clean_title = _truncate(clean_prompt, 48)
        clean_priority = priority if priority in VALID_PRIORITIES else "normal"
        now = utc_now_iso()

        with self._connect() as conn:
            emp = self._lookup_employee_row(conn, employee_ref)
            if not emp:
                raise ValueError(f"未找到员工：{employee_ref}，请先调用 register_employee 建档。")
            emp_id = str(emp["id"])
            emp_cid = str(emp["conversation_id"])
            mgr_cid = str(emp["manager_conversation_id"])

            if task_id:
                t_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if not t_row:
                    raise ValueError(f"未找到任务单：{task_id}")
                final_task_id = str(t_row["id"])
                conn.execute(
                    """
                    UPDATE tasks
                    SET title = COALESCE(NULLIF(?, ''), title),
                        description = CASE WHEN ? != '' THEN ? ELSE description END,
                        priority = ?,
                        status = 'in_progress',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (clean_title, clean_prompt, clean_prompt, clean_priority, now, final_task_id),
                )
            else:
                final_task_id = self._next_code(conn, "tasks", "TASK", 3)
                conn.execute(
                    """
                    INSERT INTO tasks (
                        id, manager_conversation_id, employee_id, title, description,
                        priority, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'in_progress', ?, ?)
                    """,
                    (final_task_id, mgr_cid, emp_id, clean_title, clean_prompt, clean_priority, now, now),
                )

            conn.execute(
                "UPDATE employees SET status = 'working', current_task_id = ?, updated_at = ? WHERE id = ?",
                (final_task_id, now, emp_id),
            )

            msg_id = None
            if clean_prompt:
                msg_id, _ = self._insert_message_deduped(
                    conn,
                    manager_conversation_id=mgr_cid,
                    employee_id=emp_id,
                    employee_conversation_id=emp_cid,
                    direction="manager_to_employee",
                    sender_label="最高管理员",
                    recipient_label=f"{emp['name']}（{emp['role_title']}）",
                    content=clean_prompt,
                    source="mcp",
                    task_id=final_task_id,
                    created_at=now,
                )

            t_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (final_task_id,)).fetchone()
            emp_row = conn.execute("SELECT * FROM employees WHERE id = ?", (emp_id,)).fetchone()
            emp_map = {emp_id: {"name": str(emp_row["name"]), "roleTitle": str(emp_row["role_title"]), "conversationId": emp_cid}}
            return {
                "task": self._row_to_task(t_row, emp_map),
                "employee": self._row_to_employee(emp_row, self.get_active_manager_id()),
                "messageId": msg_id,
            }

    def record_employee_update(
        self,
        *,
        employee_ref: str,
        employee_status: Optional[str] = None,
        task_id: Optional[str] = None,
        task_status: Optional[str] = None,
        report_content: Optional[str] = None,
        review_notes: Optional[str] = None,
        direction: str = "employee_to_manager",
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            emp = self._lookup_employee_row(conn, employee_ref)
            if not emp:
                raise ValueError(f"未找到员工：{employee_ref}")
            emp_id = str(emp["id"])
            emp_cid = str(emp["conversation_id"])
            mgr_cid = str(emp["manager_conversation_id"])
            target_task_id = (task_id or "").strip() or emp["current_task_id"]

            if employee_status and employee_status in VALID_EMPLOYEE_STATUSES:
                conn.execute(
                    "UPDATE employees SET status = ?, updated_at = ? WHERE id = ?",
                    (employee_status, now, emp_id),
                )

            updated_task: Optional[Dict[str, Any]] = None
            if target_task_id:
                t_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (target_task_id,)).fetchone()
                if t_row:
                    new_t_status = task_status if task_status in VALID_TASK_STATUSES else str(t_row["status"])
                    new_review = (
                        review_notes.strip()
                        if isinstance(review_notes, str) and review_notes.strip()
                        else str(t_row["review_notes"])
                    )
                    conn.execute(
                        "UPDATE tasks SET status = ?, review_notes = ?, updated_at = ? WHERE id = ?",
                        (new_t_status, new_review, now, target_task_id),
                    )
                    t_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (target_task_id,)).fetchone()
                    updated_task = self._row_to_task(
                        t_row,
                        {emp_id: {"name": str(emp["name"]), "roleTitle": str(emp["role_title"]), "conversationId": emp_cid}},
                    )

            msg_id = None
            if isinstance(report_content, str) and report_content.strip():
                clean_dir = direction if direction in VALID_DIRECTIONS else "employee_to_manager"
                if clean_dir == "employee_to_manager":
                    sender_label = f"{emp['name']}（{emp['role_title']}）"
                    recipient_label = "最高管理员"
                elif clean_dir == "manager_to_employee":
                    sender_label = "最高管理员"
                    recipient_label = f"{emp['name']}（{emp['role_title']}）"
                else:
                    sender_label = "系统记录"
                    recipient_label = f"{emp['name']}"
                msg_id, _ = self._insert_message_deduped(
                    conn,
                    manager_conversation_id=mgr_cid,
                    employee_id=emp_id,
                    employee_conversation_id=emp_cid,
                    direction=clean_dir,
                    sender_label=sender_label,
                    recipient_label=recipient_label,
                    content=report_content,
                    source="mcp",
                    task_id=target_task_id,
                    created_at=now,
                )

            emp_row = conn.execute("SELECT * FROM employees WHERE id = ?", (emp_id,)).fetchone()
            return {
                "employee": self._row_to_employee(emp_row, self.get_active_manager_id()),
                "task": updated_task,
                "messageId": msg_id,
            }

    def update_employee(
        self,
        *,
        employee_ref: str,
        status: Optional[str] = None,
        name: Optional[str] = None,
        role_title: Optional[str] = None,
        department: Optional[str] = None,
        responsibilities: Optional[str] = None,
        workspace_mode: Optional[str] = None,
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            emp = self._lookup_employee_row(conn, employee_ref)
            if not emp:
                raise ValueError(f"未找到员工：{employee_ref}")
            emp_id = str(emp["id"])
            new_status = status if status in VALID_EMPLOYEE_STATUSES else str(emp["status"])
            new_name = (name or "").strip() or str(emp["name"])
            new_role = (role_title or "").strip() or str(emp["role_title"])
            new_dept = (department or "").strip() or str(emp["department"])
            new_resp = responsibilities.strip() if isinstance(responsibilities, str) else str(emp["responsibilities"])
            new_ws = workspace_mode if workspace_mode in VALID_WORKSPACES else str(emp["workspace_mode"])

            conn.execute(
                """
                UPDATE employees
                SET status = ?, name = ?, role_title = ?, department = ?,
                    responsibilities = ?, workspace_mode = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_status, new_name, new_role, new_dept, new_resp, new_ws, now, emp_id),
            )
            if isinstance(note, str) and note.strip():
                self._insert_message_deduped(
                    conn,
                    manager_conversation_id=str(emp["manager_conversation_id"]),
                    employee_id=emp_id,
                    employee_conversation_id=str(emp["conversation_id"]),
                    direction="system_event",
                    sender_label="人事变更",
                    recipient_label=new_name,
                    content=note.strip(),
                    source="mcp",
                    task_id=emp["current_task_id"],
                    created_at=now,
                )
            emp_row = conn.execute("SELECT * FROM employees WHERE id = ?", (emp_id,)).fetchone()
            return {"employee": self._row_to_employee(emp_row, self.get_active_manager_id())}

    def update_task(
        self,
        *,
        task_id: str,
        status: Optional[str] = None,
        priority: Optional[str] = None,
        review_notes: Optional[str] = None,
        boss_notes: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            t_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not t_row:
                raise ValueError(f"未找到任务单：{task_id}")
            new_status = status if status in VALID_TASK_STATUSES else str(t_row["status"])
            new_priority = priority if priority in VALID_PRIORITIES else str(t_row["priority"])
            new_review = review_notes if isinstance(review_notes, str) else str(t_row["review_notes"])
            new_boss = boss_notes if isinstance(boss_notes, str) else str(t_row["boss_notes"])
            conn.execute(
                """
                UPDATE tasks
                SET status = ?, priority = ?, review_notes = ?, boss_notes = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_status, new_priority, new_review, new_boss, now, task_id),
            )
            emp = conn.execute("SELECT * FROM employees WHERE id = ?", (t_row["employee_id"],)).fetchone()
            if emp and isinstance(boss_notes, str) and boss_notes.strip() and boss_notes.strip() != str(t_row["boss_notes"]).strip():
                self._insert_message_deduped(
                    conn,
                    manager_conversation_id=str(emp["manager_conversation_id"]),
                    employee_id=str(emp["id"]),
                    employee_conversation_id=str(emp["conversation_id"]),
                    direction="boss_note",
                    sender_label="维护者批注",
                    recipient_label=f"任务 {task_id}",
                    content=boss_notes.strip(),
                    source="ui_boss",
                    task_id=task_id,
                    created_at=now,
                )
            t_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            emp_map = (
                {
                    str(emp["id"]): {
                        "name": str(emp["name"]),
                        "roleTitle": str(emp["role_title"]),
                        "conversationId": str(emp["conversation_id"]),
                    }
                }
                if emp
                else {}
            )
            return {"task": self._row_to_task(t_row, emp_map)}

    def record_hook_send_message(
        self,
        *,
        sender_conversation_id: str,
        recipient_conversation_id: str,
        message_text: str,
        step_idx: Optional[int] = None,
    ) -> bool:
        sender = (sender_conversation_id or "").strip()
        recipient = (recipient_conversation_id or "").strip()
        text = (message_text or "").strip()
        if not sender or not recipient or not text:
            return False

        now = utc_now_iso()
        with self._connect() as conn:
            emp_recipient = conn.execute(
                "SELECT * FROM employees WHERE conversation_id = ?", (recipient,)
            ).fetchone()
            if emp_recipient:
                dedupe_key = f"send:{sender}:{recipient}:{step_idx}" if step_idx is not None else None
                self._insert_message_deduped(
                    conn,
                    manager_conversation_id=sender,
                    employee_id=str(emp_recipient["id"]),
                    employee_conversation_id=recipient,
                    direction="manager_to_employee",
                    sender_label="最高管理员",
                    recipient_label=f"{emp_recipient['name']}（{emp_recipient['role_title']}）",
                    content=text,
                    source="hook_send_message",
                    task_id=emp_recipient["current_task_id"],
                    dedupe_key=dedupe_key,
                    created_at=now,
                )
                if str(emp_recipient["status"]) != "dismissed":
                    conn.execute(
                        "UPDATE employees SET status = 'working', updated_at = ? WHERE id = ?",
                        (now, emp_recipient["id"]),
                    )
                return True

            emp_sender = conn.execute(
                "SELECT * FROM employees WHERE conversation_id = ?", (sender,)
            ).fetchone()
            if emp_sender:
                dedupe_key = f"send:{sender}:{recipient}:{step_idx}" if step_idx is not None else None
                self._insert_message_deduped(
                    conn,
                    manager_conversation_id=str(emp_sender["manager_conversation_id"]),
                    employee_id=str(emp_sender["id"]),
                    employee_conversation_id=sender,
                    direction="employee_to_manager",
                    sender_label=f"{emp_sender['name']}（{emp_sender['role_title']}）",
                    recipient_label="最高管理员",
                    content=text,
                    source="hook_send_message",
                    task_id=emp_sender["current_task_id"],
                    dedupe_key=dedupe_key,
                    created_at=now,
                )
                conn.execute(
                    "UPDATE employees SET updated_at = ? WHERE id = ?",
                    (now, emp_sender["id"]),
                )
                return True

        return False

    def record_hook_stop(
        self,
        *,
        conversation_id: str,
        transcript_path: Optional[str] = None,
        termination_reason: str = "",
        error: str = "",
    ) -> bool:
        cid = (conversation_id or "").strip()
        if not cid:
            return False

        now = utc_now_iso()
        with self._connect() as conn:
            mgr = conn.execute(
                "SELECT * FROM manager_sessions WHERE conversation_id = ?", (cid,)
            ).fetchone()
            if mgr:
                m_tpath = discover_transcript_path(cid, transcript_path or mgr["transcript_path"])
                conn.execute(
                    """
                    UPDATE manager_sessions
                    SET run_state = 'RUN_STATE_IDLE',
                        transcript_path = COALESCE(?, transcript_path),
                        updated_at = ?
                    WHERE conversation_id = ?
                    """,
                    (str(m_tpath) if m_tpath else None, now, cid),
                )

            emp = conn.execute(
                "SELECT * FROM employees WHERE conversation_id = ?", (cid,)
            ).fetchone()
            if not emp:
                intake_sess = self.get_intake_session()
                if intake_sess and intake_sess["conversationId"] == cid:
                    self.save_intake_session(
                        cid,
                        run_state="RUN_STATE_IDLE",
                        transcript_path=transcript_path,
                    )
                    return True
                tc_row = conn.execute(
                    "SELECT id FROM temp_consultants WHERE conversation_id = ?", (cid,)
                ).fetchone()
                if tc_row:
                    t_tpath = discover_transcript_path(cid, transcript_path)
                    conn.execute(
                        """
                        UPDATE temp_consultants
                        SET run_state = 'RUN_STATE_IDLE',
                            transcript_path = COALESCE(?, transcript_path),
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (str(t_tpath) if t_tpath else None, now, str(tc_row["id"])),
                    )
                    return True
                return bool(mgr)

            emp_id = str(emp["id"])
            mgr_cid = str(emp["manager_conversation_id"])
            tpath = discover_transcript_path(cid, transcript_path or emp["transcript_path"])
            if tpath:
                conn.execute(
                    "UPDATE employees SET transcript_path = ? WHERE id = ?",
                    (str(tpath), emp_id),
                )

            reply = extract_latest_assistant_reply(tpath) if tpath else None
            if reply and reply["content"]:
                dedupe_key = f"stop:{cid}:{reply['line_index']}"
                self._insert_message_deduped(
                    conn,
                    manager_conversation_id=mgr_cid,
                    employee_id=emp_id,
                    employee_conversation_id=cid,
                    direction="employee_to_manager",
                    sender_label=f"{emp['name']}（{emp['role_title']}）",
                    recipient_label="最高管理员",
                    content=reply["content"],
                    source="hook_stop",
                    task_id=emp["current_task_id"],
                    dedupe_key=dedupe_key,
                    created_at=reply["created_at"] or now,
                )
            elif error:
                self._insert_message_deduped(
                    conn,
                    manager_conversation_id=mgr_cid,
                    employee_id=emp_id,
                    employee_conversation_id=cid,
                    direction="system_event",
                    sender_label=f"{emp['name']}（异常停止）",
                    recipient_label="最高管理员",
                    content=f"会话终止原因：{termination_reason or 'ERROR'}；错误信息：{error}",
                    source="hook_stop",
                    task_id=emp["current_task_id"],
                    created_at=now,
                )

            if str(emp["status"]) != "dismissed":
                if error or termination_reason == "ERROR":
                    next_status = "blocked"
                elif reply and APPROVAL_HINT_RE.search(reply["content"]):
                    next_status = "waiting_approval"
                else:
                    next_status = "idle"
                conn.execute(
                    "UPDATE employees SET status = ?, updated_at = ? WHERE id = ?",
                    (next_status, now, emp_id),
                )
                if emp["current_task_id"] and next_status == "waiting_approval":
                    conn.execute(
                        "UPDATE tasks SET status = 'waiting_approval', updated_at = ? WHERE id = ? AND status = 'in_progress'",
                        (now, emp["current_task_id"]),
                    )
            return True

    # ---- Swarm virtual employee & profile matching (dynamic 3-tier roles!) ----

    def _infer_swarm_employee_profile(
        self,
        swarm_name: str,
        is_helper: bool,
        swarm_role: str,
        related_posts: List[Dict[str, Any]],
        fallback_color: str,
        role_templates: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, str]:
        if is_helper:
            return {
                "displayName": swarm_name,
                "roleId": "swarm-helper",
                "roleTitle": f"蜂群辅助 ({swarm_role})",
                "department": "蜂群系统",
                "shortCode": (swarm_name[:2] if swarm_name else "SW").upper(),
                "avatarColor": fallback_color,
                "responsibilities": "原生蜂群系统辅助成员（自动同步视图或监控状态）。",
            }

        low = swarm_name.lower()
        tokens = [t for t in re.split(r"[-_\s]+", low) if t]
        candidates = role_templates if role_templates is not None else DEFAULT_ROLE_TEMPLATES
        matched_tpl: Optional[Dict[str, Any]] = None
        for tpl in candidates:
            prefixes = [str(p).lower() for p in (tpl.get("prefixes") or []) if str(p).strip()]
            if any(tok in prefixes or any(tok.startswith(k) for k in prefixes) for tok in tokens):
                matched_tpl = tpl
                break

        nickname = ""
        name_paren_re = re.compile(
            r"([\u4e00-\u9fff]{2,4})\s*[（(]\s*@?" + re.escape(swarm_name) + r"\s*[）)]",
            re.IGNORECASE,
        )
        for p in related_posts:
            txt = str(p.get("text") or "")
            m_nick = SWARM_NICKNAME_RE.search(txt)
            if m_nick:
                nickname = m_nick.group(1).strip()
                break
            m_paren = name_paren_re.search(txt)
            if m_paren:
                nickname = m_paren.group(1).strip()
                break

        display_name = f"{nickname} ({swarm_name})" if (nickname and nickname.lower() != low) else swarm_name
        if matched_tpl:
            return {
                "displayName": display_name,
                "roleId": matched_tpl["role_id"],
                "roleTitle": matched_tpl["role_title"],
                "department": matched_tpl["department"],
                "shortCode": matched_tpl["short_code"],
                "avatarColor": matched_tpl["color"],
                "responsibilities": matched_tpl["responsibilities"],
            }
        return {
            "displayName": display_name,
            "roleId": "swarm-worker",
            "roleTitle": "蜂群研发员工",
            "department": "蜂群协作组",
            "shortCode": (swarm_name[:2] if swarm_name else "SW").upper(),
            "avatarColor": fallback_color,
            "responsibilities": "由最高管理员通过原生蜂群插件拉起并统一协同的成员。",
        }

    def _build_clone_label(self, sm: Dict[str, Any], related_posts: List[Dict[str, Any]]) -> str:
        tag = str(sm.get("cloneTag") or "1").strip()
        prefix = f"分身 #{tag}" if tag.isdigit() else f"分身 · {tag}"
        parent_low = str(sm.get("cloneParentName") or "").lower()
        clone_low = str(sm.get("swarmName") or "").lower()
        for p in related_posts:
            if str(p.get("agent") or "").lower() == parent_low or clone_low in (p.get("mentions") or []):
                raw = str(p.get("text") or "").strip()
                cleaned = re.sub(r"^(?:@[A-Za-z0-9_-]+\s*)+", "", raw).strip()
                first_line = cleaned.splitlines()[0].strip() if cleaned else ""
                first_line = re.sub(r"^[【\[]?[^】\]]{0,16}[】\]]\s*", "", first_line).strip() or first_line
                if first_line:
                    return f"{prefix} · {_truncate(first_line, 26)}"
                break
        return prefix

    def _build_swarm_virtual_employee(
        self,
        sm: Dict[str, Any],
        *,
        active_mgr: str,
        posts: List[Dict[str, Any]],
        clone_parent_id: str = "",
        role_templates: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        s_name = sm["swarmName"]
        s_cid = sm["conversationId"]
        emp_id = f"SWARM:{s_name}"
        low_name = s_name.lower()
        related = [
            p
            for p in posts
            if p["agent"].lower() == low_name
            or low_name in p["mentions"]
            or "all" in p["mentions"]
        ]
        last_post = related[-1] if related else None
        is_helper = bool(sm["isHelper"])
        is_clone = bool(sm.get("isClone"))
        clone_parent_name = str(sm.get("cloneParentName") or "")
        profile = self._infer_swarm_employee_profile(
            clone_parent_name or s_name,
            is_helper,
            sm["role"],
            related,
            sm["avatarColor"],
            role_templates=role_templates,
        )
        clone_label = self._build_clone_label(sm, related) if is_clone else ""
        now_iso = last_post["time"] if last_post else utc_now_iso()
        return {
            "id": emp_id,
            "conversationId": s_cid,
            "conversationUri": f"conversation://{s_cid}" if s_cid else "",
            "managerConversationId": active_mgr,
            "isCurrentManager": True,
            "name": clone_label if is_clone else profile["displayName"],
            "roleId": "swarm-clone" if is_clone else profile["roleId"],
            "roleTitle": f"并行分身 · {profile['roleTitle']}" if is_clone else profile["roleTitle"],
            "department": profile["department"],
            "shortCode": profile["shortCode"],
            "workspaceMode": str(sm.get("workspaceMode") or "inherit"),
            "responsibilities": (
                f"由 {clone_parent_name} 通过 fork 派生的临时并行分身，完工合并后自动销毁。"
                if is_clone
                else profile["responsibilities"]
            ),
            "status": sm["status"],
            "currentTaskId": None,
            "currentTaskTitle": "",
            "currentTaskStatus": "",
            "avatarColor": profile["avatarColor"],
            "transcriptAvailable": bool(sm["transcriptPath"]),
            "transcriptPath": sm["transcriptPath"],
            "messageCount": len(related),
            "lastMessagePreview": _truncate(last_post["text"], 84) if last_post else "",
            "lastMessageDirection": (
                "manager_to_employee"
                if (last_post and last_post["agent"].lower() in ("coordinator", clone_parent_name.lower()))
                else ("employee_to_manager" if last_post else "")
            ),
            "lastMessageAt": now_iso,
            "createdAt": now_iso,
            "updatedAt": now_iso,
            "model": sm["model"],
            "inSwarm": True,
            "swarmName": s_name,
            "swarmRole": sm["role"],
            "isSwarmHelper": is_helper,
            "isClone": is_clone,
            "cloneParentName": clone_parent_name,
            "cloneParentId": clone_parent_id,
            "cloneTag": str(sm.get("cloneTag") or ""),
            "cloneLabel": clone_label,
            "wakeMode": sm.get("wakeMode") or "",
            "currentActivity": sm.get("currentActivity") or "",
            "lastActivityAt": sm.get("lastActivityAt") or now_iso,
            "waitingPermission": sm.get("waitingPermission"),
        }

    @staticmethod
    def _extract_leading_mentions(text: str) -> Set[str]:
        """Extract only the leading @mention recipients of a swarm post (avoids incidental body references)."""
        leading: Set[str] = set()
        rest = (text or "").lstrip()
        while rest.startswith("@"):
            m = re.match(r"^@([A-Za-z0-9_-]+)(?:[\s,，、/:：]+|$)", rest)
            if not m:
                break
            leading.add(m.group(1).lower())
            rest = rest[m.end() :].lstrip()
        return leading

    @staticmethod
    def _extract_swarm_task_title(text: str, fallback: str) -> str:
        raw = (text or "").strip()
        if not raw:
            return _truncate(fallback, 68)
        # Strip leading @mentions and bracket status tags ([done], [blocked], [plan], etc.)
        cleaned = re.sub(r"^(?:@[A-Za-z0-9_-]+[\s,，、/:：]*)+", "", raw).strip()
        cleaned = re.sub(r"^(?:\[[^\]]{1,24}\]\s*)+", "", cleaned).strip()
        cleaned = re.sub(r"^[#>*\-\s]+", "", cleaned).strip()
        first_line = ""
        for ln in cleaned.splitlines():
            s = re.sub(r"^[#>*\-\s]+", "", ln).strip()
            s = s.replace("**", "").replace("`", "").strip()
            if s:
                first_line = s
                break
        if not first_line:
            return _truncate(fallback, 68)
        if len(first_line) > 68:
            m_sent = re.search(r"[。！？!?；;]", first_line[16:72])
            if m_sent:
                first_line = first_line[: 16 + m_sent.start() + 1]
        return _truncate(first_line, 68)

    def _synthesize_swarm_tasks(
        self,
        *,
        active_emps: List[Dict[str, Any]],
        clone_emps: List[Dict[str, Any]],
        swarm_members: List[Dict[str, Any]],
        posts: List[Dict[str, Any]],
        existing_tasks: List[Dict[str, Any]],
        active_mgr: str,
    ) -> List[Dict[str, Any]]:
        """Auto-mirror each active native swarm employee's current assignment, clones, and latest report into Task Board."""
        if not active_emps:
            return []
        open_manual_emp_ids = {
            str(t.get("employeeId") or "")
            for t in existing_tasks
            if t.get("status") in ("pending", "in_progress", "waiting_approval", "blocked")
        }
        sm_by_name = {str(m.get("swarmName") or "").lower(): m for m in swarm_members if m.get("swarmName")}

        # Pre-index latest assignment (by coordinator leading @mention) & latest report per swarm worker
        latest_assign: Dict[str, Dict[str, Any]] = {}
        latest_report: Dict[str, Dict[str, Any]] = {}
        for post in posts:
            ag = str(post.get("agent") or "").strip().lower()
            txt = str(post.get("text") or "").strip()
            if not txt:
                continue
            if ag == "coordinator":
                targets = self._extract_leading_mentions(txt)
                for tgt in targets:
                    if tgt != "coordinator":
                        latest_assign[tgt] = post
            elif ag and ag != "monitor":
                latest_report[ag] = post

        out: List[Dict[str, Any]] = []
        for emp in active_emps:
            if not emp.get("inSwarm"):
                continue
            emp_id = str(emp.get("id") or "")
            if emp_id in open_manual_emp_ids:
                continue
            s_name = str(emp.get("swarmName") or "").strip()
            low_name = s_name.lower()
            if not low_name:
                continue

            assign_post = latest_assign.get(low_name)
            report_post = latest_report.get(low_name)
            emp_clones = [
                c
                for c in clone_emps
                if c.get("cloneParentId") == emp_id or str(c.get("cloneParentName") or "").lower() == low_name
            ]
            any_clone_working = any(c.get("status") == "working" for c in emp_clones)
            cur_act = str(emp.get("currentActivity") or "").strip()
            emp_status = str(emp.get("status") or "idle")
            sm = sm_by_name.get(low_name) or {}
            wait_perm = bool((sm.get("waitingPermission") or {}).get("likelyWaitingPermission"))

            if not assign_post and not report_post and emp_status != "working" and not emp_clones:
                continue

            assign_seq = int(assign_post.get("seq") or 0) if assign_post else 0
            report_seq = int(report_post.get("seq") or 0) if report_post else 0
            report_txt = str(report_post.get("text") or "").strip() if report_post else ""
            assign_txt = str(assign_post.get("text") or "").strip() if assign_post else ""
            report_low = report_txt.lower()
            report_is_newer = bool(report_post and report_seq >= assign_seq)
            report_has_done = bool(re.search(r"\[done\]|已完成|全部完成|全部通过|已交付|签发放行|pass\b", report_low))
            report_has_blocked = bool(re.search(r"\[blocked\]|阻塞|卡点", report_low))
            report_needs_approval = bool(
                report_is_newer
                and not report_has_done
                and re.search(r"\[approval\]|\[plan\]|修改前说明|请审批|待审批|请维护者确认", report_low)
            )

            if emp_status == "blocked" or wait_perm or (report_is_newer and report_has_blocked and not report_has_done):
                t_status = "blocked"
            elif emp_status == "waiting_approval" or report_needs_approval:
                t_status = "waiting_approval"
            elif emp_status == "working" or any_clone_working or (assign_post and (not report_post or assign_seq > report_seq)):
                t_status = "in_progress"
            elif report_post and (report_has_done or report_is_newer):
                t_status = "done"
            else:
                t_status = "in_progress" if cur_act else "done"

            title_src = assign_txt or report_txt
            fallback_title = cur_act or f"{emp.get('name') or s_name} · {emp.get('roleTitle') or '研发任务'}"
            title = self._extract_swarm_task_title(title_src, fallback_title)

            desc_raw = re.sub(r"^(?:@[A-Za-z0-9_-]+[\s,，、/:：]*)+", "", assign_txt).strip() if assign_txt else ""
            report_clean = re.sub(r"^(?:@[A-Za-z0-9_-]+[\s,，、/:：]*)+", "", report_txt).strip() if report_txt else ""

            prio_hay = f"{title} {desc_raw[:180]}".upper()
            if "BUG-" in prio_hay or "P0" in prio_hay or "紧急" in prio_hay or "阻塞" in prio_hay:
                priority = "urgent"
            elif "P1" in prio_hay or "WAVE" in prio_hay or t_status in ("in_progress", "waiting_approval", "blocked"):
                priority = "high"
            else:
                priority = "normal"

            clone_summaries = [
                {
                    "id": str(c.get("id") or ""),
                    "name": str(c.get("cloneLabel") or c.get("name") or c.get("swarmName") or ""),
                    "status": str(c.get("status") or "idle"),
                    "workspaceMode": str(c.get("workspaceMode") or "share"),
                    "currentActivity": str(c.get("currentActivity") or ""),
                }
                for c in emp_clones
            ]

            ts_candidates = [
                str(emp.get("lastActivityAt") or ""),
                str((report_post or {}).get("time") or ""),
                str((assign_post or {}).get("time") or ""),
            ]
            updated_at = max((x for x in ts_candidates if x), default=utc_now_iso())

            if not emp.get("currentTaskTitle"):
                emp["currentTaskTitle"] = title
                emp["currentTaskStatus"] = t_status

            out.append(
                {
                    "id": f"SWARM-{assign_seq or report_seq or s_name}",
                    "source": "swarm",
                    "managerConversationId": active_mgr,
                    "employeeId": emp_id,
                    "employeeName": str(emp.get("name") or s_name),
                    "employeeRoleTitle": str(emp.get("roleTitle") or "蜂群成员"),
                    "swarmName": s_name,
                    "avatarColor": str(emp.get("avatarColor") or "#6366F1"),
                    "title": title,
                    "description": _truncate(desc_raw, 300),
                    "status": t_status,
                    "priority": priority,
                    "currentActivity": cur_act,
                    "latestReport": _truncate(report_clean, 240) if report_is_newer else "",
                    "activeClones": clone_summaries,
                    "reviewNotes": "",
                    "bossNotes": "",
                    "createdAt": str((assign_post or report_post or {}).get("time") or updated_at),
                    "updatedAt": updated_at,
                }
            )
        return out

    def _swarm_post_to_message(
        self,
        post: Dict[str, Any],
        *,
        active_mgr: str,
        swarm_name_to_emp: Dict[str, Dict[str, Any]],
    ) -> Dict[str, Any]:
        agent = str(post["agent"])
        agent_low = agent.lower()
        mentions = post.get("mentions") or []
        is_coord = agent_low == "coordinator"

        target_emp: Optional[Dict[str, Any]] = None
        if is_coord:
            for m_name in mentions:
                if m_name in swarm_name_to_emp:
                    target_emp = swarm_name_to_emp[m_name]
                    break
            sender_label = "最高管理员（蜂群）"
            recipient_label = " ".join(f"@{m}" for m in mentions[:4]) if mentions else "全体蜂群成员"
            direction = "manager_to_employee"
        else:
            target_emp = swarm_name_to_emp.get(agent_low)
            sender_label = (
                f"{target_emp['name']}（{target_emp['roleTitle']}）"
                if target_emp
                else f"{agent}（蜂群成员）"
            )
            recipient_label = " ".join(f"@{m}" for m in mentions[:4]) if mentions else "最高管理员 / 蜂群消息板"
            direction = "employee_to_manager"

        return {
            "id": f"swarm-{post['seq']}",
            "managerConversationId": active_mgr,
            "employeeId": target_emp["id"] if target_emp else f"SWARM:{agent}",
            "employeeName": target_emp["name"] if target_emp else agent,
            "employeeRoleTitle": target_emp["roleTitle"] if target_emp else "蜂群成员",
            "employeeColor": target_emp["avatarColor"] if target_emp else "#6366F1",
            "employeeConversationId": target_emp["conversationId"] if target_emp else "",
            "taskId": None,
            "direction": direction,
            "senderLabel": sender_label,
            "recipientLabel": recipient_label,
            "content": post["text"],
            "source": "swarm_board",
            "swarmSeq": post["seq"],
            "swarmAgent": agent,
            "mentions": mentions,
            "createdAt": post["time"],
        }

    # ---- Dashboard & Employee Detail ----

    def get_dashboard(
        self,
        *,
        manager_conversation_id: Optional[str] = None,
        include_dismissed: bool = True,
        message_limit: int = 160,
    ) -> Dict[str, Any]:
        if self.auto_discover_brain:
            self.reconcile_brain_manager_sessions(force=False)
        with self._connect() as conn:
            mgr_rows = conn.execute(
                "SELECT * FROM manager_sessions ORDER BY is_active DESC, updated_at DESC"
            ).fetchall()
            active_mgr = (manager_conversation_id or "").strip()
            if not active_mgr and mgr_rows:
                active_mgr = str(mgr_rows[0]["conversation_id"])

            emp_rows = conn.execute(
                """
                SELECT * FROM employees
                ORDER BY
                    CASE WHEN status = 'dismissed' THEN 2 ELSE 0 END,
                    CASE WHEN manager_conversation_id = ? THEN 0 ELSE 1 END,
                    updated_at DESC
                """,
                (active_mgr,),
            ).fetchall()
            if not include_dismissed:
                emp_rows = [r for r in emp_rows if str(r["status"]) != "dismissed"]

            emp_names: Dict[str, Dict[str, str]] = {
                str(r["id"]): {
                    "name": str(r["name"]),
                    "roleTitle": str(r["role_title"]),
                    "conversationId": str(r["conversation_id"]),
                    "avatarColor": str(r["avatar_color"]),
                }
                for r in emp_rows
            }

            task_rows = conn.execute("SELECT * FROM tasks ORDER BY updated_at DESC").fetchall()
            tasks = [self._row_to_task(r, emp_names) for r in task_rows]
            task_map = {t["id"]: t for t in tasks}

            count_rows = conn.execute(
                "SELECT employee_id, COUNT(*) AS cnt FROM messages GROUP BY employee_id"
            ).fetchall()
            msg_counts = {str(r["employee_id"]): int(r["cnt"]) for r in count_rows}

            last_msg_rows = conn.execute(
                """
                SELECT m.*
                FROM messages m
                INNER JOIN (
                    SELECT employee_id, MAX(id) AS max_id
                    FROM messages
                    GROUP BY employee_id
                ) latest ON latest.max_id = m.id
                """
            ).fetchall()
            last_msg_map = {
                str(r["employee_id"]): self._row_to_message(r, emp_names) for r in last_msg_rows
            }

            managers = [self._row_to_manager(r) for r in mgr_rows]
            active_mgr_obj = next((m for m in managers if m["conversationId"] == active_mgr), None) if active_mgr else None
            active_ws = (active_mgr_obj.get("workspacePath") or "") if active_mgr_obj else ""
            role_catalog = self.get_role_catalog(active_ws or None)
            role_templates = role_catalog["roles"]
            role_map = {r["role_id"]: r for r in role_templates}

            employees = [
                self._row_to_employee(r, active_mgr, msg_counts, last_msg_map, task_map, role_map=role_map)
                for r in emp_rows
            ]

            msg_rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM messages ORDER BY id DESC LIMIT ?
                ) sub ORDER BY id ASC
                """,
                (max(1, message_limit),),
            ).fetchall()
            messages = [self._row_to_message(r, emp_names) for r in msg_rows]
            backlog_items = self._fetch_all_backlog_in_conn(conn)
            backlog_groups = self._fetch_all_backlog_groups_in_conn(conn, items=backlog_items)
            self._ensure_handovers_hydrated(conn)
            handovers = self._fetch_all_handovers_in_conn(conn)
            temp_rows = conn.execute(
                "SELECT * FROM temp_consultants ORDER BY updated_at DESC, id DESC"
            ).fetchall()
            temp_consultants = [self._row_to_temp_consultant(r) for r in temp_rows]

        prefs = self.get_preferences()
        bridge = self.get_bridge_status()
        known_projects = self.get_known_projects()

        for e in employees:
            e.setdefault("model", prefs["defaultModel"])
            e.setdefault("inSwarm", False)
            e.setdefault("swarmName", "")
            e.setdefault("swarmRole", "")
            e.setdefault("isSwarmHelper", False)
            e.setdefault("isClone", False)
            e.setdefault("cloneParentName", "")
            e.setdefault("cloneParentId", "")
            e.setdefault("cloneTag", "")
            e.setdefault("cloneLabel", "")
            e.setdefault("wakeMode", "")
            e.setdefault("currentActivity", "")
            e.setdefault("lastActivityAt", e.get("updatedAt") or "")

        swarm_state = parse_swarm_state(
            active_mgr,
            transcript_path=active_mgr_obj.get("transcriptPath") if active_mgr_obj else None,
            board_limit=message_limit,
            fallback_model=(active_mgr_obj.get("model") if active_mgr_obj else "") or prefs["defaultModel"],
        )
        cid_to_emp = {e["conversationId"]: e for e in employees if e.get("conversationId")}
        swarm_name_to_emp: Dict[str, Dict[str, Any]] = {}

        ordered_swarm_members = [m for m in swarm_state["members"] if not m.get("isClone")] + [
            m for m in swarm_state["members"] if m.get("isClone")
        ]
        for sm in ordered_swarm_members:
            s_name = sm["swarmName"]
            s_cid = sm["conversationId"]
            is_clone = bool(sm.get("isClone"))
            parent_low = str(sm.get("cloneParentName") or "").lower()
            parent_emp = swarm_name_to_emp.get(parent_low) if parent_low else None
            parent_emp_id = parent_emp["id"] if parent_emp else (f"SWARM:{sm['cloneParentName']}" if is_clone else "")

            if is_clone and sm["killed"]:
                continue

            existing = cid_to_emp.get(s_cid) if s_cid else None
            if existing is not None:
                existing["inSwarm"] = True
                existing["swarmName"] = s_name
                existing["swarmRole"] = sm["role"]
                existing["isSwarmHelper"] = bool(sm["isHelper"])
                existing["isClone"] = is_clone
                existing["cloneParentName"] = str(sm.get("cloneParentName") or "")
                existing["cloneParentId"] = parent_emp_id
                existing["cloneTag"] = str(sm.get("cloneTag") or "")
                existing["workspaceMode"] = str(sm.get("workspaceMode") or existing.get("workspaceMode") or "inherit")
                existing["model"] = sm["model"]
                existing["wakeMode"] = sm.get("wakeMode") or ""
                existing["currentActivity"] = sm.get("currentActivity") or ""
                if sm.get("lastActivityAt"):
                    existing["lastActivityAt"] = sm["lastActivityAt"]
                if sm["killed"]:
                    existing["status"] = "dismissed"
                elif existing["status"] not in ("waiting_approval", "blocked"):
                    existing["status"] = sm["status"]
                if sm["transcriptPath"] and not existing.get("transcriptPath"):
                    existing["transcriptPath"] = sm["transcriptPath"]
                    existing["transcriptAvailable"] = True
                swarm_name_to_emp[s_name.lower()] = existing
            else:
                if not include_dismissed and sm["killed"]:
                    continue
                virt = self._build_swarm_virtual_employee(
                    sm,
                    active_mgr=active_mgr or "",
                    posts=swarm_state["posts"],
                    clone_parent_id=parent_emp_id,
                    role_templates=role_templates,
                )
                employees.append(virt)
                swarm_name_to_emp[s_name.lower()] = virt

        existing_msg_keys = {_normalize_text_key(m["content"]) for m in messages}
        swarm_msgs: List[Dict[str, Any]] = []
        for post in swarm_state["posts"]:
            if _normalize_text_key(post["text"]) in existing_msg_keys:
                continue
            swarm_msgs.append(
                self._swarm_post_to_message(
                    post,
                    active_mgr=active_mgr or "",
                    swarm_name_to_emp=swarm_name_to_emp,
                )
            )
        combined_messages = sorted(
            messages + swarm_msgs,
            key=lambda m: str(m.get("createdAt") or ""),
        )[-max(1, message_limit) :]

        worker_emps = [e for e in employees if not e.get("isSwarmHelper") and not e.get("isClone")]
        clone_emps = [e for e in employees if e.get("isClone") and e["status"] != "dismissed"]
        active_emps = [e for e in worker_emps if e["status"] != "dismissed"]

        for t in tasks:
            t.setdefault("source", "manual")
        swarm_tasks = self._synthesize_swarm_tasks(
            active_emps=active_emps,
            clone_emps=clone_emps,
            swarm_members=swarm_state["members"],
            posts=swarm_state["posts"],
            existing_tasks=tasks,
            active_mgr=active_mgr or "",
        )
        status_rank = {"waiting_approval": 0, "blocked": 1, "in_progress": 2, "pending": 3, "done": 4, "cancelled": 5}
        tasks = sorted(
            tasks + swarm_tasks,
            key=lambda t: (status_rank.get(str(t.get("status") or ""), 9), str(t.get("updatedAt") or "")),
        )
        # Re-sort within each status rank by updatedAt descending
        tasks.sort(key=lambda t: str(t.get("updatedAt") or ""), reverse=True)
        tasks.sort(key=lambda t: status_rank.get(str(t.get("status") or ""), 9))

        stats = {
            "totalEmployees": len(worker_emps),
            "activeEmployees": len(active_emps),
            "workingCount": sum(1 for e in active_emps if e["status"] == "working"),
            "idleCount": sum(1 for e in active_emps if e["status"] == "idle"),
            "waitingApprovalCount": sum(1 for e in active_emps if e["status"] == "waiting_approval"),
            "blockedCount": sum(1 for e in active_emps if e["status"] == "blocked"),
            "activeClones": len(clone_emps),
            "workingClones": sum(1 for e in clone_emps if e["status"] == "working"),
            "reclaimedClones": swarm_state["reclaimedCloneCount"],
            "openTasks": sum(1 for t in tasks if t["status"] in ("pending", "in_progress", "waiting_approval", "blocked")),
            "backlogOpenCount": sum(1 for b in backlog_items if b["status"] in ("backlog", "ready")),
            "backlogBugOpenCount": sum(
                1 for b in backlog_items if b.get("itemType") == "bug" and b["status"] in ("backlog", "ready")
            ),
            "backlogFeatureOpenCount": sum(
                1 for b in backlog_items if b.get("itemType", "feature") != "bug" and b["status"] in ("backlog", "ready")
            ),
            "backlogInProgressCount": sum(1 for b in backlog_items if b["status"] == "in_progress"),
            "backlogDoneCount": sum(1 for b in backlog_items if b["status"] == "done"),
            "backlogTotalCount": len(backlog_items),
            "backlogGroupCount": len(backlog_groups),
            "handoverCount": len(handovers),
            "tempConsultantCount": len(temp_consultants),
            "totalMessages": sum(msg_counts.values()) + len(swarm_msgs),
            "pendingOutbox": bridge["pendingCount"],
            "swarmPosts": swarm_state["postCount"],
        }

        swarm_summary = {
            "active": swarm_state["active"],
            "defaultEnabled": swarm_state["defaultEnabled"],
            "title": swarm_state["title"],
            "memberCount": swarm_state["memberCount"],
            "helperCount": swarm_state["helperCount"],
            "workingCount": swarm_state["workingCount"],
            "idleCount": swarm_state["idleCount"],
            "activeCloneCount": swarm_state["activeCloneCount"],
            "workingCloneCount": swarm_state["workingCloneCount"],
            "reclaimedCloneCount": swarm_state["reclaimedCloneCount"],
            "coordinatorWakeMode": swarm_state["coordinatorWakeMode"],
            "coordinatorWaiting": swarm_state["coordinatorWaiting"],
            "postCount": swarm_state["postCount"],
        }

        mgr_bg_tasks: List[Dict[str, Any]] = []
        if active_mgr_obj and active_mgr_obj.get("transcriptPath"):
            try:
                mgr_tp_obj = Path(str(active_mgr_obj["transcriptPath"]))
                if mgr_tp_obj.is_file():
                    mgr_bg_tasks = parse_transcript_activity(mgr_tp_obj, limit=1).get("activeBackgroundTasks") or []
            except OSError:
                mgr_bg_tasks = []
        in_prog_cnt = sum(
            1
            for b in backlog_items
            if b.get("status") == "in_progress"
            and (not active_mgr or not b.get("dispatchedManagerId") or b.get("dispatchedManagerId") == active_mgr)
        )
        mgr_running = bool(
            (active_mgr_obj and str(active_mgr_obj.get("runState") or "") == "RUN_STATE_RUNNING")
            or bool(mgr_bg_tasks)
        )
        q_blocked = bool(stats["waitingApprovalCount"] > 0 or stats["blockedCount"] > 0)
        q_busy = bool(
            mgr_running
            or stats["workingCount"] > 0
            or stats["workingClones"] > 0
            or bridge["pendingCount"] > 0
            or q_blocked
        )
        q_reason = (
            f"检测到卡点（待审批 {stats['waitingApprovalCount']} / 阻塞 {stats['blockedCount']}），队列已自动暂缓"
            if q_blocked
            else (
                f"等待总控后台任务结束：{_truncate(str((mgr_bg_tasks[-1] or {}).get('title') or '后台构建/测试'), 44)}"
                if mgr_bg_tasks
                else (
                    "最高管理员正在思考与调度中"
                    if mgr_running or bridge["pendingCount"] > 0
                    else (
                        f"等待当前团队完工（{stats['workingCount']} 位员工、{stats['workingClones']} 个分身工作中）"
                        if (stats["workingCount"] > 0 or stats["workingClones"] > 0)
                        else "总控与蜂群全员已空闲"
                    )
                )
            )
        )
        dispatch_queue = self.get_dispatch_queue_state(
            precomputed_busy=q_busy,
            precomputed_blocked=q_blocked,
            precomputed_reason=q_reason,
            precomputed_in_progress=in_prog_cnt,
        )

        return {
            "generatedAt": utc_now_iso(),
            "pluginName": PLUGIN_NAME,
            "pluginDisplayName": PLUGIN_DISPLAY_NAME,
            "dataDir": str(self.data_dir),
            "stateDir": str(self.state_dir) if self.state_dir else "",
            "activeManagerId": active_mgr or None,
            "activeManager": active_mgr_obj,
            "intakeSession": self.get_intake_session(),
            "managers": managers,
            "hiddenManagerCount": self.get_hidden_manager_count(),
            "bridge": bridge,
            "swarm": swarm_summary,
            "dispatchQueue": dispatch_queue,
            "preferences": prefs,
            "defaultModel": prefs["defaultModel"],
            "defaultModelLabel": prefs["defaultModelLabel"],
            "enforceUniformModel": prefs["enforceUniformModel"],
            "modelLocked": False,
            "knownProjects": known_projects,
            "projectOverlay": role_catalog["projectOverlay"],
            "stats": stats,
            "employees": employees,
            "tasks": tasks,
            "backlogItems": backlog_items,
            "backlogGroups": backlog_groups,
            "backlogTags": role_catalog["backlogTags"],
            "handovers": handovers,
            "tempConsultants": temp_consultants,
            "tempPersonas": list(TEMP_CONSULTANT_PERSONAS.values()),
            "messages": combined_messages,
            "roleTemplates": role_templates,
        }

    def get_employee_detail(
        self,
        *,
        employee_ref: str,
        message_limit: int = 200,
        transcript_limit: int = 40,
    ) -> Dict[str, Any]:
        ref = (employee_ref or "").strip()
        with self._connect() as conn:
            emp_row = self._lookup_employee_row(conn, ref)
            active_mgr = self.get_active_manager_id()
            mgr_row = (
                conn.execute("SELECT * FROM manager_sessions WHERE conversation_id = ?", (active_mgr,)).fetchone()
                if active_mgr
                else None
            )
            active_mgr_tp = str(mgr_row["transcript_path"]) if (mgr_row and mgr_row["transcript_path"]) else None
            active_mgr_ws = str(mgr_row["workspace_path"]) if (mgr_row and mgr_row["workspace_path"]) else ""
            role_templates = self.list_role_templates(active_mgr_ws or None)
            role_map = {r["role_id"]: r for r in role_templates}

            if emp_row:
                emp_id = str(emp_row["id"])
                emp_cid = str(emp_row["conversation_id"])
                emp_names = {
                    emp_id: {
                        "name": str(emp_row["name"]),
                        "roleTitle": str(emp_row["role_title"]),
                        "conversationId": emp_cid,
                        "avatarColor": str(emp_row["avatar_color"]),
                    }
                }
                task_rows = conn.execute(
                    "SELECT * FROM tasks WHERE employee_id = ? ORDER BY updated_at DESC", (emp_id,)
                ).fetchall()
                tasks = [self._row_to_task(r, emp_names) for r in task_rows]
                task_map = {t["id"]: t for t in tasks}

                msg_rows = conn.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM messages WHERE employee_id = ? ORDER BY id DESC LIMIT ?
                    ) sub ORDER BY id ASC
                    """,
                    (emp_id, max(1, message_limit)),
                ).fetchall()
                messages = [self._row_to_message(r, emp_names) for r in msg_rows]

                count_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM messages WHERE employee_id = ?", (emp_id,)
                ).fetchone()
                msg_counts = {emp_id: int(count_row["cnt"])}
                last_msg_map = {emp_id: messages[-1]} if messages else {}
                employee = self._row_to_employee(emp_row, active_mgr, msg_counts, last_msg_map, task_map, role_map=role_map)
                employee.setdefault("model", self.get_default_model())
                employee.setdefault("inSwarm", False)
                employee.setdefault("swarmName", "")
                employee.setdefault("swarmRole", "")
                employee.setdefault("isSwarmHelper", False)
            else:
                employee = None
                tasks = []
                messages = []

        swarm_state = parse_swarm_state(
            active_mgr,
            transcript_path=active_mgr_tp,
            board_limit=message_limit,
            fallback_model=self.get_default_model(),
        )
        swarm_name_target = ref[6:] if ref.startswith("SWARM:") else ref
        matched_sm: Optional[Dict[str, Any]] = None
        for sm in swarm_state["members"]:
            if employee is not None and sm["conversationId"] and sm["conversationId"] == employee["conversationId"]:
                matched_sm = sm
                break
            if employee is None and (
                sm["swarmName"].lower() == swarm_name_target.lower()
                or (sm["conversationId"] and sm["conversationId"] == ref)
            ):
                matched_sm = sm
                break

        if employee is None:
            if matched_sm is None:
                raise ValueError(f"未找到员工：{employee_ref}")
            parent_emp_id = ""
            if matched_sm.get("isClone") and matched_sm.get("cloneParentName"):
                p_name = str(matched_sm["cloneParentName"])
                p_sm = next((m for m in swarm_state["members"] if m["swarmName"].lower() == p_name.lower()), None)
                if p_sm and p_sm.get("conversationId"):
                    with self._connect() as conn:
                        p_row = self._lookup_employee_row(conn, p_sm["conversationId"])
                        parent_emp_id = str(p_row["id"]) if p_row else f"SWARM:{p_name}"
                else:
                    parent_emp_id = f"SWARM:{p_name}"
            employee = self._build_swarm_virtual_employee(
                matched_sm,
                active_mgr=active_mgr or "",
                posts=swarm_state["posts"],
                clone_parent_id=parent_emp_id,
                role_templates=role_templates,
            )
        elif matched_sm is not None:
            employee["inSwarm"] = True
            employee["swarmName"] = matched_sm["swarmName"]
            employee["swarmRole"] = matched_sm["role"]
            employee["isSwarmHelper"] = bool(matched_sm["isHelper"])
            employee["isClone"] = bool(matched_sm.get("isClone"))
            employee["cloneParentName"] = str(matched_sm.get("cloneParentName") or "")
            employee["workspaceMode"] = str(matched_sm.get("workspaceMode") or employee.get("workspaceMode") or "inherit")
            employee["currentActivity"] = str(matched_sm.get("currentActivity") or "")
            employee["model"] = matched_sm["model"]
            if matched_sm["killed"]:
                employee["status"] = "dismissed"
            if matched_sm["transcriptPath"] and not employee.get("transcriptPath"):
                employee["transcriptPath"] = matched_sm["transcriptPath"]
                employee["transcriptAvailable"] = True

        if matched_sm is not None:
            low_name = matched_sm["swarmName"].lower()
            name_map = {
                m["swarmName"].lower(): (
                    employee
                    if m["swarmName"].lower() == low_name
                    else self._build_swarm_virtual_employee(
                        m, active_mgr=active_mgr or "", posts=[], role_templates=role_templates
                    )
                )
                for m in swarm_state["members"]
            }
            seen_keys = {_normalize_text_key(m["content"]) for m in messages}
            for post in swarm_state["posts"]:
                if not (
                    post["agent"].lower() == low_name
                    or low_name in post["mentions"]
                    or "all" in post["mentions"]
                ):
                    continue
                if _normalize_text_key(post["text"]) in seen_keys:
                    continue
                messages.append(
                    self._swarm_post_to_message(
                        post,
                        active_mgr=active_mgr or "",
                        swarm_name_to_emp=name_map,
                    )
                )
            messages = sorted(messages, key=lambda m: str(m.get("createdAt") or ""))[-max(1, message_limit) :]

        tpath = discover_transcript_path(employee.get("conversationId") or "", employee.get("transcriptPath"))
        transcript = parse_transcript_activity(tpath, limit=transcript_limit)

        return {
            "generatedAt": utc_now_iso(),
            "employee": employee,
            "tasks": tasks,
            "messages": messages,
            "transcript": transcript,
        }
