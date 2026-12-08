#!/usr/bin/env python3
"""Universal AI Team Manager MCP Server (Stdio JSON-RPC 2.0 + MCP App)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from team_store import (  # noqa: E402
    PLUGIN_DISPLAY_NAME,
    PLUGIN_NAME,
    TeamStore,
    VALID_BACKLOG_STATUSES,
    VALID_DIRECTIONS,
    VALID_EMPLOYEE_STATUSES,
    VALID_PRIORITIES,
    VALID_TASK_STATUSES,
    VALID_WORKSPACES,
    resolve_data_dir,
)

APP_URI = "ui://agent-team/console.html"
SERVER_NAME = PLUGIN_NAME
SERVER_VERSION = "1.1.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SDK_PLACEHOLDER = "/*__MCP_EXT_APPS_SDK__*/"


class TeamMcpServer:
    """Zero-dependency Stdio JSON-RPC 2.0 MCP Server + MCP App resource provider."""

    def __init__(
        self,
        store: TeamStore,
        ui_html_path: Path,
        sdk_js_path: Optional[Path] = None,
    ) -> None:
        self.store = store
        self.ui_html_path = ui_html_path
        self.sdk_js_path = sdk_js_path

    def _send(self, payload: Dict[str, Any]) -> None:
        line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        buf = getattr(sys.stdout, "buffer", None)
        if buf is not None:
            buf.write(line)
            buf.flush()
        else:
            sys.stdout.write(line.decode("utf-8"))
            sys.stdout.flush()

    def _result(self, req_id: Any, result: Dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _error(self, req_id: Any, code: int, message: str) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    def _read_assembled_html(self) -> str:
        html_path = Path(os.environ.get("AGENT_TEAM_APP_HTML") or str(self.ui_html_path))
        html_text = html_path.read_text(encoding="utf-8")
        if SDK_PLACEHOLDER in html_text:
            sdk_path = self.sdk_js_path or (html_path.parent / "vendor" / "ext-apps.min.js")
            if sdk_path.is_file():
                sdk_code = sdk_path.read_text(encoding="utf-8")
                html_text = html_text.replace(SDK_PLACEHOLDER, sdk_code, 1)
        return html_text

    def _tool_definitions(self) -> List[Dict[str, Any]]:
        pane_meta = {
            "ui": {"resourceUri": APP_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": PLUGIN_DISPLAY_NAME},
                    {"type": "global", "title": PLUGIN_DISPLAY_NAME},
                ]
            },
        }
        app_only = {"ui": {"visibility": ["app"]}}
        model_only = {"ui": {"visibility": ["model"]}}
        read_only_ann = {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }

        return [
            {
                "name": "open_team_board",
                "title": "AI 团队控制台",
                "description": (
                    "打开或刷新通用 AI 团队控制台（侧边栏与全局页），"
                    "可视化展示最高管理员直聊、蜂群员工与并行分身树、跨项目需求池、任务看板、岗位模板与模型设置。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "manager_conversation_id": {
                            "type": "string",
                            "description": "可选：指定最高管理员会话 ID，省略时默认显示当前活跃总控。",
                        }
                    },
                },
                "annotations": read_only_ann,
                "_meta": pane_meta,
            },
            {
                "name": "init_manager_session",
                "title": "初始化最高管理员会话",
                "description": (
                    "将当前主会话登记为 AI 团队最高管理员会话，返回当前在岗员工、"
                    "历史前任管理员档案及当前工作区生效的岗位模板。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "conversation_id": {"type": "string", "description": "当前最高管理员主会话 Conversation ID（必填）。"},
                        "title": {"type": "string", "description": "可选：团队或总控标题。"},
                        "workspace_path": {"type": "string", "description": "可选：当前工作区绝对路径。"},
                    },
                    "required": ["conversation_id"],
                },
                "_meta": model_only,
            },
            {
                "name": "list_role_templates",
                "title": "查看当前生效的岗位模板",
                "description": (
                    "列出当前生效的研发与审查岗位模板（合并内置通用模板、用户自定义岗位以及项目 `.agents/team-roles.json` 专属配置）。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workspace_path": {
                            "type": "string",
                            "description": "可选：目标项目工作区路径，用于加载该项目专属 `.agents/team-roles.json`。",
                        }
                    },
                },
                "annotations": read_only_ann,
                "_meta": model_only,
            },
            {
                "name": "register_employee",
                "title": "新员工入职建档",
                "description": "在使用子智能体（非蜂群）模式创建员工会话后登记到团队花名册并记录首条任务单。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "conversation_id": {"type": "string"},
                        "name": {"type": "string"},
                        "role_id": {"type": "string"},
                        "role_title": {"type": "string"},
                        "department": {"type": "string"},
                        "manager_conversation_id": {"type": "string"},
                        "workspace_mode": {"type": "string", "enum": list(VALID_WORKSPACES)},
                        "responsibilities": {"type": "string"},
                        "initial_task_title": {"type": "string"},
                        "initial_prompt": {"type": "string"},
                        "priority": {"type": "string", "enum": list(VALID_PRIORITIES)},
                    },
                    "required": ["conversation_id", "name"],
                },
                "_meta": model_only,
            },
            {
                "name": "assign_task",
                "title": "向在岗员工派发或更新任务",
                "description": "为已有员工创建新任务单或更新指定 task_id，并记录最高管理员下发的任务指令。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "employee_ref": {"type": "string"},
                        "title": {"type": "string"},
                        "prompt": {"type": "string"},
                        "priority": {"type": "string", "enum": list(VALID_PRIORITIES)},
                        "task_id": {"type": "string"},
                    },
                    "required": ["employee_ref", "title"],
                },
                "_meta": model_only,
            },
            {
                "name": "record_employee_update",
                "title": "记录员工汇报、审批或验收结论",
                "description": "更新员工与当前任务状态，并可补充最高管理员审核意见或对话记录。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "employee_ref": {"type": "string"},
                        "employee_status": {"type": "string", "enum": list(VALID_EMPLOYEE_STATUSES)},
                        "task_id": {"type": "string"},
                        "task_status": {"type": "string", "enum": list(VALID_TASK_STATUSES)},
                        "report_content": {"type": "string"},
                        "review_notes": {"type": "string"},
                        "direction": {"type": "string", "enum": list(VALID_DIRECTIONS)},
                    },
                    "required": ["employee_ref"],
                },
                "_meta": model_only,
            },
            {
                "name": "update_employee",
                "title": "变更员工状态、调岗或离职归档",
                "description": "修改员工在岗状态、姓名、岗位、部门或职责说明。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "employee_ref": {"type": "string"},
                        "status": {"type": "string", "enum": list(VALID_EMPLOYEE_STATUSES)},
                        "name": {"type": "string"},
                        "role_title": {"type": "string"},
                        "department": {"type": "string"},
                        "responsibilities": {"type": "string"},
                        "workspace_mode": {"type": "string", "enum": list(VALID_WORKSPACES)},
                        "note": {"type": "string"},
                    },
                    "required": ["employee_ref"],
                },
                "_meta": model_only,
            },
            {
                "name": "get_team_overview",
                "title": "查询团队全景或单个员工详情",
                "description": "查看全体员工花名册、任务进度、开放需求单与近期沟通摘要；传入 employee_ref 查看单人完整详情。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "employee_ref": {"type": "string"},
                        "include_dismissed": {"type": "boolean"},
                    },
                },
                "annotations": read_only_ann,
                "_meta": model_only,
            },
            {
                "name": "list_backlog",
                "title": "查询跨项目需求池列表",
                "description": "只读查询搁置到需求池（任务池）中的所有需求单（REQ-xxx）及分组概览，支持按状态、分组、项目、标签或关键词筛选。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string", "description": "all / open / backlog / ready / in_progress / done / archived"},
                        "group": {"type": "string", "description": "可选：按所属分组名称筛选（传 __ungrouped__ 仅看未分组）。"},
                        "tag": {"type": "string"},
                        "project": {"type": "string", "description": "可选：按所属项目名称或路径筛选。"},
                        "query": {"type": "string"},
                        "include_archived": {"type": "boolean"},
                    },
                },
                "annotations": read_only_ann,
                "_meta": model_only,
            },
            {
                "name": "get_backlog_item",
                "title": "读取单条需求单详情",
                "description": "只读获取指定需求单（如 REQ-001）的完整需求正文、所属分组、关联项目、标签、备注与状态。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "item_id": {"type": "string", "description": "需求单编号，例如 REQ-001。"},
                    },
                    "required": ["item_id"],
                },
                "annotations": read_only_ann,
                "_meta": model_only,
            },
            {
                "name": "create_backlog_item",
                "title": "新建需求单并存入需求池",
                "description": "当用户提出暂不立即实施的功能需求时调用，自动分配 REQ-xxx 编号并持久化保存，支持归入指定分组（不存在则自动建组）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "priority": {"type": "string", "enum": list(VALID_PRIORITIES)},
                        "status": {"type": "string", "enum": list(VALID_BACKLOG_STATUSES)},
                        "group_name": {"type": "string", "description": "可选：需求分组名称，如「渲染管线 v0.2」；留空表示未分组。"},
                        "project_name": {"type": "string"},
                        "workspace_path": {"type": "string"},
                        "notes": {"type": "string"},
                        "source_manager_id": {"type": "string"},
                    },
                    "required": ["title"],
                },
                "_meta": model_only,
            },
            {
                "name": "update_backlog_item",
                "title": "更新需求池需求单状态、分组或内容",
                "description": "更新需求池中已有需求单（REQ-xxx）的状态、所属分组（传空字符串移出分组）、优先级、所属项目、正文或备注。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "item_id": {"type": "string"},
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "priority": {"type": "string", "enum": list(VALID_PRIORITIES)},
                        "status": {"type": "string", "enum": list(VALID_BACKLOG_STATUSES)},
                        "group_name": {"type": "string", "description": "可选：变更所属分组名称；传空字符串表示移出分组。"},
                        "project_name": {"type": "string"},
                        "workspace_path": {"type": "string"},
                        "notes": {"type": "string"},
                    },
                    "required": ["item_id"],
                },
                "_meta": model_only,
            },
            # --- App-only tools for the MCP App UI ---
            {
                "name": "ui_get_dashboard",
                "title": "拉取团队看板数据",
                "description": "供控制台轮询最新花名册、任务单、需求池、项目列表、岗位模板与设置。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "include_dismissed": {"type": "boolean"},
                        "message_limit": {"type": "integer"},
                    },
                },
                "_meta": app_only,
            },
            {
                "name": "ui_get_employee_detail",
                "title": "拉取员工对话与实时轨迹",
                "description": "加载指定员工或并行分身的完整对话及 transcript.jsonl 实时活动。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "employee_ref": {"type": "string"},
                        "message_limit": {"type": "integer"},
                        "transcript_limit": {"type": "integer"},
                    },
                    "required": ["employee_ref"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_update_task",
                "title": "更新任务状态或批注",
                "description": "在控制台中更新任务状态、优先级或添加批注。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string"},
                        "status": {"type": "string", "enum": list(VALID_TASK_STATUSES)},
                        "priority": {"type": "string", "enum": list(VALID_PRIORITIES)},
                        "boss_notes": {"type": "string"},
                    },
                    "required": ["task_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_update_employee",
                "title": "在控制台更新员工状态",
                "description": "在控制台中归档或恢复员工状态。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "employee_ref": {"type": "string"},
                        "status": {"type": "string", "enum": list(VALID_EMPLOYEE_STATUSES)},
                        "note": {"type": "string"},
                    },
                    "required": ["employee_ref"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_get_manager_chat",
                "title": "拉取最高管理员直聊对话流",
                "description": "拉取直聊记录、实时工作活动与桥接状态。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "manager_conversation_id": {"type": "string"},
                        "message_limit": {"type": "integer"},
                        "transcript_limit": {"type": "integer"},
                    },
                },
                "_meta": app_only,
            },
            {
                "name": "ui_send_manager_message",
                "title": "直接向最高管理员发送消息",
                "description": "向最高管理员发送直聊消息，支持指定模型、目标项目与新建总控会话。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string"},
                        "model": {"type": "string"},
                        "manager_conversation_id": {"type": "string"},
                        "start_new": {"type": "boolean"},
                        "title": {"type": "string"},
                        "workspace_path": {"type": "string"},
                        "project_id": {"type": "string"},
                    },
                    "required": ["content"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_retry_outbox_message",
                "title": "重试发送直聊消息",
                "description": "重新投递失败的最高管理员直聊消息。",
                "inputSchema": {
                    "type": "object",
                    "properties": {"outbox_id": {"type": "integer"}},
                    "required": ["outbox_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_cancel_outbox_message",
                "title": "撤回未投递的直聊消息",
                "description": "取消处于待投递或失败状态的直聊消息。",
                "inputSchema": {
                    "type": "object",
                    "properties": {"outbox_id": {"type": "integer"}},
                    "required": ["outbox_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_select_manager_session",
                "title": "切换活跃最高管理员会话",
                "description": "将指定的历史或现有最高管理员会话切换为当前直聊目标。",
                "inputSchema": {
                    "type": "object",
                    "properties": {"conversation_id": {"type": "string"}},
                    "required": ["conversation_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_remove_manager_session",
                "title": "清理或删除单个总控会话",
                "description": "从列表移出并加入隐藏名单防复活；delete_remote=true 时同步排队删除原对话。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "conversation_id": {"type": "string"},
                        "delete_remote": {"type": "boolean"},
                    },
                    "required": ["conversation_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_clear_inactive_managers",
                "title": "批量清理非当前历史总控会话",
                "description": "保留当前活跃总控，其余历史总控移出列表并加入隐藏名单。",
                "inputSchema": {"type": "object", "properties": {}},
                "_meta": app_only,
            },
            {
                "name": "ui_restore_hidden_managers",
                "title": "恢复已隐藏的历史总控会话",
                "description": "清空隐藏名单并重新扫描本机历史总控会话。",
                "inputSchema": {"type": "object", "properties": {}},
                "_meta": app_only,
            },
            {
                "name": "ui_set_preferences",
                "title": "更新插件全局设置",
                "description": "保存默认模型、统一模型开关、改码前报批、并行分身开关、默认工作区与总控默认标题。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "default_model": {"type": "string"},
                        "enforce_uniform_model": {"type": "boolean"},
                        "require_approval_before_edit": {"type": "boolean"},
                        "enable_parallel_clones": {"type": "boolean"},
                        "default_workspace_path": {"type": "string"},
                        "default_manager_title": {"type": "string"},
                    },
                },
                "_meta": app_only,
            },
            {
                "name": "ui_upsert_custom_role",
                "title": "新增或修改全局自定义岗位模板",
                "description": "在用户全局配置中创建或覆盖一个自定义岗位模板。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "role_id": {"type": "string"},
                        "role_title": {"type": "string"},
                        "department": {"type": "string"},
                        "color": {"type": "string"},
                        "short_code": {"type": "string"},
                        "writable": {"type": "boolean"},
                        "default_workspace": {"type": "string", "enum": list(VALID_WORKSPACES)},
                        "prefixes": {"type": "array", "items": {"type": "string"}},
                        "suggested_names": {"type": "array", "items": {"type": "string"}},
                        "responsibilities": {"type": "string"},
                        "system_prompt": {"type": "string"},
                    },
                    "required": ["role_id", "role_title"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_delete_custom_role",
                "title": "删除全局自定义岗位模板",
                "description": "删除用户创建的自定义岗位模板（不影响内置模板和项目专属配置）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {"role_id": {"type": "string"}},
                    "required": ["role_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_export_state",
                "title": "导出可迁移配置与需求池 JSON",
                "description": "导出全局设置、自定义岗位模板、跨项目需求池与隐藏总控名单，用于换机/跨账号迁移备份。",
                "inputSchema": {"type": "object", "properties": {}},
                "_meta": app_only,
            },
            {
                "name": "ui_import_state",
                "title": "导入配置与需求池备份 JSON",
                "description": "从导出的 JSON 备份恢复或合并全局设置、自定义岗位、需求池与隐藏名单。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "bundle": {"type": "object"},
                        "json_text": {"type": "string"},
                        "merge": {"type": "boolean"},
                    },
                },
                "_meta": app_only,
            },
            {
                "name": "ui_open_local_file",
                "title": "用系统默认应用打开本地文件",
                "description": "在受管项目工作区或 Antigravity 会话产物白名单内直接打开本地文件或高亮显示。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "reveal": {"type": "boolean"},
                    },
                    "required": ["path"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_read_local_file",
                "title": "快速预览本地文本/代码文件",
                "description": "在受信任白名单目录内读取有界行范围的文本、Markdown 或源码内容。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer"},
                        "max_lines": {"type": "integer"},
                    },
                    "required": ["path"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_create_backlog_item",
                "title": "在控制台新建需求单",
                "description": "创建一条需求单存入跨项目需求池（支持归入分组）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "priority": {"type": "string", "enum": list(VALID_PRIORITIES)},
                        "status": {"type": "string", "enum": list(VALID_BACKLOG_STATUSES)},
                        "group_name": {"type": "string"},
                        "project_name": {"type": "string"},
                        "workspace_path": {"type": "string"},
                        "notes": {"type": "string"},
                        "source_manager_id": {"type": "string"},
                    },
                    "required": ["title"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_update_backlog_item",
                "title": "在控制台更新需求单",
                "description": "更新需求单的标题、详情、分组、项目、标签、优先级、状态或备注。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "item_id": {"type": "string"},
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "priority": {"type": "string", "enum": list(VALID_PRIORITIES)},
                        "status": {"type": "string", "enum": list(VALID_BACKLOG_STATUSES)},
                        "group_name": {"type": "string"},
                        "project_name": {"type": "string"},
                        "workspace_path": {"type": "string"},
                        "notes": {"type": "string"},
                    },
                    "required": ["item_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_delete_backlog_item",
                "title": "从需求池删除需求单",
                "description": "删除指定需求单。",
                "inputSchema": {
                    "type": "object",
                    "properties": {"item_id": {"type": "string"}},
                    "required": ["item_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_dispatch_backlog_item",
                "title": "将需求单派发给最高管理员推进",
                "description": "将指定需求单打包发送给最高管理员并将需求单状态更新为 in_progress。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "item_id": {"type": "string"},
                        "extra_instruction": {"type": "string"},
                        "manager_conversation_id": {"type": "string"},
                        "start_new": {"type": "boolean"},
                    },
                    "required": ["item_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_upsert_backlog_group",
                "title": "新建或编辑需求池分组",
                "description": "创建、重命名或修改需求池分组的简介与主题色。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "old_name": {"type": "string"},
                        "description": {"type": "string"},
                        "color": {"type": "string"},
                    },
                    "required": ["name"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_delete_backlog_group",
                "title": "解散需求池分组",
                "description": "解散指定分组并将组内需求单安全退回「未分组」（不删除任何需求单）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                    "required": ["name"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_batch_assign_backlog_group",
                "title": "批量将需求单移入或移出分组",
                "description": "将多条 REQ-xxx 需求单一次性归入指定分组（group_name 为空时批量移出分组）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "item_ids": {"type": "array", "items": {"type": "string"}},
                        "group_name": {"type": "string"},
                    },
                    "required": ["item_ids"],
                },
                "_meta": app_only,
            },
            {
                "name": "ui_dispatch_backlog_group",
                "title": "将整个分组的待启动需求批量派发给管理员",
                "description": "打包指定分组下所有处于待启动状态的需求单发送给最高管理员并置为 in_progress。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "group_name": {"type": "string"},
                        "extra_instruction": {"type": "string"},
                        "manager_conversation_id": {"type": "string"},
                        "start_new": {"type": "boolean"},
                    },
                    "required": ["group_name"],
                },
                "_meta": app_only,
            },
        ]

    def _call_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name == "open_team_board":
            mgr_cid = args.get("manager_conversation_id")
            dashboard = self.store.get_dashboard(
                manager_conversation_id=mgr_cid,
                include_dismissed=True,
                message_limit=80,
            )
            dashboard["managerChat"] = self.store.get_manager_chat(
                manager_conversation_id=mgr_cid,
                message_limit=60,
                transcript_limit=20,
            )
            stats = dashboard["stats"]
            summary = (
                f"AI 团队控制台已就绪：在岗员工 {stats['activeEmployees']} 人"
                f"（工作中 {stats['workingCount']} / 待审批 {stats['waitingApprovalCount']} / 阻塞 {stats['blockedCount']}），"
                f"待排需求 {stats['backlogOpenCount']} 条，累计消息 {stats['totalMessages']} 条。"
            )
            return {
                "content": [{"type": "text", "text": summary}],
                "structuredContent": dashboard,
            }

        if name == "init_manager_session":
            data = self.store.init_manager_session(
                conversation_id=str(args.get("conversation_id", "")),
                title=args.get("title"),
                workspace_path=args.get("workspace_path"),
            )
            cur_cnt = len(data["currentManagerEmployees"])
            prev_cnt = len(data["previousSessionEmployees"])
            text = (
                f"已登记最高管理员会话（{data['managerConversationId']}）。"
                f"本会话在岗员工 {cur_cnt} 人，前任管理员历史档案 {prev_cnt} 人，当前生效岗位模板 {len(data['roleTemplates'])} 套。"
            )
            return {
                "content": [{"type": "text", "text": text + "\n" + json.dumps(data, ensure_ascii=False, indent=2)}],
                "structuredContent": data,
            }

        if name == "list_role_templates":
            catalog = self.store.get_role_catalog(args.get("workspace_path"))
            templates = catalog["roles"]
            overlay = catalog["projectOverlay"]
            header = (
                f"当前生效岗位模板（已加载项目专属配置：{overlay['projectName']} · {overlay['configPath']}）："
                if overlay.get("active")
                else "当前生效岗位模板（通用内置 + 自定义）："
            )
            lines = [
                f"- `{t['role_id']}` [{t.get('source', 'builtin')}] | **{t['role_title']}**（{t['department']}，前缀 `{','.join(t.get('prefixes', [])[:3])}`，{'可写' if t['writable'] else '只读'}）：{t['responsibilities']}"
                for t in templates
            ]
            return {
                "content": [{"type": "text", "text": header + "\n" + "\n".join(lines)}],
                "structuredContent": catalog,
            }

        if name == "register_employee":
            data = self.store.register_employee(
                conversation_id=str(args.get("conversation_id", "")),
                name=str(args.get("name", "")),
                role_title=args.get("role_title"),
                role_id=args.get("role_id"),
                department=args.get("department"),
                manager_conversation_id=args.get("manager_conversation_id"),
                workspace_mode=str(args.get("workspace_mode") or "inherit"),
                responsibilities=args.get("responsibilities"),
                initial_task_title=args.get("initial_task_title"),
                initial_prompt=args.get("initial_prompt"),
                priority=str(args.get("priority") or "normal"),
            )
            emp = data["employee"]
            task = data["task"]
            task_note = f"，关联任务 `{task['id']}`（{task['title']}）" if task else ""
            text = (
                f"员工已入职建档：`{emp['id']}` {emp['name']}（{emp['roleTitle']} / {emp['department']}），"
                f"会话 `conversation://{emp['conversationId']}`{task_note}。"
            )
            return {"content": [{"type": "text", "text": text}], "structuredContent": data}

        if name == "assign_task":
            data = self.store.assign_task(
                employee_ref=str(args.get("employee_ref", "")),
                title=str(args.get("title", "")),
                prompt=str(args.get("prompt") or ""),
                priority=str(args.get("priority") or "normal"),
                task_id=args.get("task_id"),
            )
            task = data["task"]
            emp = data["employee"]
            text = f"已派发任务 `{task['id']}`（{task['title']}）给 {emp['id']} {emp['name']}，当前员工状态：`{emp['status']}`。"
            return {"content": [{"type": "text", "text": text}], "structuredContent": data}

        if name == "record_employee_update":
            data = self.store.record_employee_update(
                employee_ref=str(args.get("employee_ref", "")),
                employee_status=args.get("employee_status"),
                task_id=args.get("task_id"),
                task_status=args.get("task_status"),
                report_content=args.get("report_content"),
                review_notes=args.get("review_notes"),
                direction=str(args.get("direction") or "employee_to_manager"),
            )
            emp = data["employee"]
            task = data["task"]
            task_note = f"，任务 `{task['id']}` 状态 `{task['status']}`" if task else ""
            text = f"已更新 {emp['id']} {emp['name']} 状态为 `{emp['status']}`{task_note}。"
            return {"content": [{"type": "text", "text": text}], "structuredContent": data}

        if name == "update_employee":
            data = self.store.update_employee(
                employee_ref=str(args.get("employee_ref", "")),
                status=args.get("status"),
                name=args.get("name"),
                role_title=args.get("role_title"),
                department=args.get("department"),
                responsibilities=args.get("responsibilities"),
                workspace_mode=args.get("workspace_mode"),
                note=args.get("note"),
            )
            emp = data["employee"]
            text = f"已更新员工档案：`{emp['id']}` {emp['name']}（{emp['roleTitle']}），状态 `{emp['status']}`。"
            return {"content": [{"type": "text", "text": text}], "structuredContent": data}

        if name == "get_team_overview":
            emp_ref = (args.get("employee_ref") or "").strip()
            if emp_ref:
                detail = self.store.get_employee_detail(employee_ref=emp_ref)
                return {
                    "content": [{"type": "text", "text": json.dumps(detail, ensure_ascii=False, indent=2)}],
                    "structuredContent": detail,
                }
            include_dismissed = bool(args.get("include_dismissed", True))
            dashboard = self.store.get_dashboard(include_dismissed=include_dismissed, message_limit=60)
            compact = {
                "activeManagerId": dashboard["activeManagerId"],
                "bridge": dashboard["bridge"],
                "swarm": dashboard["swarm"],
                "preferences": dashboard["preferences"],
                "projectOverlay": dashboard["projectOverlay"],
                "stats": dashboard["stats"],
                "employees": dashboard["employees"],
                "tasks": dashboard["tasks"],
                "openBacklog": [
                    {
                        "id": b["id"],
                        "title": b["title"],
                        "priority": b["priority"],
                        "status": b["status"],
                        "groupName": b.get("groupName") or "",
                        "projectName": b["projectName"],
                        "tags": b["tags"],
                    }
                    for b in dashboard.get("backlogItems", [])
                    if b["status"] in ("backlog", "ready", "in_progress")
                ][:20],
                "backlogGroups": dashboard.get("backlogGroups", []),
                "recentMessages": dashboard["messages"][-20:],
            }
            return {
                "content": [{"type": "text", "text": json.dumps(compact, ensure_ascii=False, indent=2)}],
                "structuredContent": compact,
            }

        if name == "list_backlog":
            items = self.store.list_backlog_items(
                status=args.get("status"),
                tag=args.get("tag"),
                project=args.get("project"),
                group=args.get("group"),
                query=args.get("query"),
                include_archived=bool(args.get("include_archived", False)),
            )
            groups = self.store.list_backlog_groups()
            if not items:
                text = "当前需求池为空（或无匹配条件的需求单）。"
            else:
                lines = [
                    f"- `{b['id']}` [{b['status']} / {b['priority']}]"
                    + (f" 【{b['groupName']}】" if b.get("groupName") else "")
                    + (f" [{b['projectName']}]" if b.get("projectName") else "")
                    + f" **{b['title']}**"
                    + (f"（{' / '.join(b['tags'])}）" if b["tags"] else "")
                    for b in items
                ]
                grp_hint = f"（当前共 {len(groups)} 个分组）" if groups else ""
                text = f"需求池共 {len(items)} 条需求单{grp_hint}：\n" + "\n".join(lines)
            return {
                "content": [{"type": "text", "text": text}],
                "structuredContent": {"items": items, "groups": groups, "count": len(items)},
            }

        if name == "get_backlog_item":
            item = self.store.get_backlog_item(str(args.get("item_id", "")))
            return {
                "content": [{"type": "text", "text": json.dumps(item, ensure_ascii=False, indent=2)}],
                "structuredContent": {"item": item},
            }

        if name == "create_backlog_item":
            data = self.store.create_backlog_item(
                title=str(args.get("title", "")),
                description=str(args.get("description") or ""),
                tags=args.get("tags"),
                priority=str(args.get("priority") or "normal"),
                status=str(args.get("status") or "backlog"),
                group_name=str(args.get("group_name") or ""),
                project_name=str(args.get("project_name") or ""),
                workspace_path=str(args.get("workspace_path") or ""),
                source_manager_id=str(args.get("source_manager_id") or ""),
                notes=str(args.get("notes") or ""),
            )
            b = data["item"]
            grp_note = f"，分组「{b['groupName']}」" if b.get("groupName") else ""
            text = f"已存入需求池：`{b['id']}`《{b['title']}》（优先级 `{b['priority']}`，状态 `{b['status']}`{grp_note}）。"
            return {"content": [{"type": "text", "text": text}], "structuredContent": data}

        if name == "update_backlog_item":
            data = self.store.update_backlog_item(
                str(args.get("item_id", "")),
                title=args.get("title"),
                description=args.get("description"),
                tags=args.get("tags"),
                priority=args.get("priority"),
                status=args.get("status"),
                group_name=args["group_name"] if "group_name" in args else None,
                project_name=args.get("project_name"),
                workspace_path=args.get("workspace_path"),
                notes=args.get("notes"),
            )
            b = data["item"]
            grp_note = f"，分组「{b['groupName']}」" if b.get("groupName") else ""
            text = f"已更新需求单 `{b['id']}`《{b['title']}》：状态 `{b['status']}`，优先级 `{b['priority']}`{grp_note}。"
            return {"content": [{"type": "text", "text": text}], "structuredContent": data}

        # --- App-only handlers ---
        if name == "ui_get_dashboard":
            dashboard = self.store.get_dashboard(
                include_dismissed=bool(args.get("include_dismissed", True)),
                message_limit=int(args.get("message_limit") or 160),
            )
            return {"content": [{"type": "text", "text": "ok"}], "structuredContent": dashboard}

        if name == "ui_get_employee_detail":
            detail = self.store.get_employee_detail(
                employee_ref=str(args.get("employee_ref", "")),
                message_limit=int(args.get("message_limit") or 200),
                transcript_limit=int(args.get("transcript_limit") or 40),
            )
            return {"content": [{"type": "text", "text": "ok"}], "structuredContent": detail}

        if name == "ui_update_task":
            data = self.store.update_task(
                task_id=str(args.get("task_id", "")),
                status=args.get("status"),
                priority=args.get("priority"),
                boss_notes=args.get("boss_notes"),
            )
            return {"content": [{"type": "text", "text": "ok"}], "structuredContent": data}

        if name == "ui_update_employee":
            data = self.store.update_employee(
                employee_ref=str(args.get("employee_ref", "")),
                status=args.get("status"),
                note=args.get("note"),
            )
            return {"content": [{"type": "text", "text": "ok"}], "structuredContent": data}

        if name == "ui_get_manager_chat":
            chat = self.store.get_manager_chat(
                manager_conversation_id=args.get("manager_conversation_id"),
                message_limit=int(args.get("message_limit") or 120),
                transcript_limit=int(args.get("transcript_limit") or 40),
            )
            return {"content": [{"type": "text", "text": "ok"}], "structuredContent": chat}

        if name == "ui_send_manager_message":
            enqueued = self.store.enqueue_boss_message(
                content=str(args.get("content", "")),
                model=args.get("model") if "model" in args else None,
                target_manager_id=args.get("manager_conversation_id"),
                start_new=bool(args.get("start_new", False)),
                title=str(args.get("title") or ""),
                workspace_path=str(args.get("workspace_path") or ""),
                project_id=str(args.get("project_id") or ""),
            )
            chat = self.store.get_manager_chat(
                manager_conversation_id=None if args.get("start_new") else args.get("manager_conversation_id"),
                message_limit=120,
                transcript_limit=40,
            )
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"outboxItem": enqueued["outboxItem"], "managerChat": chat},
            }

        if name == "ui_retry_outbox_message":
            retried = self.store.retry_outbox_item(int(args.get("outbox_id", 0)))
            chat = self.store.get_manager_chat(message_limit=120, transcript_limit=40)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"outboxItem": retried["outboxItem"], "managerChat": chat},
            }

        if name == "ui_cancel_outbox_message":
            cancelled = self.store.cancel_outbox_item(int(args.get("outbox_id", 0)))
            chat = self.store.get_manager_chat(message_limit=120, transcript_limit=40)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"outboxItem": cancelled["outboxItem"], "managerChat": chat},
            }

        if name == "ui_select_manager_session":
            selected = self.store.select_manager_session(str(args.get("conversation_id", "")))
            dashboard = self.store.get_dashboard(
                manager_conversation_id=selected["manager"]["conversationId"],
                include_dismissed=True,
                message_limit=160,
            )
            chat = self.store.get_manager_chat(
                manager_conversation_id=selected["manager"]["conversationId"],
                message_limit=120,
                transcript_limit=40,
            )
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {
                    "manager": selected["manager"],
                    "dashboard": dashboard,
                    "managerChat": chat,
                },
            }

        if name == "ui_remove_manager_session":
            res = self.store.remove_manager_session(
                str(args.get("conversation_id", "")),
                delete_remote=bool(args.get("delete_remote", False)),
            )
            next_mgr = res.get("activeManagerId")
            dashboard = self.store.get_dashboard(
                manager_conversation_id=next_mgr,
                include_dismissed=True,
                message_limit=160,
            )
            chat = self.store.get_manager_chat(
                manager_conversation_id=next_mgr,
                message_limit=120,
                transcript_limit=40,
            )
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"result": res, "dashboard": dashboard, "managerChat": chat},
            }

        if name == "ui_clear_inactive_managers":
            res = self.store.clear_inactive_manager_sessions()
            dashboard = self.store.get_dashboard(include_dismissed=True, message_limit=160)
            chat = self.store.get_manager_chat(message_limit=120, transcript_limit=40)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"result": res, "dashboard": dashboard, "managerChat": chat},
            }

        if name == "ui_restore_hidden_managers":
            res = self.store.restore_hidden_manager_sessions()
            dashboard = self.store.get_dashboard(include_dismissed=True, message_limit=160)
            chat = self.store.get_manager_chat(message_limit=120, transcript_limit=40)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"result": res, "dashboard": dashboard, "managerChat": chat},
            }

        if name == "ui_set_preferences":
            prefs = self.store.update_preferences(
                default_model=args["default_model"] if "default_model" in args else None,
                enforce_uniform_model=args["enforce_uniform_model"] if "enforce_uniform_model" in args else None,
                require_approval_before_edit=args["require_approval_before_edit"] if "require_approval_before_edit" in args else None,
                enable_parallel_clones=args["enable_parallel_clones"] if "enable_parallel_clones" in args else None,
                default_workspace_path=args["default_workspace_path"] if "default_workspace_path" in args else None,
                default_manager_title=args["default_manager_title"] if "default_manager_title" in args else None,
            )
            dashboard = self.store.get_dashboard(include_dismissed=True, message_limit=160)
            chat = self.store.get_manager_chat(message_limit=120, transcript_limit=40)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {
                    "preferences": prefs,
                    "defaultModel": prefs["defaultModel"],
                    "defaultModelLabel": prefs["defaultModelLabel"],
                    "dashboard": dashboard,
                    "managerChat": chat,
                },
            }

        if name == "ui_upsert_custom_role":
            res = self.store.upsert_custom_role(
                role_id=str(args.get("role_id", "")),
                role_title=str(args.get("role_title", "")),
                department=str(args.get("department") or "专项小组"),
                color=str(args.get("color") or ""),
                short_code=str(args.get("short_code") or ""),
                writable=bool(args.get("writable", True)),
                default_workspace=str(args.get("default_workspace") or "inherit"),
                prefixes=args.get("prefixes"),
                suggested_names=args.get("suggested_names"),
                responsibilities=str(args.get("responsibilities") or ""),
                system_prompt=str(args.get("system_prompt") or ""),
            )
            dashboard = self.store.get_dashboard(include_dismissed=True, message_limit=160)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"role": res["role"], "dashboard": dashboard},
            }

        if name == "ui_delete_custom_role":
            res = self.store.delete_custom_role(str(args.get("role_id", "")))
            dashboard = self.store.get_dashboard(include_dismissed=True, message_limit=160)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"result": res, "dashboard": dashboard},
            }

        if name == "ui_export_state":
            bundle = self.store.export_portable_state()
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {
                    "bundle": bundle,
                    "jsonText": json.dumps(bundle, ensure_ascii=False, indent=2),
                },
            }

        if name == "ui_import_state":
            bundle = args.get("bundle")
            if not isinstance(bundle, dict):
                raw_text = str(args.get("json_text") or "").strip()
                if not raw_text:
                    raise ValueError("请粘贴有效的备份 JSON 内容。")
                try:
                    bundle = json.loads(raw_text)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"JSON 格式无效：{exc}") from exc
            res = self.store.import_portable_state(bundle, merge=bool(args.get("merge", True)))
            dashboard = self.store.get_dashboard(include_dismissed=True, message_limit=160)
            chat = self.store.get_manager_chat(message_limit=120, transcript_limit=40)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"result": res, "dashboard": dashboard, "managerChat": chat},
            }

        if name == "ui_open_local_file":
            res = self.store.open_local_file(
                str(args.get("path", "")),
                reveal=bool(args.get("reveal", False)),
            )
            return {"content": [{"type": "text", "text": "ok"}], "structuredContent": res}

        if name == "ui_read_local_file":
            res = self.store.read_local_file(
                str(args.get("path", "")),
                start_line=int(args["start_line"]) if args.get("start_line") else None,
                max_lines=int(args.get("max_lines") or 240),
            )
            return {"content": [{"type": "text", "text": "ok"}], "structuredContent": res}

        if name == "ui_create_backlog_item":
            created = self.store.create_backlog_item(
                title=str(args.get("title", "")),
                description=str(args.get("description") or ""),
                tags=args.get("tags"),
                priority=str(args.get("priority") or "normal"),
                status=str(args.get("status") or "backlog"),
                group_name=str(args.get("group_name") or ""),
                project_name=str(args.get("project_name") or ""),
                workspace_path=str(args.get("workspace_path") or ""),
                source_manager_id=str(args.get("source_manager_id") or ""),
                notes=str(args.get("notes") or ""),
            )
            dashboard = self.store.get_dashboard(include_dismissed=True, message_limit=160)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"item": created["item"], "dashboard": dashboard},
            }

        if name == "ui_update_backlog_item":
            updated = self.store.update_backlog_item(
                str(args.get("item_id", "")),
                title=args.get("title"),
                description=args.get("description"),
                tags=args.get("tags"),
                priority=args.get("priority"),
                status=args.get("status"),
                group_name=args["group_name"] if "group_name" in args else None,
                project_name=args.get("project_name"),
                workspace_path=args.get("workspace_path"),
                notes=args.get("notes"),
            )
            dashboard = self.store.get_dashboard(include_dismissed=True, message_limit=160)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"item": updated["item"], "dashboard": dashboard},
            }

        if name == "ui_delete_backlog_item":
            res = self.store.delete_backlog_item(str(args.get("item_id", "")))
            dashboard = self.store.get_dashboard(include_dismissed=True, message_limit=160)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"result": res, "dashboard": dashboard},
            }

        if name == "ui_dispatch_backlog_item":
            res = self.store.dispatch_backlog_item(
                str(args.get("item_id", "")),
                extra_instruction=str(args.get("extra_instruction") or ""),
                manager_conversation_id=args.get("manager_conversation_id"),
                start_new=bool(args.get("start_new", False)),
            )
            dashboard = self.store.get_dashboard(include_dismissed=True, message_limit=160)
            chat = self.store.get_manager_chat(message_limit=120, transcript_limit=40)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {
                    "item": res["item"],
                    "outboxItem": res["outboxItem"],
                    "dashboard": dashboard,
                    "managerChat": chat,
                },
            }

        if name == "ui_upsert_backlog_group":
            res = self.store.upsert_backlog_group(
                name=str(args.get("name", "")),
                old_name=str(args.get("old_name") or ""),
                description=str(args.get("description") or ""),
                color=str(args.get("color") or ""),
            )
            dashboard = self.store.get_dashboard(include_dismissed=True, message_limit=160)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"group": res["group"], "dashboard": dashboard},
            }

        if name == "ui_delete_backlog_group":
            res = self.store.delete_backlog_group(str(args.get("name", "")))
            dashboard = self.store.get_dashboard(include_dismissed=True, message_limit=160)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"result": res, "dashboard": dashboard},
            }

        if name == "ui_batch_assign_backlog_group":
            raw_ids = args.get("item_ids")
            ids_list = [str(x) for x in raw_ids] if isinstance(raw_ids, list) else []
            res = self.store.batch_assign_backlog_group(
                ids_list,
                group_name=str(args.get("group_name") or ""),
            )
            dashboard = self.store.get_dashboard(include_dismissed=True, message_limit=160)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"result": res, "dashboard": dashboard},
            }

        if name == "ui_dispatch_backlog_group":
            res = self.store.dispatch_backlog_group(
                str(args.get("group_name", "")),
                extra_instruction=str(args.get("extra_instruction") or ""),
                manager_conversation_id=args.get("manager_conversation_id"),
                start_new=bool(args.get("start_new", False)),
            )
            dashboard = self.store.get_dashboard(include_dismissed=True, message_limit=160)
            chat = self.store.get_manager_chat(message_limit=120, transcript_limit=40)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {
                    "result": {
                        "groupName": res["groupName"],
                        "dispatchedCount": res["dispatchedCount"],
                    },
                    "items": res["items"],
                    "outboxItem": res["outboxItem"],
                    "dashboard": dashboard,
                    "managerChat": chat,
                },
            }

        return {
            "isError": True,
            "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
        }

    def handle_request(self, msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if req_id is None:
            return

        if method == "initialize":
            client_proto = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
            self._result(
                req_id,
                {
                    "protocolVersion": client_proto,
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            )
            return

        if method == "ping":
            self._result(req_id, {})
            return

        if method == "tools/list":
            self._result(req_id, {"tools": self._tool_definitions()})
            return

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            if not isinstance(tool_args, dict):
                tool_args = {}
            try:
                res = self._call_tool(tool_name, tool_args)
            except Exception as exc:
                res = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
            self._result(req_id, res)
            return

        if method == "resources/list":
            self._result(
                req_id,
                {
                    "resources": [
                        {
                            "uri": APP_URI,
                            "name": f"{PLUGIN_DISPLAY_NAME}控制台",
                            "description": "通用 AI 团队最高管理员与蜂群员工可视化控制台",
                            "mimeType": "text/html;profile=mcp-app",
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            )
            return

        if method == "resources/templates/list":
            self._result(req_id, {"resourceTemplates": []})
            return

        if method == "resources/read":
            uri = params.get("uri")
            if uri != APP_URI:
                self._error(req_id, -32602, f"Unknown resource URI: {uri}")
                return
            try:
                html_text = self._read_assembled_html()
            except OSError as exc:
                self._error(req_id, -32603, f"Failed to read UI HTML: {exc}")
                return
            self._result(
                req_id,
                {
                    "contents": [
                        {
                            "uri": APP_URI,
                            "mimeType": "text/html;profile=mcp-app",
                            "text": html_text,
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            )
            return

        self._error(req_id, -32601, f"Method not found: {method}")

    def _process_raw_line(self, line: str) -> None:
        if not line:
            return
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"[agent-team-mcp] Invalid JSON: {exc}\n")
            sys.stderr.flush()
            return
        if isinstance(msg, dict):
            self.handle_request(msg)

    def serve_forever(self) -> None:
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            while True:
                raw_bytes = buf.readline()
                if not raw_bytes:
                    break
                self._process_raw_line(raw_bytes.decode("utf-8", errors="replace").strip())
            return

        for raw_line in sys.stdin:
            self._process_raw_line(raw_line.strip())


def configure_stdio_utf8() -> None:
    for stream_name, kwargs in (
        ("stdin", {"encoding": "utf-8", "errors": "replace"}),
        ("stdout", {"encoding": "utf-8", "newline": "\n"}),
        ("stderr", {"encoding": "utf-8", "errors": "replace"}),
    ):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(**kwargs)
            except (OSError, ValueError):
                pass


def main() -> int:
    configure_stdio_utf8()
    parser = argparse.ArgumentParser(description="Universal AI Team Manager MCP Server")
    parser.add_argument("--data-dir", default=None, help="Persistent data directory for team.db")
    parser.add_argument("--brain-dir", default=None, help="Optional Antigravity brain root for session auto-discovery")
    parser.add_argument("--state-dir", default=None, help="Optional durable state directory for settings/backlog/roles")
    parser.add_argument(
        "--ui-html",
        default=str(SCRIPT_DIR.parent / "ui" / "app.html"),
        help="Path to MCP App HTML template",
    )
    parser.add_argument(
        "--sdk-js",
        default=str(SCRIPT_DIR.parent / "ui" / "vendor" / "ext-apps.min.js"),
        help="Path to bundled @modelcontextprotocol/ext-apps SDK JS",
    )
    args = parser.parse_args()

    brain_root = Path(args.brain_dir).expanduser().resolve() if args.brain_dir else None
    state_dir = Path(args.state_dir).expanduser().resolve() if args.state_dir else None
    store = TeamStore(
        resolve_data_dir(args.data_dir),
        brain_root=brain_root,
        auto_discover_brain=True,
        state_dir=state_dir,
    )
    server = TeamMcpServer(
        store=store,
        ui_html_path=Path(args.ui_html),
        sdk_js_path=Path(args.sdk_js),
    )
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
