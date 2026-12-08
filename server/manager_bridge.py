#!/usr/bin/env python3
"""Bundled Antigravity Sidecar bridge daemon for agent-team direct Chief Manager chat.

Watches the shared SQLite WAL queue (`boss_outbox` in `${PLUGIN_DATA}/team.db`),
discovers multi-project Antigravity workspaces automatically, and delivers user messages
directly to Chief Manager conversations via Antigravity's official Sidecar APIs:
- `ConversationService/CreateConversation`
- `ConversationService/GetConversation` / `ListConversations` / `DeleteConversation`
- `agentapi send-message --as-user` (respecting the user's configured default model or host default)
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Set
import urllib.error
import urllib.parse
import urllib.request

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from team_store import (  # noqa: E402
    DEFAULT_MANAGER_TITLE,
    TeamStore,
    build_fallback_boss_system_prompt,
    build_manager_bootstrap_prompt,
    discover_transcript_path,
    get_model_label,
    resolve_data_dir,
)

BRIDGE_VERSION = "1.0.0"


def _log(msg: str) -> None:
    sys.stderr.write(f"[agent-team-bridge] {msg}\n")
    sys.stderr.flush()


def _norm_uri(uri: str) -> str:
    cleaned = (uri or "").strip().rstrip("/")
    if os.name == "nt":
        cleaned = cleaned.lower()
    return cleaned


def _uri_to_local_path(uri: str) -> str:
    raw = (uri or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(raw)
        path_part = urllib.parse.unquote(parsed.path or "")
        if os.name == "nt" and len(path_part) >= 3 and path_part[0] == "/" and path_part[2] == ":":
            path_part = path_part[1:]
        raw = path_part
    try:
        return str(Path(raw).expanduser().resolve())
    except OSError:
        return raw


def _workspace_to_uri(workspace_path: str) -> str:
    raw = (workspace_path or "").strip()
    if not raw:
        return ""
    if raw.startswith("file://"):
        return _norm_uri(raw)
    try:
        return _norm_uri(Path(raw).expanduser().resolve().as_uri())
    except ValueError:
        return ""


def _resolve_agentapi_bin() -> Optional[str]:
    found = shutil.which("agentapi")
    if found:
        return found
    home = Path.home()
    candidates = [
        home / ".gemini" / "antigravity" / "bin" / "agentapi",
        home / ".gemini" / "antigravity" / "bin" / "agentapi.exe",
        home / ".gemini" / "antigravity" / "bin" / "agentapi.cmd",
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


class ConversationClient:
    """Thin client over Antigravity local ConversationService + agentapi CLI."""

    def __init__(
        self,
        *,
        ls_address: Optional[str] = None,
        csrf_token: Optional[str] = None,
        agentapi_bin: Optional[str] = None,
        timeout: float = 20.0,
    ) -> None:
        self.ls_address = (ls_address if ls_address is not None else os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")).strip()
        self.csrf_token = (csrf_token if csrf_token is not None else os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")).strip()
        self.agentapi_bin = agentapi_bin if agentapi_bin is not None else _resolve_agentapi_bin()
        self.timeout = timeout

    @property
    def has_ls_rpc(self) -> bool:
        return bool(self.ls_address and self.csrf_token)

    @property
    def has_agentapi(self) -> bool:
        return bool(self.agentapi_bin and Path(self.agentapi_bin).is_file())

    def _rpc(self, method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not self.has_ls_rpc:
            raise RuntimeError("未检测到 ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN 环境变量。")
        url = f"http://{self.ls_address}/product.v1.ConversationService/{method}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": self.csrf_token,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"ConversationService/{method} HTTP {exc.code}: {err_body[:300]}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"ConversationService/{method} 连接失败: {exc.reason}") from exc

    def _run_agentapi(self, args: List[str]) -> Dict[str, Any]:
        if not self.has_agentapi:
            raise RuntimeError("未找到本机 agentapi 可执行文件。")
        cmd = [str(self.agentapi_bin)] + args
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(30.0, self.timeout),
        )
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        parsed: Dict[str, Any] = {}
        if stdout:
            try:
                maybe = json.loads(stdout)
                if isinstance(maybe, dict):
                    parsed = maybe
            except json.JSONDecodeError:
                parsed = {"raw": stdout}
        if proc.returncode != 0 or parsed.get("error"):
            err_msg = str(parsed.get("error") or stderr or stdout or f"exit code {proc.returncode}")
            raise RuntimeError(f"agentapi {' '.join(args[:2])} 失败: {err_msg}")
        return parsed

    def get_conversation(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        if not self.has_ls_rpc:
            return None
        try:
            return self._rpc("GetConversation", {"conversationId": conversation_id})
        except RuntimeError as exc:
            msg = str(exc).lower()
            if "404" in msg or "not_found" in msg or "not found" in msg:
                return None
            raise

    def list_conversations(self, page_size: int = 50) -> List[Dict[str, Any]]:
        if not self.has_ls_rpc:
            return []
        res = self._rpc("ListConversations", {"pageSize": page_size, "includeArchived": False})
        convs = res.get("conversations")
        return convs if isinstance(convs, list) else []

    def delete_conversation(self, conversation_id: str) -> bool:
        cid = (conversation_id or "").strip()
        if not cid:
            return True
        if not self.has_ls_rpc:
            raise RuntimeError("未检测到本地 LS RPC 地址，无法删除 Antigravity 原对话。")
        try:
            self._rpc("DeleteConversation", {"conversationId": cid})
            return True
        except RuntimeError as exc:
            msg = str(exc).lower()
            if "404" in msg or "not_found" in msg or "not found" in msg:
                return True
            raise

    def get_conversation_metadata(self, conversation_id: str) -> Dict[str, Any]:
        res = self._run_agentapi(["get-conversation-metadata", conversation_id])
        return res.get("response", {}).get("conversationMetadata", {}).get("metadata", {})

    def discover_projects(self, *, max_projects: int = 16) -> List[Dict[str, Any]]:
        """Discover all active Antigravity workspace projects (projectId -> local workspacePath)."""
        if not self.has_ls_rpc or not self.has_agentapi:
            return []
        try:
            conversations = self.list_conversations(page_size=50)
        except RuntimeError:
            return []

        def _upd(c: Dict[str, Any]) -> str:
            return str((c.get("state") or {}).get("updateTime") or "")

        projects: List[Dict[str, Any]] = []
        seen_proj_ids: Set[str] = set()
        for conv in sorted(conversations, key=_upd, reverse=True):
            if len(projects) >= max_projects:
                break
            cid = str(conv.get("id") or "").strip()
            meta = conv.get("metadata") or {}
            proj_id = str(meta.get("projectId") or "").strip()
            if not cid or not proj_id or proj_id in seen_proj_ids:
                continue
            seen_proj_ids.add(proj_id)
            try:
                details = self.get_conversation_metadata(cid)
            except RuntimeError:
                continue
            ws_uri = ""
            for ws in details.get("workspaces") or []:
                if isinstance(ws, dict):
                    cand = ws.get("workspaceFolderAbsoluteUri") or ws.get("gitRootAbsoluteUri")
                    if isinstance(cand, str) and cand.strip():
                        ws_uri = cand.strip()
                        break
            if not ws_uri:
                for u in details.get("workspaceUris") or []:
                    if isinstance(u, str) and u.strip():
                        ws_uri = u.strip()
                        break
            if not ws_uri:
                continue
            ws_path = _uri_to_local_path(ws_uri)
            if not ws_path:
                continue
            projects.append(
                {
                    "projectId": proj_id,
                    "workspacePath": ws_path,
                    "name": Path(ws_path).name or proj_id[:8],
                    "lastSeenAt": _upd(conv),
                }
            )
        return projects

    def create_manager_conversation(
        self,
        *,
        prompt: str,
        model: str,
        title: str,
        project_id: Optional[str],
    ) -> str:
        clean_model = (model or "").strip()
        clean_title = (title or "").strip() or DEFAULT_MANAGER_TITLE

        if self.has_ls_rpc and project_id:
            payload: Dict[str, Any] = {
                "projectId": project_id,
                "title": clean_title,
                "tags": ["agent-team", "team-manager", "swarm"],
                "prompt": [{"text": prompt}],
            }
            if clean_model:
                payload["model"] = clean_model
            res = self._rpc("CreateConversation", payload)
            conv = res.get("conversation") or {}
            cid = str(conv.get("id") or "").strip()
            if cid:
                return cid

        args = ["new-conversation"]
        if clean_model:
            args.append(f"--model={clean_model}")
        args.extend([f"--title={clean_title}", "--", prompt])
        res = self._run_agentapi(args)
        resp = res.get("response") or {}
        for key in ("conversationId", "id"):
            val = resp.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        nested = resp.get("newConversation") or resp.get("conversation") or {}
        if isinstance(nested, dict):
            for key in ("conversationId", "id"):
                val = nested.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        raise RuntimeError(f"创建最高管理员会话成功但未返回 conversationId: {json.dumps(res, ensure_ascii=False)[:300]}")

    def send_followup_message(
        self,
        *,
        conversation_id: str,
        content: str,
        model: str,
    ) -> str:
        clean_model = (model or "").strip()
        cmd_args = ["send-message", "--as-user"]
        if clean_model:
            cmd_args.append(f"--model={clean_model}")
        cmd_args.extend(["--", conversation_id, content])

        try:
            self._run_agentapi(cmd_args)
            return "as_user"
        except RuntimeError as exc:
            err_lower = str(exc).lower()
            if "only be used by a sidecar" not in err_lower and "unknown flag" not in err_lower:
                raise
            self._run_agentapi(
                [
                    "send-message",
                    "--title=维护者（AI 团队控制台）",
                    "--",
                    conversation_id,
                    build_fallback_boss_system_prompt(content, model=clean_model),
                ]
            )
            return "agent_message"


class ManagerBridgeDaemon:
    """Polls TeamStore outbox and bridges Boss <-> Chief Manager conversations across all projects."""

    def __init__(
        self,
        *,
        store: TeamStore,
        client: ConversationClient,
        workspace_path: str = "",
        poll_interval: float = 0.35,
        heartbeat_interval: float = 2.0,
        sync_interval: float = 1.2,
    ) -> None:
        self.store = store
        self.client = client
        self.workspace_path = str(Path(workspace_path).expanduser().resolve()) if workspace_path else ""
        self.poll_interval = max(0.1, poll_interval)
        self.heartbeat_interval = max(0.5, heartbeat_interval)
        self.sync_interval = max(0.5, sync_interval)
        self.project_id: Optional[str] = None
        self._known_projects: List[Dict[str, Any]] = []
        self._running = True
        self._last_heartbeat: Optional[float] = None
        self._last_sync: Optional[float] = None
        self._last_project_probe: Optional[float] = None
        self._last_discovery: Optional[float] = None

    def stop(self) -> None:
        self._running = False

    def _refresh_known_projects(self, force: bool = False) -> List[Dict[str, Any]]:
        now = time.monotonic()
        if not force and self._last_project_probe is not None and (now - self._last_project_probe) < 18.0:
            return self._known_projects
        self._last_project_probe = now
        discovered = self.client.discover_projects()
        if discovered:
            self._known_projects = self.store.save_known_projects(discovered)
            if not self.project_id:
                self.project_id = discovered[0].get("projectId") or None
        elif not self._known_projects:
            self._known_projects = self.store.get_known_projects()
        return self._known_projects

    def _resolve_target_project(
        self,
        *,
        workspace_path: str = "",
        project_id: str = "",
    ) -> tuple[Optional[str], str]:
        projects = self._refresh_known_projects(force=not bool(self._known_projects))
        pid = (project_id or "").strip()
        ws = (workspace_path or "").strip()

        if pid:
            for p in projects:
                if p.get("projectId") == pid:
                    return pid, ws or str(p.get("workspacePath") or "")
            return pid, ws

        if ws:
            ws_uri = _workspace_to_uri(ws)
            for p in projects:
                p_ws = str(p.get("workspacePath") or "")
                if p_ws and _workspace_to_uri(p_ws) == ws_uri and p.get("projectId"):
                    return str(p["projectId"]), p_ws

        prefs = self.store.get_preferences()
        pref_ws = str(prefs.get("defaultWorkspacePath") or "").strip()
        if pref_ws:
            pref_uri = _workspace_to_uri(pref_ws)
            for p in projects:
                p_ws = str(p.get("workspacePath") or "")
                if p_ws and _workspace_to_uri(p_ws) == pref_uri and p.get("projectId"):
                    return str(p["projectId"]), p_ws

        if self.workspace_path:
            self_uri = _workspace_to_uri(self.workspace_path)
            for p in projects:
                p_ws = str(p.get("workspacePath") or "")
                if p_ws and _workspace_to_uri(p_ws) == self_uri and p.get("projectId"):
                    return str(p["projectId"]), p_ws

        if projects:
            first = projects[0]
            return (str(first.get("projectId") or "") or None), (ws or str(first.get("workspacePath") or ""))

        env_proj = (os.environ.get("ANTIGRAVITY_PROJECT_ID") or "").strip() or None
        return env_proj, ws or self.workspace_path

    def _emit_heartbeat(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and self._last_heartbeat is not None and (now - self._last_heartbeat) < self.heartbeat_interval:
            return
        self._last_heartbeat = now
        projects = self._refresh_known_projects(force=force)
        proj_id, primary_ws = self._resolve_target_project()
        prefs = self.store.get_preferences()
        mdl_label = get_model_label(str(prefs.get("defaultModel") or ""))

        if self.client.has_ls_rpc and self.client.has_agentapi:
            status = "ready"
            proj_note = f"已发现 {len(projects)} 个项目 · " if projects else ""
            detail = f"直聊桥接在线 · {proj_note}{mdl_label} · 蜂群默认开启"
        elif self.client.has_agentapi:
            status = "degraded"
            detail = "已检测到 agentapi，但未检测到本地 LS RPC 地址"
        else:
            status = "error"
            detail = "桥接环境缺少 ANTIGRAVITY_LS_ADDRESS 或 agentapi"

        self.store.update_bridge_heartbeat(
            pid=os.getpid(),
            status=status,
            detail=detail,
            project_id=proj_id,
            workspace_path=primary_ws or self.workspace_path,
            version=BRIDGE_VERSION,
        )

    def _discover_existing_managers(self, force: bool = False) -> int:
        now = time.monotonic()
        if not force and self._last_discovery is not None and (now - self._last_discovery) < 25.0:
            return 0
        self._last_discovery = now

        synced = 0
        if getattr(self.store, "auto_discover_brain", False):
            synced += self.store.reconcile_brain_manager_sessions(force=force)

        if not self.client.has_ls_rpc:
            return synced
        try:
            convs = self.client.list_conversations(page_size=50)
        except Exception as exc:
            _log(f"ListConversations discovery warning: {exc}")
            return synced

        proj_to_ws = {
            str(p.get("projectId") or ""): str(p.get("workspacePath") or "")
            for p in self._known_projects
            if p.get("projectId")
        }

        def _upd(c: Dict[str, Any]) -> str:
            st = c.get("state") or {}
            return str(st.get("updateTime") or "")

        for conv in sorted(convs, key=_upd, reverse=True):
            if not isinstance(conv, dict):
                continue
            cid = str(conv.get("id") or "").strip()
            if not cid or self.store.is_manager_hidden(cid):
                continue
            meta = conv.get("metadata") or {}
            ann = conv.get("annotations") or {}
            st = conv.get("state") or {}
            tags = {
                str(t).strip().lower()
                for t in (list(meta.get("tags") or []) + list(ann.get("tags") or []))
                if isinstance(t, str)
            }
            if not (tags & {"agent-team", "team-manager", "ue-team", "ue-manager"}):
                continue
            title = str(ann.get("title") or st.get("summary") or "").strip() or DEFAULT_MANAGER_TITLE
            run_state = str(st.get("runState") or "RUN_STATE_IDLE").strip()
            created_at = str(meta.get("createTime") or "").strip() or None
            updated_at = str(st.get("updateTime") or "").strip() or None
            proj_id = str(meta.get("projectId") or "").strip()
            ws_path = proj_to_ws.get(proj_id, "")
            if self.store.sync_discovered_manager(
                conversation_id=cid,
                title=title,
                workspace_path=ws_path,
                model="",
                source="bridge",
                run_state=run_state,
                created_at=created_at,
                updated_at=updated_at,
                activate_if_none=True,
            ):
                synced += 1
        return synced

    def _sync_active_manager_state(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and self._last_sync is not None and (now - self._last_sync) < self.sync_interval:
            return
        self._last_sync = now
        active_cid = self.store.get_active_manager_id()
        if not active_cid:
            return
        tpath = discover_transcript_path(active_cid)
        run_state: Optional[str] = None
        resolved_ws: Optional[str] = None
        if self.client.has_ls_rpc:
            try:
                conv = self.client.get_conversation(active_cid)
                if conv:
                    st = (conv.get("state") or {}).get("runState")
                    if isinstance(st, str) and st.strip():
                        run_state = st.strip()
                    pid = str((conv.get("metadata") or {}).get("projectId") or "").strip()
                    if pid:
                        for p in self._known_projects:
                            if p.get("projectId") == pid and p.get("workspacePath"):
                                resolved_ws = str(p["workspacePath"])
                                break
            except RuntimeError as exc:
                _log(f"sync GetConversation warning ({active_cid}): {exc}")
        if run_state or tpath or resolved_ws:
            self.store.update_manager_runtime(
                active_cid,
                run_state=run_state,
                transcript_path=str(tpath) if tpath else None,
                workspace_path=resolved_ws,
            )

    def process_one(self) -> bool:
        item = self.store.claim_next_outbox_item()
        if not item:
            return False

        item_id = int(item["id"])
        action = str(item["action"])
        target_cid = (item.get("targetManagerId") or "").strip()
        content = str(item["content"])
        prefs = self.store.get_preferences()
        model = str(item.get("model") or "").strip()
        title = (item.get("title") or "").strip() or str(prefs.get("defaultManagerTitle") or DEFAULT_MANAGER_TITLE)
        item_ws = str(item.get("workspacePath") or "").strip()
        item_pid = str(item.get("projectId") or "").strip()

        try:
            if action == "delete_session":
                if target_cid:
                    self.client.delete_conversation(target_cid)
                self.store.complete_outbox_item(item_id, resolved_manager_id=target_cid)
                _log(f"Deleted remote manager conversation {target_cid} (outbox #{item_id})")
                return True

            proj_id, resolved_ws = self._resolve_target_project(
                workspace_path=item_ws,
                project_id=item_pid,
            )

            need_new = action == "new_session" or not target_cid
            if not need_new and target_cid and self.client.has_ls_rpc:
                existing = self.client.get_conversation(target_cid)
                if existing is None:
                    _log(f"Previous manager session {target_cid} no longer exists; creating a fresh manager session.")
                    need_new = True

            if need_new:
                role_templates = self.store.list_role_templates(resolved_ws or None)
                bootstrap_prompt = build_manager_bootstrap_prompt(
                    content,
                    title=title,
                    prefs=prefs,
                    workspace_path=resolved_ws,
                    role_templates=role_templates,
                )
                new_cid = self.client.create_manager_conversation(
                    prompt=bootstrap_prompt,
                    model=model,
                    title=title,
                    project_id=proj_id,
                )
                self.store.init_manager_session(
                    conversation_id=new_cid,
                    title=title,
                    workspace_path=resolved_ws,
                    model=model,
                    source="bridge",
                    run_state="RUN_STATE_RUNNING",
                )
                self.store.complete_outbox_item(item_id, resolved_manager_id=new_cid)
                _log(f"Delivered outbox #{item_id} via new manager session {new_cid} (model={model or 'host-default'})")
            else:
                mode = self.client.send_followup_message(
                    conversation_id=target_cid,
                    content=content,
                    model=model,
                )
                self.store.update_manager_runtime(
                    target_cid,
                    run_state="RUN_STATE_RUNNING",
                    model=model or None,
                )
                self.store.complete_outbox_item(item_id, resolved_manager_id=target_cid)
                _log(f"Delivered outbox #{item_id} to manager {target_cid} via {mode} (model={model or 'host-default'})")
        except Exception as exc:
            _log(f"Failed to deliver outbox #{item_id}: {exc}")
            self.store.fail_outbox_item(item_id, str(exc))

        return True

    def run_forever(self) -> int:
        _log(f"Starting Agent Team Bridge v{BRIDGE_VERSION} (pid={os.getpid()})")
        self._emit_heartbeat(force=True)
        self._discover_existing_managers(force=True)
        self._sync_active_manager_state(force=True)

        while self._running:
            try:
                worked = self.process_one()
                self._emit_heartbeat(force=False)
                self._discover_existing_managers(force=False)
                self._sync_active_manager_state(force=worked)
                if not worked:
                    time.sleep(self.poll_interval)
            except Exception as exc:
                _log(f"Loop error (continuing): {exc}")
                time.sleep(max(1.0, self.poll_interval))

        try:
            self.store.update_bridge_heartbeat(
                pid=os.getpid(),
                status="stopped",
                detail="桥接服务已停止",
                project_id=self.project_id,
                workspace_path=self.workspace_path,
                version=BRIDGE_VERSION,
            )
        except Exception:
            pass
        _log("Stopped cleanly.")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="AI Team Direct Chat Sidecar Bridge")
    parser.add_argument("--data-dir", default=None, help="Shared plugin data directory containing team.db")
    parser.add_argument("--workspace", default="", help="Optional default workspace absolute path")
    parser.add_argument("--poll-interval", type=float, default=0.35, help="Queue poll interval in seconds")
    parser.add_argument("--once", action="store_true", help="Run a single heartbeat + queue drain pass and exit")
    args = parser.parse_args()

    store = TeamStore(resolve_data_dir(args.data_dir), auto_discover_brain=True)
    client = ConversationClient()
    daemon = ManagerBridgeDaemon(
        store=store,
        client=client,
        workspace_path=args.workspace,
        poll_interval=args.poll_interval,
    )

    if args.once:
        daemon._emit_heartbeat(force=True)
        daemon._discover_existing_managers(force=True)
        while daemon.process_one():
            pass
        daemon._sync_active_manager_state(force=True)
        return 0

    def _handle_sig(_signum: int, _frame: Any) -> None:
        daemon.stop()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)
    return daemon.run_forever()


if __name__ == "__main__":
    raise SystemExit(main())
