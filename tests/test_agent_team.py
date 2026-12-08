#!/usr/bin/env python3
"""Comprehensive unit, bridge, installer, and MCP stdio integration tests for agent-team."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = REPO_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from install_local import install_plugin, uninstall_plugin  # noqa: E402
from manager_bridge import ManagerBridgeDaemon  # noqa: E402
from team_hook import process_hook_payload  # noqa: E402
from team_store import (  # noqa: E402
    BOOTSTRAP_START,
    BOSS_MSG_END,
    BOSS_MSG_START,
    LEGACY_BOOTSTRAP_START,
    LEGACY_BOSS_MSG_END,
    LEGACY_BOSS_MSG_START,
    TeamStore,
    build_manager_bootstrap_prompt,
    extract_boss_message_text,
    get_model_label,
)


class FakeConversationClient:
    """In-memory stub of Antigravity ConversationClient for deterministic bridge tests."""

    def __init__(self, *, projects=None) -> None:
        self.has_ls_rpc = True
        self.has_agentapi = True
        self.projects = list(projects or [])
        self.created: list[dict] = []
        self.followups: list[dict] = []
        self.deleted: list[str] = []
        self.conversations: dict[str, dict] = {}
        self._counter = 0

    def discover_projects(self, *, max_projects: int = 16):
        return self.projects[:max_projects]

    def list_conversations(self, page_size: int = 50):
        return list(self.conversations.values())[:page_size]

    def get_conversation(self, conversation_id: str):
        return self.conversations.get(conversation_id)

    def delete_conversation(self, conversation_id: str) -> bool:
        self.deleted.append(conversation_id)
        self.conversations.pop(conversation_id, None)
        return True

    def create_manager_conversation(self, *, prompt: str, model: str, title: str, project_id):
        self._counter += 1
        cid = f"mgr-created-{self._counter:03d}"
        self.created.append({"cid": cid, "prompt": prompt, "model": model, "title": title, "project_id": project_id})
        self.conversations[cid] = {
            "id": cid,
            "metadata": {"projectId": project_id or "", "tags": ["agent-team", "team-manager"]},
            "annotations": {"title": title},
            "state": {"runState": "RUN_STATE_RUNNING", "updateTime": "2026-12-08T10:00:00Z"},
        }
        return cid

    def send_followup_message(self, *, conversation_id: str, content: str, model: str) -> str:
        self.followups.append({"cid": conversation_id, "content": content, "model": model})
        return "as_user"


class AgentTeamTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.state_dir = self.root / "state"
        self.brain_dir = self.root / "brain"
        self.brain_dir.mkdir(parents=True, exist_ok=True)
        self.store = TeamStore(
            self.data_dir,
            brain_root=self.brain_dir,
            auto_discover_brain=False,
            state_dir=self.state_dir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_configurable_model_policy_no_hardlock(self) -> None:
        # Default model is empty ("follow Antigravity host default") and NOT locked
        prefs0 = self.store.get_preferences()
        self.assertEqual(prefs0["defaultModel"], "")
        self.assertFalse(prefs0["enforceUniformModel"])
        self.assertEqual(prefs0["defaultModelLabel"], "跟随 Antigravity 默认模型")

        # Update to custom model + enable uniform model enforcement
        prefs1 = self.store.update_preferences(
            default_model="claude-opus-4-6",
            enforce_uniform_model=True,
            require_approval_before_edit=False,
            enable_parallel_clones=False,
            default_manager_title="产品研发总控",
        )
        self.assertEqual(prefs1["defaultModel"], "claude-opus-4-6")
        self.assertEqual(prefs1["defaultModelLabel"], "Claude Opus 4.6")
        self.assertTrue(prefs1["enforceUniformModel"])
        self.assertFalse(prefs1["requireApprovalBeforeEdit"])
        self.assertFalse(prefs1["enableParallelClones"])
        self.assertEqual(prefs1["defaultManagerTitle"], "产品研发总控")
        self.assertTrue((self.state_dir / "settings.json").is_file())

        # Bootstrap prompt adapts dynamically to preferences
        prompt = build_manager_bootstrap_prompt("帮我做架构评估", prefs=prefs1)
        self.assertIn(BOOTSTRAP_START, prompt)
        self.assertIn("claude-opus-4-6", prompt)
        self.assertIn("全员模型统一约束", prompt)
        self.assertIn("关闭了员工自动分身", prompt)
        self.assertNotIn("任何代码或配置修改前必须先汇总《修改前说明》", prompt)

        # Switching back to empty host-default works cleanly
        prefs2 = self.store.update_preferences(default_model="", enforce_uniform_model=False)
        self.assertEqual(prefs2["defaultModel"], "")
        self.assertEqual(get_model_label("my-custom-model-v2"), "my-custom-model-v2")

        # Hydrate fresh DB from settings.json backup
        fresh_store = TeamStore(self.root / "data2", auto_discover_brain=False, state_dir=self.state_dir)
        self.assertEqual(fresh_store.get_preferences()["defaultManagerTitle"], "产品研发总控")

    def test_three_tier_roles_and_project_overlay(self) -> None:
        # Built-in 6 generic roles
        base_roles = self.store.list_role_templates()
        self.assertEqual(len(base_roles), 6)
        self.assertEqual(base_roles[0]["role_id"], "backend")
        self.assertEqual(base_roles[0]["source"], "builtin")

        # Add a global custom role
        self.store.upsert_custom_role(
            role_id="ml-algo",
            role_title="AI 算法工程师",
            department="智能算法部",
            prefixes=["ml", "algo"],
            suggested_names=["林岚"],
            responsibilities="负责模型训练与推理优化。",
        )
        with_custom = self.store.list_role_templates()
        self.assertEqual(len(with_custom), 7)
        self.assertTrue(any(r["role_id"] == "ml-algo" and r["source"] == "custom" for r in with_custom))
        self.assertTrue((self.state_dir / "custom_roles.json").is_file())

        # Create a project workspace with .agents/team-roles.json (replaceBuiltins=True)
        proj_dir = self.root / "MyGameEngine"
        (proj_dir / ".agents").mkdir(parents=True)
        (proj_dir / ".agents" / "team-roles.json").write_text(
            json.dumps(
                {
                    "projectName": "MyGameEngine",
                    "replaceBuiltins": True,
                    "backlogTags": ["RHI", "Editor"],
                    "roles": [
                        {
                            "role_id": "rhi-eng",
                            "role_title": "图形 RHI 工程师",
                            "department": "渲染核心部",
                            "prefixes": ["rhi", "metal"],
                            "short_code": "RH",
                            "responsibilities": "负责 Metal/Vulkan RHI。",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        catalog = self.store.get_role_catalog(str(proj_dir))
        self.assertTrue(catalog["projectOverlay"]["active"])
        self.assertEqual(catalog["projectOverlay"]["projectName"], "MyGameEngine")
        role_ids = [r["role_id"] for r in catalog["roles"]]
        # Builtins replaced, custom role preserved, project role added
        self.assertNotIn("backend", role_ids)
        self.assertIn("ml-algo", role_ids)
        self.assertIn("rhi-eng", role_ids)
        self.assertEqual(catalog["backlogTags"][:2], ["RHI", "Editor"])

        # Delete custom role
        self.store.delete_custom_role("ml-algo")
        self.assertFalse(any(r["role_id"] == "ml-algo" for r in self.store.list_custom_roles()))

    def test_multi_project_bridge_routing_and_model_passthrough(self) -> None:
        proj_a = self.root / "ProjectAlpha"
        proj_b = self.root / "ProjectBeta"
        proj_a.mkdir()
        proj_b.mkdir()
        client = FakeConversationClient(
            projects=[
                {"projectId": "pid-alpha", "workspacePath": str(proj_a), "name": "ProjectAlpha"},
                {"projectId": "pid-beta", "workspacePath": str(proj_b), "name": "ProjectBeta"},
            ]
        )
        daemon = ManagerBridgeDaemon(store=self.store, client=client)
        daemon._emit_heartbeat(force=True)
        known = self.store.get_known_projects()
        self.assertEqual(len(known), 2)

        # Enqueue new session specifically targeting ProjectBeta with host-default model ("")
        self.store.enqueue_boss_message(
            content="请初始化 Beta 项目的研发总控",
            start_new=True,
            title="Beta 研发总控",
            workspace_path=str(proj_b),
        )
        self.assertTrue(daemon.process_one())
        self.assertEqual(len(client.created), 1)
        self.assertEqual(client.created[0]["project_id"], "pid-beta")
        self.assertEqual(client.created[0]["model"], "")
        self.assertEqual(client.created[0]["title"], "Beta 研发总控")

        # Follow-up with explicit custom model
        self.store.enqueue_boss_message(content="继续推进第二阶段", model="gemini-4-neon-xhigh")
        self.assertTrue(daemon.process_one())
        self.assertEqual(len(client.followups), 1)
        self.assertEqual(client.followups[0]["model"], "gemini-4-neon-xhigh")

        # Remote delete via outbox
        cid = client.created[0]["cid"]
        self.store.remove_manager_session(cid, delete_remote=True)
        self.assertTrue(daemon.process_one())
        self.assertEqual(client.deleted, [cid])

    def test_swarm_clones_reclaim_and_legacy_brain_discovery(self) -> None:
        # Simulate a legacy UE manager transcript + active swarm with worker & parallel clones
        mgr_cid = "legacy-mgr-21ac8f22"
        mgr_dir = self.brain_dir / mgr_cid / ".system_generated"
        (mgr_dir / "logs").mkdir(parents=True)
        (mgr_dir / "swarm").mkdir(parents=True)
        tp = mgr_dir / "logs" / "transcript.jsonl"
        tp.write_text(
            json.dumps(
                {
                    "type": "USER_INPUT",
                    "content": f"/swarm\n/ue-manager\n{LEGACY_BOOTSTRAP_START}\n团队标题：历史总控\n[/UE_TEAM_CONSOLE_BOOTSTRAP]\n{LEGACY_BOSS_MSG_START}\n帮我排查问题\n{LEGACY_BOSS_MSG_END}",
                    "created_at": "2026-12-08T08:00:00Z",
                    "status": "DONE",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        (mgr_dir / "swarm" / "members.json").write_text(
            json.dumps(
                {
                    "title": "历史总控",
                    "members": {
                        "coordinator": {"role": "coordinator", "wake_mode": "mentions"},
                        "backend-lin": {
                            "role": "worker",
                            "conversation_id": "wk-1",
                            "wake_mode": "working",
                            "workspace_mode": "inherit",
                            "killed": False,
                        },
                        "backend-lin-sub-1": {
                            "role": "worker",
                            "conversation_id": "wk-clone-1",
                            "added_by": "backend-lin",
                            "wake_mode": "working",
                            "workspace_mode": "share",
                            "killed": False,
                        },
                        "backend-lin-sub-2": {
                            "role": "worker",
                            "conversation_id": "wk-clone-2",
                            "added_by": "backend-lin",
                            "wake_mode": "mentions",
                            "workspace_mode": "inherit",
                            "killed": True,
                        },
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (mgr_dir / "swarm" / "board.jsonl").write_text(
            json.dumps(
                {
                    "seq": 1,
                    "agent": "coordinator",
                    "text": "@backend-lin 花名：林屿 请负责后端服务排查",
                    "time": "2026-12-08T08:01:00Z",
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(
                {
                    "seq": 2,
                    "agent": "backend-lin",
                    "text": "@backend-lin-sub-1 并行调研缓存一致性边界",
                    "time": "2026-12-08T08:02:00Z",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        # Auto-discover legacy session
        added = self.store.reconcile_brain_manager_sessions(force=True)
        self.assertEqual(added, 1)

        dash = self.store.get_dashboard()
        self.assertEqual(dash["activeManagerId"], mgr_cid)
        # Reclaimed clone (backend-lin-sub-2) is hidden; active clone (backend-lin-sub-1) is shown under parent!
        emp_ids = [e["id"] for e in dash["employees"]]
        self.assertIn("SWARM:backend-lin", emp_ids)
        self.assertIn("SWARM:backend-lin-sub-1", emp_ids)
        self.assertNotIn("SWARM:backend-lin-sub-2", emp_ids)
        self.assertEqual(dash["stats"]["activeEmployees"], 1)
        self.assertEqual(dash["stats"]["activeClones"], 1)
        self.assertEqual(dash["stats"]["reclaimedClones"], 1)

        clone_emp = next(e for e in dash["employees"] if e["id"] == "SWARM:backend-lin-sub-1")
        self.assertTrue(clone_emp["isClone"])
        self.assertEqual(clone_emp["cloneParentId"], "SWARM:backend-lin")
        self.assertEqual(clone_emp["workspaceMode"], "share")

        chat = self.store.get_manager_chat()
        self.assertEqual(chat["managerPhase"], "waiting_workers")
        self.assertEqual(chat["messages"][0]["content"], "帮我排查问题")

    def test_backlog_cross_project_and_portable_export_import(self) -> None:
        ws_a = str((self.root / "AppA").resolve())
        ws_b = str((self.root / "AppB").resolve())
        r1 = self.store.create_backlog_item(
            title="实现深色模式切换",
            description="支持跟随系统主题",
            tags=["前端 / UI"],
            priority="high",
            project_name="AppA",
            workspace_path=ws_a,
        )["item"]
        r2 = self.store.create_backlog_item(
            title="优化数据库索引",
            tags=["后端 / 核心"],
            priority="urgent",
            project_name="AppB",
            workspace_path=ws_b,
        )["item"]
        self.assertEqual(r1["id"], "REQ-001")
        self.assertEqual(r2["id"], "REQ-002")

        # Project filtering works
        only_b = self.store.list_backlog_items(project="AppB")
        self.assertEqual([x["id"] for x in only_b], ["REQ-002"])

        # Dispatch updates status to in_progress and carries workspacePath to outbox
        disp = self.store.dispatch_backlog_item("REQ-001", extra_instruction="优先给方案")
        self.assertEqual(disp["item"]["status"], "in_progress")
        self.assertEqual(disp["outboxItem"]["workspacePath"], ws_a)

        # Portable Export -> Import into brand-new clean machine store!
        self.store.update_preferences(default_model="gemini-3.1-pro-high", enforce_uniform_model=True)
        self.store.upsert_custom_role(role_id="sec-audit", role_title="安全审计员", department="安全部")
        bundle = self.store.export_portable_state()
        self.assertEqual(bundle["schemaVersion"], 1)
        self.assertEqual(len(bundle["backlogItems"]), 2)
        self.assertEqual(len(bundle["customRoles"]), 1)

        machine2_store = TeamStore(
            self.root / "machine2_data",
            auto_discover_brain=False,
            state_dir=self.root / "machine2_state",
        )
        imp = machine2_store.import_portable_state(bundle, merge=True)
        self.assertTrue(imp["importedPreferences"])
        self.assertEqual(imp["importedRoles"], 1)
        self.assertEqual(imp["importedBacklog"], 2)
        self.assertEqual(machine2_store.get_preferences()["defaultModel"], "gemini-3.1-pro-high")
        self.assertEqual(len(machine2_store.list_backlog_items()), 2)
        self.assertTrue(any(r["role_id"] == "sec-audit" for r in machine2_store.list_custom_roles()))

    def test_safe_local_file_preview_and_open_guards(self) -> None:
        ws = self.root / "TrustedRepo"
        ws.mkdir()
        self.store.save_known_projects([{"projectId": "p1", "workspacePath": str(ws), "name": "TrustedRepo"}])

        proto = ws / "preview.html"
        proto.write_text("<h1>Hello</h1>\n<p>Line 2</p>\n", encoding="utf-8")
        res_open = self.store.open_local_file(proto.as_uri(), dry_run=True)
        self.assertTrue(res_open["opened"])
        self.assertEqual(res_open["name"], "preview.html")

        res_read = self.store.read_local_file(f"{proto}#L2")
        self.assertEqual(res_read["highlightStart"], 2)
        self.assertEqual(res_read["lines"][1], "<p>Line 2</p>")

        # Block unsafe extension and untrusted root
        exe = ws / "script.dmg"
        exe.write_bytes(b"binary")
        with self.assertRaises(PermissionError):
            self.store.open_local_file(str(exe), dry_run=True)

        outside = self.root / "outside_secret.txt"
        outside.write_text("secret", encoding="utf-8")
        with self.assertRaises(PermissionError):
            self.store.read_local_file(str(outside))

    def test_hook_auditor_and_installer(self) -> None:
        self.store.init_manager_session("mgr-1", title="主控")
        self.store.register_employee(
            conversation_id="emp-1",
            name="林屿",
            role_id="backend",
            manager_conversation_id="mgr-1",
        )
        ok = process_hook_payload(
            {
                "hookEventName": "PostToolUse",
                "conversationId": "mgr-1",
                "stepIdx": 5,
                "toolCall": {
                    "name": "send_message",
                    "args": {"Recipient": "emp-1", "Message": "请排查接口超时原因"},
                },
            },
            self.data_dir,
        )
        self.assertTrue(ok)
        detail = self.store.get_employee_detail(employee_ref="emp-1")
        self.assertEqual(len(detail["messages"]), 1)
        self.assertIn("排查接口超时", detail["messages"][0]["content"])

        # Test local installer (symlink + uninstall) into a temp directory
        fake_plugins_root = self.root / "plugins_target"
        installed_dest = install_plugin(target_root=fake_plugins_root, mode="symlink")
        self.assertTrue(installed_dest.is_symlink())
        self.assertTrue((installed_dest / "plugin.json").is_file())
        self.assertTrue((installed_dest / "sidecars" / "bridge" / "sidecar.json").is_file())
        self.assertTrue(uninstall_plugin(target_root=fake_plugins_root))
        self.assertFalse(installed_dest.exists())

    def test_mcp_stdio_end_to_end(self) -> None:
        env = dict(os.environ)
        env["AGENT_TEAM_BRAIN_DIR"] = ""
        env["AGENT_TEAM_STATE_DIR"] = str(self.root / "stdio_state")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUTF8"] = "1"

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "ui://agent-team/console.html"}},
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "ui_set_preferences",
                    "arguments": {"default_model": "gemini-4-neon-xhigh", "enforce_uniform_model": True},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "create_backlog_item",
                    "arguments": {"title": "支持移动端自适应", "tags": ["前端 / UI"], "priority": "high"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "ui_export_state", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "open_team_board", "arguments": {}},
            },
        ]

        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                str(SERVER_DIR / "agent_team_mcp.py"),
                "--data-dir",
                str(self.root / "stdio_data"),
                "--state-dir",
                str(self.root / "stdio_state"),
            ],
            input="\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=25,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}")
        responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(responses), len(requests))

        # 1. initialize
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "agent-team")
        # 2. tools/list
        tool_names = {t["name"] for t in responses[1]["result"]["tools"]}
        self.assertIn("open_team_board", tool_names)
        self.assertIn("ui_set_preferences", tool_names)
        self.assertIn("ui_upsert_custom_role", tool_names)
        self.assertIn("ui_export_state", tool_names)
        self.assertIn("ui_import_state", tool_names)
        # 3. resources/read assembled HTML contains bundled SDK and no unreplaced placeholder
        html_out = responses[2]["result"]["contents"][0]["text"]
        self.assertIn("AI 团队控制台", html_out)
        self.assertNotIn("/*__MCP_EXT_APPS_SDK__*/", html_out)
        self.assertIn("McpExtApps", html_out)
        # 4. ui_set_preferences
        self.assertEqual(responses[3]["result"]["structuredContent"]["defaultModel"], "gemini-4-neon-xhigh")
        # 5. create_backlog_item
        self.assertEqual(responses[4]["result"]["structuredContent"]["item"]["id"], "REQ-001")
        # 6. ui_export_state
        bundle = responses[5]["result"]["structuredContent"]["bundle"]
        self.assertEqual(bundle["preferences"]["defaultModel"], "gemini-4-neon-xhigh")
        self.assertEqual(len(bundle["backlogItems"]), 1)
        # 7. open_team_board
        board = responses[6]["result"]["structuredContent"]
        self.assertEqual(board["pluginName"], "agent-team")
        self.assertFalse(board["modelLocked"])
        self.assertEqual(board["stats"]["backlogOpenCount"], 1)

    def test_extract_boss_message_both_markers(self) -> None:
        new_raw = f"prefix {BOSS_MSG_START}\nhello new\n{BOSS_MSG_END}"
        old_raw = f"prefix {LEGACY_BOSS_MSG_START}\nhello old\n{LEGACY_BOSS_MSG_END}"
        self.assertEqual(extract_boss_message_text(new_raw, require_marker=True), "hello new")
        self.assertEqual(extract_boss_message_text(old_raw, require_marker=True), "hello old")


if __name__ == "__main__":
    unittest.main()
