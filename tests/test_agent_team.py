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
    INTAKE_BOOTSTRAP_START,
    LEGACY_BOOTSTRAP_START,
    LEGACY_BOSS_MSG_END,
    LEGACY_BOSS_MSG_START,
    TEMP_BOOTSTRAP_START,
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

    def list_conversations(self, page_size: int = 50, *, include_archived: bool = False):
        items = list(self.conversations.values())
        if not include_archived:
            items = [c for c in items if not (c.get("annotations") or {}).get("archived", False)]
        return items[:page_size]

    def update_conversation(self, conversation_id: str, *, archived=None, pinned=None, title=None):
        conv = self.conversations.get(conversation_id)
        if conv is None:
            return None
        ann = conv.setdefault("annotations", {})
        if archived is not None:
            ann["archived"] = bool(archived)
        if pinned is not None:
            ann["pinned"] = bool(pinned)
        if title is not None:
            ann["title"] = title
        return conv

    def get_conversation(self, conversation_id: str):
        return self.conversations.get(conversation_id)

    def delete_conversation(self, conversation_id: str) -> bool:
        self.deleted.append(conversation_id)
        self.conversations.pop(conversation_id, None)
        return True

    def create_manager_conversation(self, *, prompt: str, model: str, title: str, project_id, tags=None):
        self._counter += 1
        eff_tags = list(tags) if tags is not None else ["agent-team", "team-manager"]
        prefix = "intake-created" if "agent-team-intake" in eff_tags else "mgr-created"
        cid = f"{prefix}-{self._counter:03d}"
        self.created.append(
            {
                "cid": cid,
                "prompt": prompt,
                "model": model,
                "title": title,
                "project_id": project_id,
                "tags": eff_tags,
            }
        )
        self.conversations[cid] = {
            "id": cid,
            "metadata": {"projectId": project_id or "", "tags": eff_tags},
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

        # Dispatch updates status to in_progress, carries workspacePath, and defaults to pre-approved direct execution (no secondary confirmation)
        disp = self.store.dispatch_backlog_item("REQ-001", extra_instruction="优先落核心链路")
        self.assertEqual(disp["item"]["status"], "in_progress")
        self.assertEqual(disp["outboxItem"]["workspacePath"], ws_a)
        self.assertIn("免二次确认", disp["outboxItem"]["content"])
        self.assertIn("开工授权", disp["outboxItem"]["content"])
        self.assertNotIn("未经我明确同意不得直接改代码", disp["outboxItem"]["content"])

        # Explicit require_approval=True still opts in to pre-edit review on demand
        disp_review = self.store.dispatch_backlog_item("REQ-002", require_approval=True)
        self.assertIn("未经我明确同意不得直接改代码", disp_review["outboxItem"]["content"])
        self.assertNotIn("免二次确认", disp_review["outboxItem"]["content"])
        # Restore REQ-002 status to backlog for downstream portable roundtrip check
        self.store.update_backlog_item("REQ-002", status="backlog")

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

        # 5. Dispatch entire group: packs ONLY open (backlog/ready) items, skips done item, and defaults to direct implementation (no secondary confirmation)
        disp = self.store.dispatch_backlog_group("URP 渲染批次", extra_instruction="按依赖顺序直接落地")
        self.assertEqual(disp["groupName"], "URP 渲染批次")
        self.assertEqual(disp["dispatchedCount"], 2)
        self.assertEqual({x["id"] for x in disp["items"]}, {i1["id"], i2["id"]})
        self.assertEqual(self.store.get_backlog_item(i1["id"])["status"], "in_progress")
        self.assertEqual(self.store.get_backlog_item(i2["id"])["status"], "in_progress")
        self.assertEqual(self.store.get_backlog_item(i3["id"])["status"], "done")
        self.assertIn("【URP 渲染批次】", disp["outboxItem"]["content"])
        self.assertIn("免二次确认", disp["outboxItem"]["content"])
        self.assertNotIn("未经我明确同意不得直接改代码", disp["outboxItem"]["content"])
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
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "create_backlog_item",
                    "arguments": {
                        "item_type": "bug",
                        "title": "高 DPI 拖动窗口视口抖动",
                        "repro_steps": "1. 拖到 2x 屏幕\n2. 旋转视角",
                        "priority": "urgent",
                        "group_name": "待修 Bug 专项",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tools/call",
                "params": {
                    "name": "manage_backlog_group",
                    "arguments": {
                        "action": "batch_assign",
                        "name": "待修 Bug 专项",
                        "item_ids": ["REQ-001", "BUG-001"],
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "tools/call",
                "params": {
                    "name": "ui_upload_backlog_attachment",
                    "arguments": {
                        "data_base64": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=",
                        "filename": "dpi-bug.png",
                        "mime_type": "image/png",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 16,
                "method": "tools/call",
                "params": {
                    "name": "ui_set_preferences",
                    "arguments": {"intake_model": "gemini-3-flash"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 17,
                "method": "tools/call",
                "params": {
                    "name": "ui_send_intake_message",
                    "arguments": {"content": "帮我记一条高优 Bug 并整理分组"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 18,
                "method": "tools/call",
                "params": {"name": "ui_get_intake_chat", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 19,
                "method": "tools/call",
                "params": {"name": "ui_reset_intake_session", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {
                    "name": "manage_backlog_group",
                    "arguments": {"action": "upsert", "name": "模型测试分组", "color": "#EF4444"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {
                    "name": "manage_backlog_group",
                    "arguments": {"action": "delete", "name": "模型测试分组"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 22,
                "method": "tools/call",
                "params": {
                    "name": "save_handover_brief",
                    "arguments": {
                        "title": "Acme 总控首期述职交接",
                        "summary_markdown": "## 核心架构决策\n- 采用 Package-First 模块隔离",
                        "project_name": "AcmeCloud",
                        "generation_mode": "ai_summary",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 23,
                "method": "tools/call",
                "params": {"name": "list_handovers", "arguments": {"project": "AcmeCloud"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 24,
                "method": "tools/call",
                "params": {
                    "name": "ui_launch_successor_manager",
                    "arguments": {"handover_id": "HO-001", "title": "Acme 新总控"},
                },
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
        self.assertEqual(responses[0]["result"]["serverInfo"]["version"], "1.3.0")
        # 2. tools/list
        tool_names = {t["name"] for t in responses[1]["result"]["tools"]}
        self.assertIn("open_team_board", tool_names)
        self.assertIn("manage_backlog_group", tool_names)
        self.assertIn("save_handover_brief", tool_names)
        self.assertIn("list_handovers", tool_names)
        self.assertIn("ui_set_preferences", tool_names)
        self.assertIn("ui_set_conversation_archived", tool_names)
        self.assertIn("ui_extract_handover_draft", tool_names)
        self.assertIn("ui_save_handover", tool_names)
        self.assertIn("ui_delete_handover", tool_names)
        self.assertIn("ui_request_ai_handover", tool_names)
        self.assertIn("ui_launch_successor_manager", tool_names)
        self.assertIn("ui_upsert_custom_role", tool_names)
        self.assertIn("ui_upsert_backlog_group", tool_names)
        self.assertIn("ui_delete_backlog_group", tool_names)
        self.assertIn("ui_batch_assign_backlog_group", tool_names)
        self.assertIn("ui_dispatch_backlog_group", tool_names)
        self.assertIn("ui_upload_backlog_attachment", tool_names)
        self.assertIn("ui_get_attachment_preview", tool_names)
        self.assertIn("ui_get_intake_chat", tool_names)
        self.assertIn("ui_send_intake_message", tool_names)
        self.assertIn("ui_reset_intake_session", tool_names)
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
        # 13. create_backlog_item(item_type="bug")
        bug_item = responses[12]["result"]["structuredContent"]["item"]
        self.assertEqual(bug_item["id"], "BUG-001")
        self.assertEqual(bug_item["itemType"], "bug")
        self.assertIn("2x 屏幕", bug_item["reproSteps"])
        # 14. manage_backlog_group(batch_assign)
        self.assertEqual(responses[13]["result"]["structuredContent"]["updatedCount"], 2)
        # 15. ui_upload_backlog_attachment
        att = responses[14]["result"]["structuredContent"]["attachment"]
        self.assertTrue(Path(att["path"]).is_file())
        self.assertTrue(att["uri"].startswith("file://"))
        # 16. ui_set_preferences(intake_model)
        self.assertEqual(responses[15]["result"]["structuredContent"]["intakeModel"], "gemini-3-flash")
        # 17. ui_send_intake_message
        intake_outbox = responses[16]["result"]["structuredContent"]["outboxItem"]
        self.assertEqual(intake_outbox["channel"], "intake")
        self.assertEqual(intake_outbox["model"], "gemini-3-flash")
        # 18. ui_get_intake_chat
        intake_chat = responses[17]["result"]["structuredContent"]
        self.assertEqual(intake_chat["pendingCount"], 1)
        self.assertEqual(intake_chat["intakeModel"], "gemini-3-flash")
        # 19. ui_reset_intake_session
        self.assertTrue(responses[18]["result"]["structuredContent"]["result"]["cleared"])
        self.assertEqual(responses[18]["result"]["structuredContent"]["intakeChat"]["pendingCount"], 0)
        # 20-21. manage_backlog_group upsert & delete
        self.assertEqual(responses[19]["result"]["structuredContent"]["group"]["name"], "模型测试分组")
        self.assertEqual(responses[20]["result"]["structuredContent"]["deletedGroup"], "模型测试分组")
        # 22-24. save_handover_brief -> list_handovers -> ui_launch_successor_manager
        ho = responses[21]["result"]["structuredContent"]["handover"]
        self.assertEqual(ho["id"], "HO-001")
        self.assertEqual(ho["generationMode"], "ai_summary")
        self.assertEqual(responses[22]["result"]["structuredContent"]["count"], 1)
        succ = responses[23]["result"]["structuredContent"]
        self.assertEqual(succ["outboxItem"]["action"], "new_session")
        self.assertIn("HO-001", succ["outboxItem"]["content"])
        self.assertIn("Package-First", succ["outboxItem"]["content"])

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

    def test_backlog_bug_attachments_and_portable_roundtrip(self) -> None:
        tiny_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
        saved = self.store.save_backlog_attachment(
            data_base64=tiny_png_b64,
            filename="viewport-jitter.png",
            mime_type="image/png",
        )
        self.assertTrue(Path(saved["path"]).is_file())
        self.assertIn("attachments", saved["path"])

        preview = self.store.get_attachment_preview(saved["path"])
        self.assertTrue(preview["dataUrl"].startswith("data:image/png;base64,"))
        self.assertGreater(preview["sizeBytes"], 10)

        feat = self.store.create_backlog_item(
            title="支持自定义快捷键",
            item_type="feature",
            priority="normal",
        )["item"]
        bug = self.store.create_backlog_item(
            title="高 DPI 副屏旋转镜头抖动",
            item_type="bug",
            description="跨屏缩放比变化未同步投影矩阵。",
            repro_steps="1. 切 PlayMode\n2. 拖到 2x 屏旋转镜头",
            attachments=[saved],
            priority="urgent",
            group_name="待修 Bug 专项",
            project_name="AcmeStudio",
        )["item"]
        self.assertEqual(feat["id"], "REQ-001")
        self.assertEqual(feat["itemType"], "feature")
        self.assertEqual(bug["id"], "BUG-001")
        self.assertEqual(bug["itemType"], "bug")
        self.assertEqual(len(bug["attachments"]), 1)

        only_bugs = self.store.list_backlog_items(item_type="bug")
        only_feats = self.store.list_backlog_items(item_type="feature")
        self.assertEqual([x["id"] for x in only_bugs], ["BUG-001"])
        self.assertEqual([x["id"] for x in only_feats], ["REQ-001"])

        dash = self.store.get_dashboard()
        self.assertEqual(dash["stats"]["backlogBugOpenCount"], 1)
        self.assertEqual(dash["stats"]["backlogFeatureOpenCount"], 1)

        # Bug dispatch includes repro steps, screenshot path + read_file hint, and regression test ask
        dispatched = self.store.dispatch_backlog_item("BUG-001", extra_instruction="优先排查 DPI 回调")
        msg_body = dispatched["outboxItem"]["content"]
        self.assertIn("Bug 缺陷单", msg_body)
        self.assertIn("BUG-001", msg_body)
        self.assertIn("复现步骤", msg_body)
        self.assertIn("read_file", msg_body)
        self.assertIn(saved["path"], msg_body)
        self.assertIn("回归测试", msg_body)

        # Portable export/import preserves itemType, reproSteps, attachments, and intakeModel
        self.store.update_preferences(intake_model="gemini-3-flash")
        bundle = self.store.export_portable_state()
        self.assertEqual(bundle["preferences"]["intakeModel"], "gemini-3-flash")

        store2 = TeamStore(
            self.root / "data_m2",
            brain_root=self.brain_dir,
            auto_discover_brain=False,
            state_dir=self.root / "state_m2",
        )
        store2.import_portable_state(bundle, merge=False)
        self.assertEqual(store2.get_preferences()["intakeModel"], "gemini-3-flash")
        restored_bug = store2.get_backlog_item("BUG-001")
        self.assertEqual(restored_bug["itemType"], "bug")
        self.assertIn("2x 屏", restored_bug["reproSteps"])
        self.assertEqual(len(restored_bug["attachments"]), 1)

    def test_intake_assistant_bridge_isolation_and_lifecycle(self) -> None:
        ws = self.root / "proj_alpha"
        ws.mkdir()
        self.store.update_preferences(
            default_model="gemini-3.1-pro-high",
            intake_model="gemini-3-flash",
            auto_archive_team_sessions=True,
            default_workspace_path=str(ws),
        )
        tiny_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
        shot = self.store.save_backlog_attachment(
            data_base64=tiny_png_b64,
            filename="crash.png",
            mime_type="image/png",
        )

        # Enqueue an intake message (uses dedicated intake_model, NOT Chief Manager's default_model)
        enq = self.store.enqueue_intake_message(
            content="导出时偶发闪退，帮我记个 Bug 放进「待修 Bug 专项」",
            attachments=[shot],
        )
        self.assertEqual(enq["outboxItem"]["channel"], "intake")
        self.assertEqual(enq["outboxItem"]["model"], "gemini-3-flash")
        self.assertIn(shot["path"], enq["outboxItem"]["content"])

        # Manager chat outbox MUST NOT show intake messages!
        mgr_chat = self.store.get_manager_chat()
        self.assertEqual(mgr_chat["pendingCount"], 0)
        self.assertEqual(len(mgr_chat["outbox"]), 0)

        client = FakeConversationClient(
            projects=[{"projectId": "proj-alpha-1", "workspacePath": str(ws), "name": "proj_alpha"}]
        )
        daemon = ManagerBridgeDaemon(store=self.store, client=client, workspace_path=str(ws))
        worked = daemon.process_one()
        self.assertTrue(worked)
        self.assertEqual(len(client.created), 1)
        created = client.created[0]
        self.assertEqual(created["model"], "gemini-3-flash")
        self.assertEqual(created["tags"], ["agent-team-intake"])
        self.assertIn(INTAKE_BOOTSTRAP_START, created["prompt"])
        self.assertNotIn("/swarm", created["prompt"])
        self.assertNotIn("/team-manager", created["prompt"])

        # Chief Manager sessions must remain completely untouched, even after bridge discovery!
        self.assertEqual(len(self.store.get_dashboard()["managers"]), 0)
        synced = daemon._discover_existing_managers(force=True)
        self.assertEqual(synced, 0)
        self.assertEqual(len(self.store.get_dashboard()["managers"]), 0)

        intake_sess = self.store.get_intake_session()
        self.assertIsNotNone(intake_sess)
        self.assertEqual(intake_sess["conversationId"], created["cid"])
        self.assertEqual(intake_sess["runState"], "RUN_STATE_RUNNING")
        # Auto-archived by default (autoArchiveTeamSessions=True) to protect from accidental sidebar deletion
        self.assertTrue(intake_sess["sidebarArchived"])
        self.assertTrue(client.conversations[created["cid"]]["annotations"]["archived"])

        # Hook Stop marks intake session idle
        self.assertTrue(self.store.record_hook_stop(conversation_id=created["cid"]))
        self.assertEqual(self.store.get_intake_session()["runState"], "RUN_STATE_IDLE")

        # Second turn routes as follow-up to the SAME intake conversation and keeps it archived
        self.store.enqueue_intake_message(content="再顺便帮我建个新分组")
        self.assertTrue(daemon.process_one())
        self.assertEqual(len(client.created), 1)
        self.assertEqual(len(client.followups), 1)
        self.assertEqual(client.followups[0]["cid"], created["cid"])
        self.assertEqual(client.followups[0]["model"], "gemini-3-flash")
        self.assertTrue(client.conversations[created["cid"]]["annotations"]["archived"])

        # Explicit unarchive ("侧栏显身") works and is respected on subsequent follow-up turns
        self.store.enqueue_set_archived(created["cid"], archived=False)
        self.assertTrue(daemon.process_one())
        self.assertFalse(client.conversations[created["cid"]]["annotations"]["archived"])
        self.assertFalse(self.store.get_intake_session()["sidebarArchived"])
        self.store.enqueue_intake_message(content="我已打开原会话继续补充一条")
        self.assertTrue(daemon.process_one())
        self.assertFalse(client.conversations[created["cid"]]["annotations"]["archived"])

        # Explicit re-archive hides it again
        self.store.enqueue_set_archived(created["cid"], archived=True)
        self.assertTrue(daemon.process_one())
        self.assertTrue(client.conversations[created["cid"]]["annotations"]["archived"])
        self.assertTrue(self.store.get_intake_session()["sidebarArchived"])

        # Also verify Chief Manager auto-archive + discovery of archived managers via include_archived=True
        self.store.enqueue_boss_message(content="启动主项目研发总控", workspace_path=str(ws))
        self.assertTrue(daemon.process_one())
        mgr_cid = self.store.get_active_manager_id()
        self.assertIsNotNone(mgr_cid)
        self.assertTrue(client.conversations[mgr_cid]["annotations"]["archived"])
        self.assertTrue(self.store.get_dashboard()["activeManager"]["sidebarArchived"])

        # Bridge runtime sync transitions intake runState when LS reports IDLE
        client.conversations[created["cid"]]["state"]["runState"] = "RUN_STATE_IDLE"
        daemon._sync_active_manager_state(force=True)
        self.assertEqual(self.store.get_intake_session()["runState"], "RUN_STATE_IDLE")

        # Reset intake session clears intake session cleanly
        cleared = self.store.clear_intake_session()
        self.assertTrue(cleared["cleared"])
        self.assertIsNone(self.store.get_intake_session())

    def test_handover_extraction_succession_and_cross_machine_portability(self) -> None:
        # Default autoArchiveTeamSessions must be False (non-intrusive by default)
        self.assertFalse(self.store.get_preferences()["autoArchiveTeamSessions"])

        ws = self.root / "proj_engine"
        ws.mkdir()
        mgr_cid = "old-mgr-999"
        mgr_sys = self.brain_dir / mgr_cid / ".system_generated"
        (mgr_sys / "logs").mkdir(parents=True)
        (mgr_sys / "swarm").mkdir(parents=True)
        tpath = mgr_sys / "logs" / "transcript.jsonl"
        tpath.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "USER_INPUT",
                            "status": "DONE",
                            "created_at": "2026-12-08T08:00:00Z",
                            "content": f"{BOSS_MSG_START}\n先完成核心渲染边界梳理，保持 Package-First\n{BOSS_MSG_END}",
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": "2026-12-08T08:05:00Z",
                            "content": "已安排林屿与温宁完成首期边界核对，单元测试全部通过。",
                        },
                        ensure_ascii=False,
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (mgr_sys / "swarm" / "members.json").write_text(
            json.dumps(
                {
                    "title": "旧引擎总控",
                    "members": {
                        "coordinator": {"role": "coordinator", "wake_mode": "mentions"},
                        "backend-lin": {
                            "role": "worker",
                            "conversation_id": "wk-lin",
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
            json.dumps(
                {"seq": 1, "agent": "coordinator", "text": "@backend-lin 花名：林屿 负责底层核心渲染与接口契约", "time": "2026-12-08T08:01:00Z"},
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        self.store.init_manager_session(
            mgr_cid,
            title="旧引擎总控",
            workspace_path=str(ws),
            transcript_path=str(tpath),
        )
        self.store.create_backlog_item(
            title="高 DPI 抖动修复",
            item_type="bug",
            priority="urgent",
            project_name="proj_engine",
            workspace_path=str(ws),
        )

        # 1. Offline 0-token auto extraction captures roster, boss directives, manager summary, open bugs & local log paths
        draft = self.store.extract_handover_draft(mgr_cid)["draft"]
        self.assertIn("林屿", draft["summaryMarkdown"])
        self.assertIn("Package-First", draft["summaryMarkdown"])
        self.assertIn("BUG-001", draft["summaryMarkdown"])
        self.assertEqual(len(draft["rosterSnapshot"]), 1)
        self.assertEqual(draft["rosterSnapshot"][0]["name"], "林屿")
        self.assertTrue(Path(draft["sourceTranscriptPath"]).is_file())
        self.assertTrue(Path(draft["sourceBoardPath"]).is_file())

        saved = self.store.save_handover(
            title=draft["title"],
            summary_markdown=draft["summaryMarkdown"],
            source_manager_id=mgr_cid,
            source_manager_title=draft["sourceManagerTitle"],
            project_name=draft["projectName"],
            workspace_path=draft["workspacePath"],
            roster_snapshot=draft["rosterSnapshot"],
            source_transcript_path=draft["sourceTranscriptPath"],
            source_board_path=draft["sourceBoardPath"],
            generation_mode="auto",
        )["handover"]
        self.assertEqual(saved["id"], "HO-001")
        self.assertTrue(saved["hasLocalLogs"])

        # 2. AI deep handover request enqueues standard prompt asking Chief Manager to call save_handover_brief
        ai_req = self.store.request_ai_handover(mgr_cid, extra_focus="重点保留渲染接口边界")
        self.assertIn("save_handover_brief", ai_req["outboxItem"]["content"])
        self.assertIn("渲染接口边界", ai_req["outboxItem"]["content"])

        # 3. Launch successor manager on SAME machine defaults to full roster restoration + read-only log pointers + explicit auto_archive_successor
        launched = self.store.launch_successor_manager(
            "HO-001",
            workspace_path=str(ws),
            title="全新 proj_engine 总控",
            archive_source=True,
            restore_roster=True,
            auto_archive_successor=True,
        )
        self.assertEqual(launched["outboxItem"]["action"], "new_session")
        self.assertEqual(launched["outboxItem"]["title"], "全新 proj_engine 总控")
        self.assertEqual(launched["restoredRosterCount"], 1)
        self.assertTrue(launched["autoArchiveSuccessor"])
        self.assertTrue(launched["outboxItem"]["autoArchive"])
        self.assertIn("HO-001", launched["outboxItem"]["content"])
        self.assertIn("原班蜂群团队一键复编清单", launched["outboxItem"]["content"])
        self.assertIn("backend-lin", launched["outboxItem"]["content"])
        self.assertIn("林屿", launched["outboxItem"]["content"])
        self.assertIn("主动并行分身机制", launched["outboxItem"]["content"])
        self.assertIn("严禁修改任何代码", launched["outboxItem"]["content"])
        self.assertIn(str(tpath), launched["outboxItem"]["content"])
        self.assertIsNotNone(launched["archivedSource"])
        self.assertTrue(launched["archivedSource"]["archived"])

        # 3b. Bridge delivers successor manager with auto_archive=True even though global pref is False,
        # and self-heals if host resets archived=False during turn, while respecting explicit unarchive!
        client = FakeConversationClient(
            projects=[{"projectId": "proj-engine-1", "workspacePath": str(ws), "name": "proj_engine"}]
        )
        daemon = ManagerBridgeDaemon(store=self.store, client=client, workspace_path=str(ws))
        while daemon.process_one():
            pass
        new_cid = self.store.get_active_manager_id()
        self.assertIsNotNone(new_cid)
        self.assertNotEqual(new_cid, mgr_cid)
        self.assertTrue(client.conversations[new_cid]["annotations"].get("archived"))
        self.assertTrue(self.store.get_dashboard()["activeManager"]["desiredArchived"])
        # Simulate host flipping archived back to False -> bridge sync must self-heal to True
        client.conversations[new_cid]["annotations"]["archived"] = False
        daemon._sync_active_manager_state(force=True)
        self.assertTrue(client.conversations[new_cid]["annotations"]["archived"])
        # Explicit user unarchive ("侧栏显身") clears desiredArchived and is NOT overridden by sync
        self.store.enqueue_set_archived(new_cid, archived=False)
        while daemon.process_one():
            pass
        self.assertFalse(client.conversations[new_cid]["annotations"]["archived"])
        self.assertFalse(self.store.get_dashboard()["activeManager"]["desiredArchived"])
        daemon._sync_active_manager_state(force=True)
        self.assertFalse(client.conversations[new_cid]["annotations"]["archived"])

        # 3c. Optional opt-out restore_roster=False keeps lightweight standby without immediately spawning workers
        launched_lazy = self.store.launch_successor_manager(
            "HO-001",
            workspace_path=str(ws),
            restore_roster=False,
        )
        self.assertEqual(launched_lazy["restoredRosterCount"], 0)
        self.assertIn("不要立即拉起蜂群员工", launched_lazy["outboxItem"]["content"])

        # 4. Cross-machine portable export/import roundtrip preserves HO-001 cleanly
        bundle = self.store.export_portable_state()
        self.assertEqual(len(bundle["handovers"]), 1)
        store_m2 = TeamStore(
            self.root / "data_ho_m2",
            brain_root=self.brain_dir,
            auto_discover_brain=False,
            state_dir=self.root / "state_ho_m2",
        )
        imp = store_m2.import_portable_state(bundle, merge=False)
        self.assertEqual(imp["importedHandovers"], 1)
        restored = store_m2.get_handover("HO-001")
        self.assertIn("Package-First", restored["summaryMarkdown"])
        self.assertEqual(restored["rosterSnapshot"][0]["name"], "林屿")

    def test_temp_consultant_lifecycle_isolation_distill_and_dismiss(self) -> None:
        ws = self.root / "proj_temp"
        ws.mkdir()
        self.store.update_preferences(
            default_model="gemini-3.1-pro-high",
            auto_archive_team_sessions=False,
            default_workspace_path=str(ws),
        )
        # Seed a handover so the temp consultant can optionally inherit project context
        ho = self.store.save_handover(
            title="核心架构交接",
            summary_markdown="## 1. 架构决策\n- 严格遵循模块隔离与零向前兼容层。",
            project_name="proj_temp",
            workspace_path=str(ws),
        )["handover"]

        tiny_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
        shot = self.store.save_backlog_attachment(
            data_base64=tiny_png_b64,
            filename="mockup.png",
            mime_type="image/png",
        )

        # 1. Create two simultaneous temp consultants (one with opening msg + HO + screenshot, one idle room)
        res1 = self.store.create_temp_consultant(
            title="权限系统重构方案",
            persona_id="architect",
            workspace_path=str(ws),
            model="gemini-3-flash",
            handover_id=ho["id"],
            auto_archive=True,
            initial_message="帮我对比 RBAC 和 ABAC 两种权限模型在当前仓库的落地成本",
            attachments=[shot],
        )
        tc1 = res1["consultant"]
        self.assertEqual(tc1["id"], "TMP-001")
        self.assertEqual(tc1["personaId"], "architect")
        self.assertEqual(tc1["model"], "gemini-3-flash")
        self.assertEqual(tc1["handoverId"], ho["id"])
        self.assertTrue(tc1["autoArchive"])
        self.assertIsNotNone(res1["outboxItem"])
        self.assertEqual(res1["outboxItem"]["channel"], "temp:TMP-001")
        self.assertIn(shot["path"], res1["outboxItem"]["content"])

        res2 = self.store.create_temp_consultant(
            title="新设置页交互脑暴",
            persona_id="product",
            workspace_path=str(ws),
            auto_archive=False,
        )
        tc2 = res2["consultant"]
        self.assertEqual(tc2["id"], "TMP-002")
        self.assertIsNone(res2["outboxItem"])

        # Manager and intake channels remain completely isolated (0 pending messages)
        self.assertEqual(self.store.get_manager_chat()["pendingCount"], 0)
        self.assertEqual(self.store.get_intake_chat()["pendingCount"], 0)
        self.assertEqual(self.store.get_dashboard()["stats"]["tempConsultantCount"], 2)

        # 2. Bridge processes temp:TMP-001 -> creates isolated conversation with tag agent-team-temp, HO injected, auto-archived
        client = FakeConversationClient(
            projects=[{"projectId": "proj-temp-1", "workspacePath": str(ws), "name": "proj_temp"}]
        )
        daemon = ManagerBridgeDaemon(store=self.store, client=client, workspace_path=str(ws))
        self.assertTrue(daemon.process_one())
        self.assertEqual(len(client.created), 1)
        created = client.created[0]
        self.assertEqual(created["model"], "gemini-3-flash")
        self.assertEqual(created["tags"], ["agent-team-temp"])
        self.assertIn(TEMP_BOOTSTRAP_START, created["prompt"])
        self.assertIn("严禁修改任何仓库源码", created["prompt"])
        self.assertIn("零向前兼容层", created["prompt"])
        self.assertNotIn("/swarm", created["prompt"])
        self.assertNotIn("/team-manager", created["prompt"])
        self.assertTrue(client.conversations[created["cid"]]["annotations"]["archived"])

        # Manager discovery must NEVER pick up agent-team-temp conversations!
        self.assertEqual(daemon._discover_existing_managers(force=True), 0)
        self.assertEqual(len(self.store.get_dashboard()["managers"]), 0)

        tc1_live = self.store.get_temp_consultant("TMP-001")
        self.assertEqual(tc1_live["conversationId"], created["cid"])
        self.assertTrue(tc1_live["sidebarArchived"])
        self.assertEqual(tc1_live["runState"], "RUN_STATE_RUNNING")

        # 3. Stop hook transitions temp consultant to IDLE
        self.assertTrue(self.store.record_hook_stop(conversation_id=created["cid"]))
        self.assertEqual(self.store.get_temp_consultant("TMP-001")["runState"], "RUN_STATE_IDLE")

        # 4. Distill to backlog routes as follow-up on the SAME conversation and keeps archive state
        distilled = self.store.distill_temp_to_backlog(
            "TMP-001",
            group_name="权限安全升级",
            item_type="feature",
            extra_note="拆成服务端和控制台两条",
        )
        self.assertEqual(distilled["outboxItem"]["action"], "send")
        self.assertEqual(distilled["outboxItem"]["channel"], "temp:TMP-001")
        self.assertIn("create_backlog_item", distilled["outboxItem"]["content"])
        self.assertIn("权限安全升级", distilled["outboxItem"]["content"])
        self.assertTrue(daemon.process_one())
        self.assertEqual(len(client.created), 1)
        self.assertEqual(len(client.followups), 1)
        self.assertEqual(client.followups[0]["cid"], created["cid"])
        self.assertTrue(client.conversations[created["cid"]]["annotations"]["archived"])

        # 5. Unarchive & re-sync works for temp consultant too
        self.store.enqueue_set_archived(created["cid"], archived=False)
        self.assertTrue(daemon.process_one())
        self.assertFalse(client.conversations[created["cid"]]["annotations"]["archived"])
        self.assertFalse(self.store.get_temp_consultant("TMP-001")["sidebarArchived"])

        # 6. Dismiss temp consultant deletes DB row and queues remote conversation deletion
        dismissed = self.store.dismiss_temp_consultant("TMP-001", delete_remote=True)
        self.assertEqual(dismissed["dismissedId"], "TMP-001")
        self.assertTrue(dismissed["deleteQueued"])
        self.assertEqual(len(self.store.list_temp_consultants()), 1)
        self.assertTrue(daemon.process_one())
        self.assertIn(created["cid"], client.deleted)

        # 7. MCP Stdio E2E verification for all 5 ui_*_temp_* tools
        mcp_script = REPO_ROOT / "server" / "agent_team_mcp.py"
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "ui_create_temp_consultant",
                    "arguments": {"title": "MCP 临时顾问验证", "persona_id": "brainstorm"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "ui_send_temp_message",
                    "arguments": {"temp_id": "TMP-003", "content": "先给三个创意方向"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "ui_get_temp_chat", "arguments": {"temp_id": "TMP-003"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "ui_distill_temp_to_backlog",
                    "arguments": {"temp_id": "TMP-003", "group_name": "灵感库", "item_type": "feature"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "ui_dismiss_temp_consultant", "arguments": {"temp_id": "TMP-003"}},
            },
        ]
        stdin_text = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"
        proc = subprocess.run(
            [
                sys.executable,
                str(mcp_script),
                "--data-dir",
                str(self.data_dir),
                "--brain-dir",
                str(self.brain_dir),
                "--state-dir",
                str(self.state_dir),
            ],
            input=stdin_text,
            text=True,
            capture_output=True,
            timeout=15,
            check=True,
        )
        resps = {json.loads(line)["id"]: json.loads(line)["result"] for line in proc.stdout.splitlines() if line.strip()}
        self.assertFalse(resps[2].get("isError", False))
        self.assertEqual(resps[2]["structuredContent"]["consultant"]["id"], "TMP-003")
        self.assertEqual(resps[3]["structuredContent"]["outboxItem"]["channel"], "temp:TMP-003")
        self.assertEqual(resps[4]["structuredContent"]["pendingCount"], 1)
        self.assertIn("灵感库", resps[5]["structuredContent"]["outboxItem"]["content"])
        self.assertEqual(resps[6]["structuredContent"]["result"]["dismissedId"], "TMP-003")

    def test_ui_hot_reload_bundle_runtime_meta_and_bridge_restart(self) -> None:
        mcp_script = REPO_ROOT / "server" / "agent_team_mcp.py"
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "resources/read",
                "params": {"uri": "ui://agent-team/console.html"},
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "ui_get_dashboard", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "ui_get_latest_ui_bundle", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "ui_restart_bridge", "arguments": {}},
            },
        ]
        stdin_text = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"
        proc = subprocess.run(
            [
                sys.executable,
                str(mcp_script),
                "--data-dir",
                str(self.data_dir),
                "--brain-dir",
                str(self.brain_dir),
                "--state-dir",
                str(self.state_dir),
            ],
            input=stdin_text,
            text=True,
            capture_output=True,
            timeout=15,
            check=True,
        )
        resps = {json.loads(line)["id"]: json.loads(line)["result"] for line in proc.stdout.splitlines() if line.strip()}

        # 1. resources/read injects window.__AGENT_TEAM_UI_META__ with real plugin version and 8-char hash
        html_text = resps[2]["contents"][0]["text"]
        self.assertIn("window.__AGENT_TEAM_UI_META__ =", html_text)
        self.assertNotIn("/*__AGENT_TEAM_UI_META__*/", html_text)

        # 2. ui_get_dashboard attaches runtime version & UI fingerprint metadata
        dash = resps[3]["structuredContent"]
        rt = dash.get("runtime") or {}
        self.assertEqual(rt.get("pluginVersion"), "1.3.0")
        self.assertEqual(rt.get("serverVersion"), "1.3.0")
        self.assertEqual(len(rt.get("uiBuildHash") or ""), 8)
        self.assertIn(rt["uiBuildHash"], html_text)

        # 3. ui_get_latest_ui_bundle extracts complete CSS / DOM / JS with matching buildHash
        bundle = resps[4]["structuredContent"]
        self.assertFalse(resps[4].get("isError", False))
        self.assertEqual(bundle["version"], "1.3.0")
        self.assertEqual(bundle["buildHash"], rt["uiBuildHash"])
        self.assertGreater(len(bundle["css"]), 1000)
        self.assertGreater(len(bundle["bodyHtml"]), 1000)
        self.assertGreater(len(bundle["scriptJs"]), 1000)
        self.assertIn("hotReloadUi", bundle["scriptJs"])

        # 4. ui_restart_bridge enqueues internal restart_bridge action hidden from user outbox counts,
        # and ManagerBridgeDaemon.process_one() cleanly calls stop() so Antigravity respawns a fresh process.
        self.assertFalse(resps[5].get("isError", False))
        self.assertEqual(resps[5]["structuredContent"]["outboxItem"]["action"], "restart_bridge")
        self.assertEqual(self.store.get_bridge_status()["pendingCount"], 0)
        self.assertEqual(self.store.list_outbox_items(), [])

        client = FakeConversationClient()
        daemon = ManagerBridgeDaemon(store=self.store, client=client)
        self.assertTrue(daemon._running)
        processed = daemon.process_one()
        self.assertTrue(processed)
        self.assertFalse(daemon._running)

    def test_temp_consultant_spawn_peer_ui_designer_backlog_link_and_inplace_update(self) -> None:
        ws = self.root / "proj_ui_collab"
        ws.mkdir()
        self.store.update_preferences(default_workspace_path=str(ws))
        # Seed an active manager + employee ("陈墨" / frontend-chen) + an existing REQ-001
        self.store.init_manager_session("mgr-ui-1", title="主研发总控", workspace_path=str(ws))
        self.store.register_employee(
            conversation_id="emp-chen-01",
            name="陈墨",
            role_id="frontend",
            responsibilities="负责编辑器与控制台界面交互规范",
            manager_conversation_id="mgr-ui-1",
        )
        req = self.store.create_backlog_item(
            title="节点配置面板交互升级",
            item_type="feature",
            description="支持多级属性分组折叠与实时预览联动。",
            group_name="体验升级",
            project_name="proj_ui_collab",
            workspace_path=str(ws),
            priority="high",
            status="backlog",
        )["item"]

        # 1. Create parent architect temp consultant TMP-001
        parent = self.store.create_temp_consultant(
            title="配置系统整体方案",
            persona_id="architect",
            workspace_path=str(ws),
            backlog_item_id=req["id"],
        )["consultant"]
        self.assertEqual(parent["id"], "TMP-001")
        self.assertEqual(parent["backlogItemId"], req["id"])

        # 2. Via MCP stdio (model-visible tools), TMP-001 spawns peer UI designer TMP-002 referencing 陈墨 + REQ-001
        mcp_script = REPO_ROOT / "server" / "agent_team_mcp.py"
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "create_temp_consultant",
                    "arguments": {
                        "title": "节点配置面板 HTML 交互预览",
                        "persona_id": "ui_designer",
                        "initial_message": "请结合 REQ-001 的多级折叠诉求，在隔离预览目录产出单文件可交互 HTML 预览。",
                        "workspace_path": str(ws),
                        "backlog_item_id": req["id"],
                        "reference_role": "陈墨",
                        "spawned_by": "TMP-001",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_temp_consultants", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "ui_distill_temp_to_backlog",
                    "arguments": {
                        "temp_id": "TMP-002",
                        "target_item_id": req["id"],
                        "group_name": "体验升级",
                        "extra_note": "把 HTML 预览路径附上并标注建议由陈墨落地",
                    },
                },
            },
        ]
        stdin_text = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"
        proc = subprocess.run(
            [
                sys.executable,
                str(mcp_script),
                "--data-dir",
                str(self.data_dir),
                "--brain-dir",
                str(self.brain_dir),
                "--state-dir",
                str(self.state_dir),
            ],
            input=stdin_text,
            text=True,
            capture_output=True,
            timeout=15,
            check=True,
        )
        resps = {json.loads(line)["id"]: json.loads(line)["result"] for line in proc.stdout.splitlines() if line.strip()}
        self.assertFalse(resps[2].get("isError", False))
        child = resps[2]["structuredContent"]["consultant"]
        self.assertEqual(child["id"], "TMP-002")
        self.assertEqual(child["personaId"], "ui_designer")
        self.assertEqual(child["backlogItemId"], req["id"])
        self.assertEqual(child["referenceRole"], "陈墨")
        self.assertEqual(child["spawnedBy"], "TMP-001")
        self.assertTrue(Path(child["previewDir"]).is_dir())

        # list_temp_consultants returns both TMP-001 and TMP-002
        self.assertEqual(resps[3]["structuredContent"]["count"], 2)

        # In-place update distill prompt instructs update_backlog_item on REQ-001 instead of duplicate create
        distill_prompt = resps[4]["structuredContent"]["outboxItem"]["content"]
        self.assertIn("update_backlog_item", distill_prompt)
        self.assertIn(req["id"], distill_prompt)
        self.assertIn("不要重复创建新需求单", distill_prompt)

        # 3. Bridge boots TMP-002 with full linked REQ-001 context, 陈墨 role reference, isolated previewDir & peer rules
        client = FakeConversationClient(
            projects=[{"projectId": "proj-ui-1", "workspacePath": str(ws), "name": "proj_ui_collab"}]
        )
        daemon = ManagerBridgeDaemon(store=self.store, client=client, workspace_path=str(ws))
        self.assertTrue(daemon.process_one())
        created_cid = self.store.get_temp_consultant("TMP-002")["conversationId"]
        self.assertTrue(created_cid)
        boot_prompt = client.created[0]["prompt"]
        self.assertIn("UI 交互原型顾问", boot_prompt)
        self.assertIn("TMP-001", boot_prompt)
        self.assertIn(req["id"], boot_prompt)
        self.assertIn("支持多级属性分组折叠", boot_prompt)
        self.assertIn("陈墨", boot_prompt)
        self.assertIn("负责编辑器与控制台界面交互规范", boot_prompt)
        self.assertIn(child["previewDir"], boot_prompt)
        self.assertIn("update_backlog_item", boot_prompt)
        self.assertIn("create_temp_consultant", boot_prompt)

    def test_overnight_serial_dispatch_queue_safety_debounce_blocking_and_handoff(self) -> None:
        from datetime import datetime, timedelta, timezone

        ws = self.root / "proj_overnight"
        ws.mkdir()
        self.store.update_preferences(default_workspace_path=str(ws))
        mgr_cid = "mgr-night-001"
        self.store.init_manager_session(mgr_cid, title="通宵自动总控", workspace_path=str(ws))
        # Group 1 & Group 2
        self.store.create_backlog_item(
            title="组一核心重构", group_name="第一批重构", workspace_path=str(ws), priority="high", status="ready"
        )
        g2_a = self.store.create_backlog_item(
            title="组二任务 A", group_name="第二批扩展", workspace_path=str(ws), priority="high", status="ready"
        )["item"]
        g2_b = self.store.create_backlog_item(
            title="组二任务 B", group_name="第二批扩展", workspace_path=str(ws), priority="normal", status="backlog"
        )["item"]
        g3 = self.store.create_backlog_item(
            title="组三收尾单", group_name="第三批收尾", workspace_path=str(ws), priority="low", status="ready"
        )["item"]

        # 1. Enqueue Group 2 & Group 3 (must keep their backlog items in ready/backlog, NOT premature in_progress!)
        q1 = self.store.enqueue_dispatch_queue(kind="group", target_ref="第二批扩展", extra_instruction="按依赖推进")["entry"]
        q2 = self.store.enqueue_dispatch_queue(kind="item", target_ref=g3["id"], start_new_manager=True)["entry"]
        self.assertEqual(q1["id"], "DQ-001")
        self.assertEqual(q2["id"], "DQ-002")
        self.assertEqual(self.store.get_backlog_item(g2_a["id"])["status"], "ready")
        self.assertEqual(self.store.get_backlog_item(g2_b["id"])["status"], "backlog")
        # Duplicate enqueue is rejected cleanly
        with self.assertRaises(ValueError):
            self.store.enqueue_dispatch_queue(kind="group", target_ref="第二批扩展")

        # Reorder test: move DQ-002 up, then back down
        self.store.reorder_dispatch_queue_item("DQ-002", "up")
        self.assertEqual([x["id"] for x in self.store.list_dispatch_queue()], ["DQ-002", "DQ-001"])
        self.store.reorder_dispatch_queue_item("DQ-002", "down")
        self.assertEqual([x["id"] for x in self.store.list_dispatch_queue()], ["DQ-001", "DQ-002"])

        t0 = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)

        # 2. While Group 1 is actively running (manager RUN_STATE_RUNNING), queue MUST hold
        self.store.update_manager_runtime(mgr_cid, run_state="RUN_STATE_RUNNING")
        r_busy_mgr = self.store.tick_dispatch_queue(debounce_seconds=20.0, now_dt=t0)
        self.assertFalse(r_busy_mgr["dispatched"])
        self.assertEqual(r_busy_mgr["status"], "busy")

        # 3. Manager stops running, but a worker is STILL working -> queue MUST hold
        self.store.update_manager_runtime(mgr_cid, run_state="RUN_STATE_IDLE")
        emp = self.store.register_employee(
            conversation_id="emp-night-1",
            name="林屿",
            role_id="backend",
            manager_conversation_id=mgr_cid,
        )["employee"]
        r_busy_emp = self.store.tick_dispatch_queue(debounce_seconds=20.0, now_dt=t0 + timedelta(seconds=5))
        self.assertFalse(r_busy_emp["dispatched"])
        self.assertEqual(r_busy_emp["status"], "busy")

        # 4. Worker enters waiting_approval -> queue MUST auto-hold as 'blocked'
        self.store.update_employee(employee_ref=emp["id"], status="waiting_approval")
        r_blocked = self.store.tick_dispatch_queue(debounce_seconds=20.0, now_dt=t0 + timedelta(seconds=10))
        self.assertFalse(r_blocked["dispatched"])
        self.assertEqual(r_blocked["status"], "blocked")

        # 5. Worker finishes -> enters 20s idle debounce window (must NOT fire at 0s or 12s!)
        self.store.update_employee(employee_ref=emp["id"], status="idle")
        r_deb0 = self.store.tick_dispatch_queue(debounce_seconds=20.0, now_dt=t0 + timedelta(seconds=20))
        self.assertFalse(r_deb0["dispatched"])
        self.assertEqual(r_deb0["status"], "debouncing")
        r_deb12 = self.store.tick_dispatch_queue(debounce_seconds=20.0, now_dt=t0 + timedelta(seconds=32))
        self.assertFalse(r_deb12["dispatched"])
        self.assertEqual(r_deb12["status"], "debouncing")

        # 6. Manual pause blocks auto-dispatch even after 20s!
        self.store.set_dispatch_queue_paused(True)
        r_paused = self.store.tick_dispatch_queue(debounce_seconds=20.0, now_dt=t0 + timedelta(seconds=60))
        self.assertFalse(r_paused["dispatched"])
        self.assertEqual(r_paused["status"], "paused")

        # 7. Resume -> fresh 20s debounce -> after 21s auto-dispatches DQ-001 (Group 2)!
        self.store.set_dispatch_queue_paused(False)
        r_deb_resume = self.store.tick_dispatch_queue(debounce_seconds=20.0, now_dt=t0 + timedelta(seconds=65))
        self.assertEqual(r_deb_resume["status"], "debouncing")
        r_fire = self.store.tick_dispatch_queue(debounce_seconds=20.0, now_dt=t0 + timedelta(seconds=86))
        self.assertTrue(r_fire["dispatched"])
        self.assertEqual(r_fire["entry"]["id"], "DQ-001")
        # Both Group 2 items are now in_progress, while DQ-002 remains queued and g3 stays ready!
        self.assertEqual(self.store.get_backlog_item(g2_a["id"])["status"], "in_progress")
        self.assertEqual(self.store.get_backlog_item(g2_b["id"])["status"], "in_progress")
        self.assertEqual(self.store.get_backlog_item(g3["id"])["status"], "ready")
        self.assertEqual([x["id"] for x in self.store.list_dispatch_queue()], ["DQ-002"])

        # 8. Bridge delivers the auto-dispatched outbox item cleanly to the manager session
        client = FakeConversationClient(
            projects=[{"projectId": "proj-n-1", "workspacePath": str(ws), "name": "proj_overnight"}]
        )
        client.conversations[mgr_cid] = {"id": mgr_cid, "state": {"runState": "RUN_STATE_IDLE"}, "annotations": {}}
        daemon = ManagerBridgeDaemon(store=self.store, client=client, workspace_path=str(ws))
        self.assertTrue(daemon.process_one())
        self.assertTrue(any("第二批扩展" in s["content"] for s in client.followups))

        # 9. MCP App tools: dispatch_now on DQ-002 and remove/enqueue roundtrip
        mcp_script = REPO_ROOT / "server" / "agent_team_mcp.py"
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "ui_manage_dispatch_queue", "arguments": {"action": "dispatch_now", "queue_id": "DQ-002"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "ui_enqueue_dispatch", "arguments": {"kind": "group", "target_ref": "第一批重构"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "ui_manage_dispatch_queue", "arguments": {"action": "remove", "queue_id": "DQ-003"}},
            },
        ]
        proc = subprocess.run(
            [
                sys.executable,
                str(mcp_script),
                "--data-dir",
                str(self.data_dir),
                "--brain-dir",
                str(self.brain_dir),
                "--state-dir",
                str(self.state_dir),
            ],
            input="\n".join(json.dumps(r, ensure_ascii=False) for r in reqs) + "\n",
            text=True,
            capture_output=True,
            timeout=15,
            check=True,
        )
        resps = {json.loads(line)["id"]: json.loads(line)["result"] for line in proc.stdout.splitlines() if line.strip()}
        self.assertFalse(resps[2].get("isError", False))
        self.assertEqual(self.store.get_backlog_item(g3["id"])["status"], "in_progress")
        self.assertFalse(resps[3].get("isError", False))
        self.assertEqual(resps[3]["structuredContent"]["entry"]["id"], "DQ-003")
        self.assertFalse(resps[4].get("isError", False))
        self.assertEqual(resps[4]["structuredContent"]["dashboard"]["dispatchQueue"]["queuedCount"], 0)

    def test_dispatch_queue_guards_manager_background_build_and_continuous_idle(self) -> None:
        from datetime import datetime, timedelta, timezone

        ws = self.root / "proj_bg_guard"
        ws.mkdir()
        mgr_cid = "mgr-bg-guard-1"
        mgr_dir = self.brain_dir / mgr_cid / ".system_generated" / "logs"
        mgr_dir.mkdir(parents=True)
        tpath = mgr_dir / "transcript.jsonl"

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        bg_task_id = f"{mgr_cid}/task-hub-pack-1"

        # Manager ends LLM turn waiting for a background dotnet Hub packaging command (runState flips to IDLE!)
        tpath.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": now_iso,
                            "tool_calls": [
                                {
                                    "name": "run_command",
                                    "args": {
                                        "CommandLine": "dotnet build development/HubDistribution/HubDistribution.csproj -c Debug -t:BuildEditorAndGenerateFeed",
                                        "toolSummary": "引擎打包与 Hub 发布",
                                    },
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "type": "GENERIC",
                            "status": "DONE",
                            "created_at": now_iso,
                            "content": f"Tool is running as a background task with task id: {bg_task_id}\nTask Description: 引擎打包与 Hub 发布",
                        },
                        ensure_ascii=False,
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        self.store.init_manager_session(
            mgr_cid,
            title="主研发总控",
            workspace_path=str(ws),
            run_state="RUN_STATE_IDLE",
            transcript_path=str(tpath),
        )
        prev_req = self.store.create_backlog_item(
            title="前序音频任务", group_name="第一批", workspace_path=str(ws), status="in_progress"
        )["item"]
        self.store.update_backlog_item(prev_req["id"], dispatched_manager_id=mgr_cid)
        next_req = self.store.create_backlog_item(
            title="下一批物理系统", group_name="第二批", workspace_path=str(ws), status="ready"
        )["item"]
        self.store.enqueue_dispatch_queue(kind="group", target_ref="第二批")

        t0 = datetime.now(timezone.utc)
        # 1. Manager runState=IDLE, workers=0, BUT background Hub packaging task is still running -> MUST block!
        r_bg = self.store.tick_dispatch_queue(now_dt=t0)
        self.assertFalse(r_bg["dispatched"])
        self.assertEqual(r_bg["status"], "busy")
        self.assertIn("等待总控后台任务结束", r_bg["reason"])
        r_bg_later = self.store.tick_dispatch_queue(now_dt=t0 + timedelta(seconds=120))
        self.assertFalse(r_bg_later["dispatched"])
        self.assertEqual(r_bg_later["status"], "busy")

        # 2. Background packaging task finishes -> prev_req is STILL in_progress!
        #    Adaptive debounce extends to 90s (holds at 30s), and strict mode blocks even at 200s!
        with tpath.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "type": "SYSTEM_MESSAGE",
                        "status": "DONE",
                        "created_at": now_iso,
                        "content": f'Task id "{bg_task_id}" finished with result:\nCommand exited with code 0.',
                    },
                    ensure_ascii=False,
                )
                + "\n"
                + json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": now_iso,
                        "content": "打包与测试全部通过！",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        r_deb0 = self.store.tick_dispatch_queue(now_dt=t0 + timedelta(seconds=130))
        self.assertEqual(r_deb0["status"], "debouncing")
        r_deb30 = self.store.tick_dispatch_queue(now_dt=t0 + timedelta(seconds=160))
        self.assertFalse(r_deb30["dispatched"])
        self.assertEqual(r_deb30["status"], "debouncing")
        self.assertIn("90s", r_deb30["reason"])

        # Enable strict mode -> blocks while prev_req is still in_progress
        self.store.set_dispatch_queue_options(require_all_done=True)
        r_strict = self.store.tick_dispatch_queue(now_dt=t0 + timedelta(seconds=300))
        self.assertFalse(r_strict["dispatched"])
        self.assertEqual(r_strict["status"], "busy")
        self.assertIn("严格模式", r_strict["reason"])

        # 3. Continuous idle tracking: remove queued item, mark prev_req done, let bridge track idle for 25s,
        #    then user clicks 排队 -> MUST dispatch immediately on the very next tick!
        self.store.remove_dispatch_queue_item("DQ-001")
        self.store.update_backlog_item(prev_req["id"], status="done")
        r_empty1 = self.store.tick_dispatch_queue(now_dt=t0 + timedelta(seconds=310))
        self.assertEqual(r_empty1["status"], "empty")
        self.assertTrue(self.store.get_setting("dispatch_queue_idle_since", ""))
        self.store.enqueue_dispatch_queue(kind="group", target_ref="第二批")
        r_instant = self.store.tick_dispatch_queue(now_dt=t0 + timedelta(seconds=335))
        self.assertTrue(r_instant["dispatched"])
        self.assertEqual(self.store.get_backlog_item(next_req["id"])["status"], "in_progress")

    def test_manager_direct_chat_image_attachments_and_image_only_send(self) -> None:
        self.store.init_manager_session("mgr-img-01", title="主总控")
        tiny_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
        saved = self.store.save_backlog_attachment(
            data_base64=tiny_png_b64,
            filename="ui-bug.png",
            mime_type="image/png",
        )
        # 1. Text + image via enqueue_boss_message
        res1 = self.store.enqueue_boss_message(
            content="看看这个截图里的排版错位",
            attachments=[saved],
            target_manager_id="mgr-img-01",
        )
        self.assertIn("看看这个截图里的排版错位", res1["outboxItem"]["content"])
        self.assertIn(saved["path"], res1["outboxItem"]["content"])
        self.assertIn("read_file", res1["outboxItem"]["content"])

        # 2. Image-only send via MCP ui_send_manager_message (no text required)
        mcp_script = REPO_ROOT / "server" / "agent_team_mcp.py"
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "ui_send_manager_message",
                    "arguments": {
                        "content": "",
                        "attachments": [saved],
                        "manager_conversation_id": "mgr-img-01",
                    },
                },
            },
        ]
        proc = subprocess.run(
            [
                sys.executable,
                str(mcp_script),
                "--data-dir",
                str(self.data_dir),
                "--brain-dir",
                str(self.brain_dir),
                "--state-dir",
                str(self.state_dir),
            ],
            input="\n".join(json.dumps(r, ensure_ascii=False) for r in reqs) + "\n",
            text=True,
            capture_output=True,
            timeout=15,
            check=True,
        )
        resps = {json.loads(line)["id"]: json.loads(line)["result"] for line in proc.stdout.splitlines() if line.strip()}
        self.assertFalse(resps[2].get("isError", False))
        out_txt = resps[2]["structuredContent"]["outboxItem"]["content"]
        self.assertIn(saved["path"], out_txt)
        self.assertIn("附带截图/图片", out_txt)

    def test_background_task_cleared_on_was_canceled_kill_receipt_and_server_restart(self) -> None:
        from datetime import datetime, timezone
        from team_store import parse_transcript_activity

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        tp = self.root / "bg_cancel_transcript.jsonl"
        entries = [
            # Task 1: killed via manage_task -> GENERIC `Task "..." cancelled.` + SYSTEM `was canceled`
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": now_iso,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "grep -rn foo .", "toolSummary": "慢速扫描 1"}}],
            },
            {
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": now_iso,
                "content": "Tool is running as a background task with task id: wk-1/task-10\nTask Description: grep -rn foo .",
            },
            {
                "type": "GENERIC",
                "status": "DONE",
                "created_at": now_iso,
                "content": 'Task "wk-1/task-10" cancelled.',
            },
            # Task 2: cleared via SYSTEM_MESSAGE American spelling `was canceled`
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": now_iso,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "grep -rn bar .", "toolSummary": "慢速扫描 2"}}],
            },
            {
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": now_iso,
                "content": "Tool is running as a background task with task id: wk-1/task-20\nTask Description: grep -rn bar .",
            },
            {
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": now_iso,
                "content": '[Message] sender=wk-1/task-20 content=Task id "wk-1/task-20" was canceled with result:\nTool execution was canceled',
            },
            # Task 3: still running before server restart
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": now_iso,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "dotnet test", "toolSummary": "后台测试"}}],
            },
            {
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": now_iso,
                "content": "Tool is running as a background task with task id: wk-1/task-30\nTask Description: dotnet test",
            },
        ]
        tp.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in entries) + "\n", encoding="utf-8")
        act1 = parse_transcript_activity(tp)
        # Task 1 & Task 2 MUST already be cleared; only Task 3 remains active!
        self.assertEqual([t["taskId"] for t in act1["activeBackgroundTasks"]], ["wk-1/task-30"])

        # Server restart notice clears all remaining background tasks
        with tp.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "type": "SYSTEM_MESSAGE",
                        "status": "DONE",
                        "created_at": now_iso,
                        "content": "[Notice] All your subagents and background tasks have been stopped due to server restart.",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        act2 = parse_transcript_activity(tp)
        self.assertEqual(act2["activeBackgroundTasks"], [])

    def test_swarm_tasks_auto_mirrored_into_task_board_with_clones(self) -> None:
        mgr_cid = "mgr-swarm-tasks-1"
        swarm_dir = self.brain_dir / mgr_cid / ".system_generated" / "swarm"
        swarm_dir.mkdir(parents=True)
        logs_dir = self.brain_dir / mgr_cid / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        tpath = logs_dir / "transcript.jsonl"
        tpath.write_text("", encoding="utf-8")
        (swarm_dir / "members.json").write_text(
            json.dumps(
                {
                    "title": "蜂群看板测试",
                    "members": {
                        "coordinator": {"role": "coordinator", "wake_mode": "mentions"},
                        "editor-chen": {
                            "role": "worker",
                            "conversation_id": "wk-chen-1",
                            "wake_mode": "mentions",
                            "workspace_mode": "inherit",
                            "killed": False,
                        },
                        "editor-chen-sub-1": {
                            "role": "worker",
                            "conversation_id": "wk-chen-sub-1",
                            "wake_mode": "working",
                            "workspace_mode": "share",
                            "killed": False,
                        },
                        "qa-wen": {
                            "role": "worker",
                            "conversation_id": "wk-wen-1",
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
        (swarm_dir / "board.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "seq": 10,
                            "agent": "coordinator",
                            "text": "@qa-wen 请完成 Audio v1 离屏截图验收。",
                            "time": "2026-12-09 11:00:00",
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "seq": 11,
                            "agent": "qa-wen",
                            "text": "@coordinator [done] Audio v1 离屏截图验收全部通过！",
                            "time": "2026-12-09 11:20:00",
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "seq": 12,
                            "agent": "coordinator",
                            "text": "@editor-chen 启动 Wave 2：补齐 Physics 与 Audio 包 Inspector（完工后再交给 @qa-wen 复核）。",
                            "time": "2026-12-09 12:50:00",
                        },
                        ensure_ascii=False,
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        self.store.init_manager_session(mgr_cid, title="蜂群看板测试", transcript_path=str(tpath))
        dash = self.store.get_dashboard(include_dismissed=False, message_limit=40)
        tasks = dash["tasks"]
        by_swarm = {t.get("swarmName"): t for t in tasks if t.get("source") == "swarm"}

        # editor-chen has active clone editor-chen-sub-1 -> in_progress with nested activeClones
        self.assertIn("editor-chen", by_swarm)
        t_chen = by_swarm["editor-chen"]
        self.assertEqual(t_chen["status"], "in_progress")
        self.assertIn("Wave 2", t_chen["title"])
        self.assertEqual(len(t_chen["activeClones"]), 1)
        self.assertEqual(t_chen["activeClones"][0]["status"], "working")

        # qa-wen was only mentioned inside the body of seq 12, NOT as a leading recipient -> stays done!
        self.assertIn("qa-wen", by_swarm)
        t_wen = by_swarm["qa-wen"]
        self.assertEqual(t_wen["status"], "done")
        self.assertIn("Audio v1", t_wen["title"])
        self.assertIn("全部通过", t_wen["latestReport"])

        # openTasks reflects editor-chen's live in_progress task (not 0!)
        self.assertEqual(dash["stats"]["openTasks"], 1)


if __name__ == "__main__":
    unittest.main()
