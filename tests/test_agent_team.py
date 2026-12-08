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
    parse_transcript_activity,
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
        self.store.upsert_backlog_group(name="Q4 性能专项", description="数据库与 UI 提速", color="#0EA5E9")
        self.store.update_backlog_item("REQ-002", group_name="Q4 性能专项")
        bundle = self.store.export_portable_state()
        self.assertEqual(bundle["schemaVersion"], 1)
        self.assertEqual(len(bundle["backlogItems"]), 2)
        self.assertEqual(len(bundle["backlogGroups"]), 1)
        self.assertEqual(bundle["backlogGroups"][0]["name"], "Q4 性能专项")
        self.assertEqual(len(bundle["customRoles"]), 1)

        machine2_store = TeamStore(
            self.root / "machine2_data",
            auto_discover_brain=False,
            state_dir=self.root / "machine2_state",
        )
        imp = machine2_store.import_portable_state(bundle, merge=True)
        self.assertTrue(imp["importedPreferences"])
        self.assertEqual(imp["importedRoles"], 1)
        self.assertEqual(imp["importedGroups"], 1)
        self.assertEqual(imp["importedBacklog"], 2)
        self.assertEqual(machine2_store.get_preferences()["defaultModel"], "gemini-3.1-pro-high")
        self.assertEqual(len(machine2_store.list_backlog_items()), 2)
        self.assertEqual(len(machine2_store.list_backlog_groups()), 1)
        self.assertEqual(machine2_store.get_backlog_item("REQ-002")["groupName"], "Q4 性能专项")
        self.assertTrue(any(r["role_id"] == "sec-audit" for r in machine2_store.list_custom_roles()))

    def test_backlog_grouping_batch_assign_and_group_dispatch(self) -> None:
        ws = str((self.root / "EngineProj").resolve())
        # 1. Explicit group creation + auto-created group via create_backlog_item
        g_res = self.store.upsert_backlog_group(
            name="渲染管线 v2",
            description="含阴影、PBR 与后处理批次需求",
            color="#38BDF8",
        )
        self.assertEqual(g_res["group"]["name"], "渲染管线 v2")
        self.assertEqual(g_res["group"]["color"], "#38BDF8")

        i1 = self.store.create_backlog_item(
            title="实现级联阴影 CSM",
            group_name="渲染管线 v2",
            priority="high",
            workspace_path=ws,
            project_name="EngineProj",
        )["item"]
        i2 = self.store.create_backlog_item(
            title="实现 Bloom 后处理",
            group_name="渲染管线 v2",
            status="ready",
            workspace_path=ws,
        )["item"]
        i3 = self.store.create_backlog_item(
            title="已完成的历史 Shader 整理",
            group_name="渲染管线 v2",
            status="done",
            workspace_path=ws,
        )["item"]
        i4 = self.store.create_backlog_item(
            title="独立文档校对",
            priority="low",
        )["item"]

        self.assertEqual(i1["groupName"], "渲染管线 v2")
        self.assertEqual(i4["groupName"], "")

        # 2. Group stats & filtering (specific group vs ungrouped)
        groups = self.store.list_backlog_groups()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["totalCount"], 3)
        self.assertEqual(groups[0]["openCount"], 2)
        self.assertEqual(groups[0]["doneCount"], 1)

        in_grp = self.store.list_backlog_items(group="渲染管线 v2")
        self.assertEqual({x["id"] for x in in_grp}, {i1["id"], i2["id"], i3["id"]})
        ungrouped = self.store.list_backlog_items(group="__ungrouped__")
        self.assertEqual([x["id"] for x in ungrouped], [i4["id"]])
        ungrouped_cn = self.store.list_backlog_items(group="未分组")
        self.assertEqual([x["id"] for x in ungrouped_cn], [i4["id"]])

        # 3. Rename group updates all member items atomically
        ren = self.store.upsert_backlog_group(
            name="URP 渲染批次",
            old_name="渲染管线 v2",
            description="重命名后的渲染专项",
            color="#6366F1",
        )
        self.assertEqual(ren["group"]["name"], "URP 渲染批次")
        self.assertEqual(ren["group"]["totalCount"], 3)
        self.assertEqual(self.store.get_backlog_item(i1["id"])["groupName"], "URP 渲染批次")

        # 4. Batch assign into a brand-new auto-created group & merge on rename
        batch = self.store.batch_assign_backlog_group([i4["id"]], "编辑器体验")
        self.assertEqual(batch["updatedCount"], 1)
        self.assertEqual(self.store.get_backlog_item(i4["id"])["groupName"], "编辑器体验")
        self.assertEqual(len(self.store.list_backlog_groups()), 2)

        # Merge "编辑器体验" into "URP 渲染批次" by renaming to existing group
        merged = self.store.upsert_backlog_group(name="URP 渲染批次", old_name="编辑器体验")
        self.assertEqual(merged["group"]["totalCount"], 4)
        self.assertEqual(len(self.store.list_backlog_groups()), 1)
        self.assertEqual(self.store.get_backlog_item(i4["id"])["groupName"], "URP 渲染批次")

        # Batch ungroup i4 back out
        batch_out = self.store.batch_assign_backlog_group([i4["id"]], "")
        self.assertEqual(batch_out["updatedCount"], 1)
        self.assertEqual(self.store.get_backlog_item(i4["id"])["groupName"], "")

        # 5. Dispatch entire group: packs ONLY open (backlog/ready) items, skips done item
        disp = self.store.dispatch_backlog_group("URP 渲染批次", extra_instruction="先统一做依赖评估")
        self.assertEqual(disp["groupName"], "URP 渲染批次")
        self.assertEqual(disp["dispatchedCount"], 2)
        self.assertEqual({x["id"] for x in disp["items"]}, {i1["id"], i2["id"]})
        self.assertEqual(self.store.get_backlog_item(i1["id"])["status"], "in_progress")
        self.assertEqual(self.store.get_backlog_item(i2["id"])["status"], "in_progress")
        self.assertEqual(self.store.get_backlog_item(i3["id"])["status"], "done")
        self.assertIn("【URP 渲染批次】", disp["outboxItem"]["content"])
        self.assertIn(i1["id"], disp["outboxItem"]["content"])
        self.assertIn(i2["id"], disp["outboxItem"]["content"])
        self.assertNotIn(i3["id"], disp["outboxItem"]["content"])
        self.assertEqual(disp["outboxItem"]["workspacePath"], ws)

        # Dispatching again when no open items remain raises ValueError
        with self.assertRaises(ValueError):
            self.store.dispatch_backlog_group("URP 渲染批次")

        # 6. Hydration from backlog.json restores both groups & item groupName
        hydrated_store = TeamStore(
            self.root / "hydrated_data",
            auto_discover_brain=False,
            state_dir=self.state_dir,
        )
        h_groups = hydrated_store.list_backlog_groups()
        self.assertEqual([g["name"] for g in h_groups], ["URP 渲染批次"])
        self.assertEqual(hydrated_store.get_backlog_item(i1["id"])["groupName"], "URP 渲染批次")

        # 7. Safe dissolve: deletes group metadata ONLY, keeps all requirement items intact as ungrouped
        diss = self.store.delete_backlog_group("URP 渲染批次")
        self.assertEqual(diss["deletedGroup"], "URP 渲染批次")
        self.assertEqual(diss["ungroupedCount"], 3)
        self.assertEqual(len(self.store.list_backlog_groups()), 0)
        self.assertEqual(len(self.store.list_backlog_items()), 4)
        self.assertEqual(self.store.get_backlog_item(i1["id"])["groupName"], "")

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
                    "arguments": {
                        "title": "支持移动端自适应",
                        "tags": ["前端 / UI"],
                        "priority": "high",
                        "group_name": "前端体验批次",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "ui_upsert_backlog_group",
                    "arguments": {
                        "name": "前端体验批次",
                        "description": "移动端与暗色主题相关优化",
                        "color": "#38BDF8",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "list_backlog",
                    "arguments": {"group": "前端体验批次"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {
                    "name": "ui_batch_assign_backlog_group",
                    "arguments": {"item_ids": ["REQ-001"], "group_name": "发版冲刺组"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "ui_dispatch_backlog_group",
                    "arguments": {"group_name": "发版冲刺组", "extra_instruction": "先出方案"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "ui_export_state", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "ui_delete_backlog_group",
                    "arguments": {"name": "发版冲刺组"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 12,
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
        self.assertEqual(responses[0]["result"]["serverInfo"]["version"], "1.2.0")
        # 2. tools/list
        tool_names = {t["name"] for t in responses[1]["result"]["tools"]}
        self.assertIn("open_team_board", tool_names)
        self.assertIn("ui_set_preferences", tool_names)
        self.assertIn("ui_upsert_custom_role", tool_names)
        self.assertIn("ui_upsert_backlog_group", tool_names)
        self.assertIn("ui_delete_backlog_group", tool_names)
        self.assertIn("ui_batch_assign_backlog_group", tool_names)
        self.assertIn("ui_dispatch_backlog_group", tool_names)
        self.assertIn("ui_export_state", tool_names)
        self.assertIn("ui_import_state", tool_names)
        # 3. resources/read assembled HTML contains bundled SDK and no unreplaced placeholder
        html_out = responses[2]["result"]["contents"][0]["text"]
        self.assertIn("AI 团队控制台", html_out)
        self.assertNotIn("/*__MCP_EXT_APPS_SDK__*/", html_out)
        self.assertIn("McpExtApps", html_out)
        # 4. ui_set_preferences
        self.assertEqual(responses[3]["result"]["structuredContent"]["defaultModel"], "gemini-4-neon-xhigh")
        # 5. create_backlog_item with group_name
        self.assertEqual(responses[4]["result"]["structuredContent"]["item"]["id"], "REQ-001")
        self.assertEqual(responses[4]["result"]["structuredContent"]["item"]["groupName"], "前端体验批次")
        # 6. ui_upsert_backlog_group
        self.assertEqual(responses[5]["result"]["structuredContent"]["group"]["color"], "#38BDF8")
        # 7. list_backlog filtered by group
        self.assertEqual(responses[6]["result"]["structuredContent"]["count"], 1)
        self.assertEqual(len(responses[6]["result"]["structuredContent"]["groups"]), 1)
        # 8. ui_batch_assign_backlog_group
        self.assertEqual(responses[7]["result"]["structuredContent"]["result"]["updatedCount"], 1)
        self.assertEqual(responses[7]["result"]["structuredContent"]["result"]["groupName"], "发版冲刺组")
        # 9. ui_dispatch_backlog_group
        self.assertEqual(responses[8]["result"]["structuredContent"]["result"]["dispatchedCount"], 1)
        # 10. ui_export_state
        bundle = responses[9]["result"]["structuredContent"]["bundle"]
        self.assertEqual(bundle["preferences"]["defaultModel"], "gemini-4-neon-xhigh")
        self.assertEqual(len(bundle["backlogItems"]), 1)
        self.assertGreaterEqual(len(bundle["backlogGroups"]), 1)
        # 11. ui_delete_backlog_group safely ungroups without deleting REQ-001
        self.assertEqual(responses[10]["result"]["structuredContent"]["result"]["ungroupedCount"], 1)
        # 12. open_team_board
        board = responses[11]["result"]["structuredContent"]
        self.assertEqual(board["pluginName"], "agent-team")
        self.assertFalse(board["modelLocked"])
        self.assertEqual(len(board["backlogItems"]), 1)
        self.assertEqual(board["backlogItems"][0]["groupName"], "")
        self.assertEqual(board["backlogItems"][0]["status"], "in_progress")

    def test_extract_boss_message_both_markers(self) -> None:
        new_raw = f"prefix {BOSS_MSG_START}\nhello new\n{BOSS_MSG_END}"
        old_raw = f"prefix {LEGACY_BOSS_MSG_START}\nhello old\n{LEGACY_BOSS_MSG_END}"
        self.assertEqual(extract_boss_message_text(new_raw, require_marker=True), "hello new")
        self.assertEqual(extract_boss_message_text(old_raw, require_marker=True), "hello old")

    def test_semantic_transcript_activity_focus_steps_files_and_commands(self) -> None:
        tp = self.root / "worker_transcript.jsonl"
        rows = [
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 10,
                "status": "DONE",
                "created_at": "2026-12-08T04:00:01Z",
                "tool_calls": [
                    {"name": "update_focus", "args": {"focus": "审核官方文档与双语侧栏"}},
                    {
                        "name": "update_steps",
                        "args": {
                            "steps": [
                                {"title": "检查断链", "status": "done"},
                                {"title": "同步中英文侧栏", "status": "in_progress"},
                                {"title": "执行全量构建", "status": "pending"},
                            ]
                        },
                    },
                ],
            },
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 12,
                "status": "DONE",
                "created_at": "2026-12-08T04:00:10Z",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": "/ws/docs/sidebars/manual.ts"}},
                    {"name": "read_file", "args": {"Path": "/ws/docs/sidebars/api.ts"}},
                ],
            },
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 14,
                "status": "DONE",
                "created_at": "2026-12-08T04:00:25Z",
                "thinking": "Aligning duplicate current.json files across locales.",
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": "/ws/docs/i18n/en/manual/current.json"}},
                    {"name": "edit_file", "args": {"Path": "/ws/docs/i18n/en/api/current.json"}},
                    {"name": "write_file", "args": {"Path": "/ws/docs/content/manual/intro.md"}},
                ],
            },
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 16,
                "status": "DONE",
                "created_at": "2026-12-08T04:00:40Z",
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": "/ws/docs/i18n/en/manual/current.json"}},
                ],
            },
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 18,
                "status": "DONE",
                "created_at": "2026-12-08T04:00:55Z",
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"toolSummary": "Validate docs build", "CommandLine": "npm run docs:validate"},
                    }
                ],
            },
            {"type": "GENERIC", "step_index": 19, "status": "DONE", "created_at": "2026-12-08T04:00:58Z"},
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 20,
                "status": "DONE",
                "created_at": "2026-12-08T04:01:05Z",
                "tool_calls": [
                    {"name": "post_message", "args": {"text": "@coordinator 校验全部通过"}},
                ],
            },
        ]
        tp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

        act = parse_transcript_activity(tp, limit=30)
        self.assertTrue(act["available"])
        self.assertEqual(act["currentFocus"], "审核官方文档与双语侧栏")
        self.assertEqual(len(act["steps"]), 3)
        self.assertEqual(act["steps"][1]["status"], "in_progress")

        # Touched files deduplicated & duplicate current.json disambiguated by parent dir
        touched = {f["path"]: f for f in act["touchedFiles"]}
        self.assertEqual(len(touched), 3)
        self.assertEqual(touched["/ws/docs/i18n/en/manual/current.json"]["count"], 2)
        self.assertNotEqual(
            touched["/ws/docs/i18n/en/manual/current.json"]["shortPath"],
            touched["/ws/docs/i18n/en/api/current.json"]["shortPath"],
        )
        self.assertIn("en/manual", touched["/ws/docs/i18n/en/manual/current.json"]["dir"])
        self.assertIn("en/api", touched["/ws/docs/i18n/en/api/current.json"]["dir"])
        self.assertTrue(touched["/ws/docs/content/manual/intro.md"]["isNew"])

        # Recent commands extracted cleanly
        self.assertEqual(len(act["recentCommands"]), 1)
        self.assertEqual(act["recentCommands"][0]["title"], "Validate docs build")
        self.assertEqual(act["recentCommands"][0]["command"], "npm run docs:validate")
        self.assertEqual(act["recentCommands"][0]["status"], "完成")

        # Chinese semantic headlines & categories
        by_step = {e["stepIndex"]: e for e in act["events"]}
        self.assertEqual(by_step[12]["category"], "read")
        self.assertEqual(by_step[12]["headline"], "查阅了 2 个文件")
        self.assertEqual(by_step[14]["category"], "edit")
        self.assertEqual(by_step[14]["headline"], "修改了 3 个文件")
        self.assertEqual(by_step[18]["category"], "cmd")
        self.assertIn("运行命令", by_step[18]["headline"])
        self.assertEqual(by_step[20]["category"], "swarm")
        self.assertEqual(by_step[20]["headline"], "在蜂群消息板同步进展")

    def test_background_task_keeps_worker_working_until_finished(self) -> None:
        from datetime import datetime, timezone

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        mgr_cid = "bg-mgr-001"
        wk_cid = "bg-wk-zhou"
        mgr_sys = self.brain_dir / mgr_cid / ".system_generated"
        wk_logs = self.brain_dir / wk_cid / ".system_generated" / "logs"
        (mgr_sys / "logs").mkdir(parents=True)
        (mgr_sys / "swarm").mkdir(parents=True)
        wk_logs.mkdir(parents=True)

        (mgr_sys / "logs" / "transcript.jsonl").write_text(
            json.dumps(
                {
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": now_iso,
                    "content": f"/swarm\n/team-manager\n{BOOTSTRAP_START}\n团队标题：后台任务验证\n[/AGENT_TEAM_CONSOLE_BOOTSTRAP]\n{BOSS_MSG_START}\n跑回归测试\n{BOSS_MSG_END}",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        # Worker ended its LLM turn while waiting on background dotnet test, so members.json has wake_mode='mentions'
        (mgr_sys / "swarm" / "members.json").write_text(
            json.dumps(
                {
                    "title": "后台任务验证",
                    "members": {
                        "coordinator": {"role": "coordinator", "wake_mode": "mentions"},
                        "build-zhou": {
                            "role": "worker",
                            "conversation_id": wk_cid,
                            "wake_mode": "mentions",
                            "workspace_mode": "inherit",
                            "killed": False,
                        },
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (mgr_sys / "swarm" / "board.jsonl").write_text(
            json.dumps({"seq": 1, "agent": "coordinator", "text": "@build-zhou 花名：周衍 请跑集成测试", "time": now_iso}, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )

        wk_tp = wk_logs / "transcript.jsonl"
        step_lines = [
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 100,
                "status": "DONE",
                "created_at": now_iso,
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {
                            "toolSummary": "Run CLI integration tests",
                            "CommandLine": "dotnet test --filter UniversalCliIntegrationTests",
                        },
                    }
                ],
            },
            {
                "type": "GENERIC",
                "step_index": 101,
                "status": "RUNNING",
                "created_at": now_iso,
                "content": f"Tool is running as a background task with task id: {wk_cid}/task-101\nTask Description: dotnet test --filter UniversalCliIntegrationTests",
            },
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 102,
                "status": "DONE",
                "created_at": now_iso,
                "content": "等待全部 21 项集成测试完成。",
            },
        ]
        wk_tp.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in step_lines) + "\n", encoding="utf-8")

        self.store.reconcile_brain_manager_sessions(force=True)
        dash1 = self.store.get_dashboard()
        emp1 = next(e for e in dash1["employees"] if e["id"] == "SWARM:build-zhou")
        self.assertEqual(emp1["status"], "working")
        self.assertIn("后台运行", emp1["currentActivity"])
        self.assertIn("Run CLI integration tests", emp1["currentActivity"])
        act1 = parse_transcript_activity(wk_tp)
        self.assertEqual(len(act1["activeBackgroundTasks"]), 1)
        self.assertEqual(act1["recentCommands"][0]["status"], "后台运行中")
        self.assertTrue(act1["isRunningHint"])

        # Now background task finishes via SYSTEM_MESSAGE and worker parks via swarm_wait -> status returns to idle
        step_lines.extend(
            [
                {
                    "type": "SYSTEM_MESSAGE",
                    "step_index": 103,
                    "status": "DONE",
                    "created_at": now_iso,
                    "content": f'[Message] sender={wk_cid}/task-101 content=Task id "{wk_cid}/task-101" finished with result:\nCommand exited with code 0.',
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 104,
                    "status": "DONE",
                    "created_at": now_iso,
                    "tool_calls": [{"name": "swarm_wait", "args": {}}],
                },
                {"type": "GENERIC", "step_index": 105, "status": "DONE", "created_at": now_iso, "content": "Waiting"},
            ]
        )
        wk_tp.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in step_lines) + "\n", encoding="utf-8")

        dash2 = self.store.get_dashboard()
        emp2 = next(e for e in dash2["employees"] if e["id"] == "SWARM:build-zhou")
        self.assertEqual(emp2["status"], "idle")
        act2 = parse_transcript_activity(wk_tp)
        self.assertEqual(len(act2["activeBackgroundTasks"]), 0)
        self.assertEqual(act2["recentCommands"][0]["status"], "完成")
        self.assertFalse(act2["isRunningHint"])


if __name__ == "__main__":
    unittest.main()
