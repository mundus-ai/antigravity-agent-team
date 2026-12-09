# Antigravity Agent Team (`AI 团队`)

[![在线交互演示](https://img.shields.io/badge/Live%20Demo-%E5%9C%A8%E7%BA%BF%E4%BA%A4%E4%BA%92%E6%BC%94%E7%A4%BA-339CFF?style=for-the-badge)](https://mundus-ai.github.io/antigravity-agent-team/)
[![Version](https://img.shields.io/badge/version-1.3.0-6366F1?style=for-the-badge)](./plugin.json)
[![License: MIT](https://img.shields.io/badge/License-MIT-10B981?style=for-the-badge)](./LICENSE)

一个适用于 **Google Antigravity** 的通用多智能体研发团队管理**全局插件**（`agent-team`）。  
基于 Antigravity 原生蜂群（Swarm）与 MCP App 架构，为任意代码仓库提供：

> **✨ 无需安装，立即体验**：点击打开 [**在线交互演示（GitHub Pages）**](https://mundus-ai.github.io/antigravity-agent-team/) —— 可在浏览器中真实切换「对话中心 / 需求池 2.0（Bug 单 + 独立需求助理）/ 岗位模板 / 全局设置」、聘请/直聊/沉淀/辞退临时顾问、折展并行分身树、体验 `Cmd/Ctrl+V` 贴图报 Bug、查看代码预览抽屉及深浅双主题。

## 界面预览

### 1. 对话中心 · 员工实时状态、并行分身树与文件直开
[![对话中心与并行分身树](./assets/screenshots/console-chat.png)](https://mundus-ai.github.io/antigravity-agent-team/)

### 2. 跨项目需求池 2.0 · 功能需求 (REQ) + Bug 缺陷单 (BUG) + 独立需求池助理
[![需求池 2.0 与独立助理](./assets/screenshots/console-backlog.png)](https://mundus-ai.github.io/antigravity-agent-team/)

### 3. 全局设置 · 可配置模型策略、多项目发现与跨设备迁移
[![全局设置与跨设备迁移](./assets/screenshots/console-settings.png)](https://mundus-ai.github.io/antigravity-agent-team/)

---

## 核心特性

- **最高管理员直聊总控与上下文交接继任（`HO-xxx`）**：在侧边栏 / 全局控制台直接对话，自动创建与续聊最高管理员会话，支持设置侧栏归档防误删与一键显身；当老总控上下文膨胀、需要迁回新项目或跨电脑继承记忆时，支持**离线 0 Token 自动提取**或**请老总控深度述职**生成可编辑的结构化交接档案（含架构决策、原班花名与分工、进度与踩坑），一键启动满血继任新总控。
- **即聘即辞「临时顾问」（`TMP-xxx`）**：想频繁探讨需求、对比架构、修订存量需求单或出 UI 的 HTML 交互预览，但不想打断正在干活的总控、也不想弄脏常驻需求池助理的上下文？在对话中心左侧点击 **「+ 聘请顾问」** 即可按需开启独立会话（支持 **架构 / 产品 / UI 交互原型 / 诊断 / 头脑风暴** 5 类角色、独立模型、可选挂载 `HO-xxx` 交接摘要、关联已有 `REQ-xxx`/`BUG-xxx` 及只读参考某员工/岗位风格），默认自动隐藏出侧栏；讨论大功能遇到 UI 子模块时，还能直接让当前临时顾问调用 `create_temp_consultant` **另拉一位独立 UI 临时顾问**在隔离预览目录产出可交互 `.html` 原型（绝不碰仓库源码、不打扰真员工），定稿后一键 **「📥 沉淀 / 更新需求池」**（支持新建或原地更新已有需求单），聊完点 **「👋 辞退」** 彻底清理底层临时会话。
- **员工实时状态、可读实时轨迹与并行分身树（`fork`）**：实时镜像蜂群成员真实 `wake_mode` 与当前专注目标；**「实时轨迹」**面板提供阶段清单进度条、中文语义分色时间轴（连续只读自动折叠、默认隐藏英文思考）、去重改动文件清单（重名自动带上级目录并支持单击预览）与执行命令汇总；支持单名员工派生 `fork` 并行分身，完工合入后自动销毁收起。
- **可自由配置的模型与协作策略（不硬锁模型）**：在「设置」页随时切换最高管理员默认模型（跟随 Antigravity 默认模型、Gemini / Claude 预设或任意自定义模型 ID），并支持为**独立需求池助理单独配置轻量快速模型**（如 Gemini 3 Flash，不抢总控额度），可选开启「全员统一模型」「改码前先报批」「允许员工并行分身」。
- **三层岗位模板体系**：
  1. **内置通用 6 岗**（后端/核心、前端/UI、全栈/模块、工程/DevOps、测试/文档、只读架构审查）；
  2. **全局自定义岗位**（在控制台「岗位模板」页随时增删改）；
  3. **项目专属覆盖**（在任意仓库放置 `.agents/team-roles.json` 即可为该仓库自动切换专属部门、职责、蜂群代号前缀与需求池标签）。
- **跨项目需求池 2.0（`REQ-xxx` 需求单 + `BUG-xxx` 缺陷单 + 独立常驻「需求池助理」+ 通宵自动串行派发队列）**：
  - 支持将功能需求（`REQ-xxx`）与非阻塞 Bug（`BUG-xxx`）统一纳入跨项目需求池；Bug 单支持结构化**复现步骤**与 **`Cmd/Ctrl+V` 直接粘贴剪贴板截图**（自动落盘、缩略图按需预览与灯箱放大，派发总控时自动携带截图路径与回归测试要求）；
  - 支持**通宵自动串行派发队列（`DQ-xxx`）**：将多组或单条已定稿需求依次加入排队，后台桥接持续监测总控、全员蜂群与并行分身状态，在全员连续空闲 ≥ 20 秒且无待审批/阻塞/权限弹窗时自动接棒派发下一组（遇到卡点自动暂缓防连环翻车），支持调序、暂停/恢复、立即插队与可选开新总控接力；
  - 右侧内置**独立常驻「需求池助理」分栏**（与最高管理员及蜂群会话完全隔离，支持独立模型、`+ 新对话` 重置、贴图口头报 Bug / 记需求 / 自动整理分组，回复中可一键高亮定位左侧卡片），即使总控团队正在忙也能随时记录反馈；
  - 支持分组折叠/平铺切换、多选批量归组、安全解散与**单条/整组一键直接派发给最高管理员开工（已定稿需求免二次确认）**。
- **对话内一键直开本地文件**：交付的 HTML 交互原型、图片或 PDF 点击直接用系统默认浏览器/应用打开；Markdown 与源码文件支持面板内快速代码预览抽屉（支持 `#L行号` 高亮）。
- **开箱即用的内置桥接 Sidecar**：桥接守护进程已打包在插件目录 `sidecars/bridge/` 内，安装插件后只需在 Antigravity 左侧 **Automations** 开关一次即可生效。
- **跨电脑 / 跨账号便携迁移**：支持在「设置」页一键导出/导入 JSON 备份（设置 + 自定义岗位 + 需求池 + **总控上下文交接档案 `HO-xxx`** + 隐藏总控名单），或通过 `AGENT_TEAM_STATE_DIR` 环境变量指向 iCloud / Dropbox / Git 同步目录。

---

## 快速安装（1 条命令）

要求：本机已安装 **Antigravity** 与 **Python 3.9+**（无需任何第三方 pip 依赖）。

```bash
git clone https://github.com/mundus-ai/antigravity-agent-team.git
cd antigravity-agent-team
python3 server/install_local.py
```

安装脚本默认将本仓库软链到 `~/.gemini/config/plugins/agent-team`（Windows 若无软链权限会自动使用复制模式，也可显式传 `--mode copy`）。后续更新只需 `git pull`。

### 首次启用步骤

1. 打开 Antigravity，在左侧 **Plugins** 确认 **「AI 团队 (`agent-team`)」** 已启用；
2. 在左侧 **Automations** 面板开启 **「AI 团队直聊桥接」**（仅需开启一次，重启自动拉起）；
3. 在侧边栏或全局页点击 **「AI 团队」** 即可开始在任意项目中使用！

卸载命令：

```bash
python3 server/install_local.py --uninstall
```

> 卸载不会删除 `~/.gemini/antigravity/agent_team_state/` 中的个人设置与需求池备份。

---

## 为特定仓库配置专属岗位（`.agents/team-roles.json`）

任何代码仓库都可以在根目录添加 `.agents/team-roles.json`，当最高管理员总控绑定到该仓库时，控制台会自动加载该项目的专属岗位模板、蜂群代号前缀识别规则与需求池快捷标签：

```json
{
  "projectName": "MyProject",
  "replaceBuiltins": true,
  "backlogTags": ["Core", "UI", "SDK", "Infra", "QA / Docs"],
  "roles": [
    {
      "role_id": "core-engine",
      "role_title": "核心引擎工程师",
      "department": "核心研发部",
      "color": "#38BDF8",
      "short_code": "CE",
      "writable": true,
      "default_workspace": "inherit",
      "prefixes": ["core", "engine", "runtime"],
      "suggested_names": ["林屿", "陆沉"],
      "responsibilities": "负责核心模块、性能关键路径与基础接口契约。"
    },
    {
      "role_id": "arch-reviewer",
      "role_title": "架构审查专家",
      "department": "架构委员会",
      "color": "#EC4899",
      "short_code": "AR",
      "writable": false,
      "default_workspace": "inherit",
      "prefixes": ["arch", "review"],
      "suggested_names": ["谢言"],
      "responsibilities": "只读调研、架构边界审查与方案评审。"
    }
  ]
}
```

- `replaceBuiltins: true`：用项目专属岗位替代通用 6 岗（仍保留用户的全局自定义岗位）。
- `replaceBuiltins: false`：将项目专属岗位叠加到通用 6 岗之上。

---

## 跨电脑 / 跨账号迁移

Antigravity 的全局插件目录 `~/.gemini/config/plugins/` 保存在本机（不会随账号自动云同步）。推荐两种迁移方式：

1. **控制台一键备份与恢复（推荐）**：
   - 在旧电脑打开「AI 团队 → 设置 → 跨电脑 / 跨账号迁移备份」，点击 **「生成导出 JSON」** 并复制保存；
   - 在新电脑安装插件后，粘贴 JSON 点击 **「导入并恢复」**，即可完整迁回默认模型、协作规范、全部自定义岗位与需求池（`REQ-xxx`）。
2. **云盘目录自动同步**：
   - 设置环境变量 `AGENT_TEAM_STATE_DIR` 指向 iCloud Drive / Dropbox / OneDrive / 私有 Git 仓库目录，插件会自动将 `settings.json`、`custom_roles.json`、`backlog.json`、`hidden_managers.json` 读写到该目录。

---

## 目录结构

```text
antigravity-agent-team/
├── plugin.json                 # Antigravity 插件清单
├── mcp_config.json             # MCP Server 与 MCP App 启动配置
├── hooks.json                  # PostToolUse(send_message) & Stop 审计钩子
├── assets/
│   ├── logo.svg                # 插件图标
│   └── screenshots/            # README 控制台实景截图
├── docs/
│   └── index.html              # GitHub Pages 在线交互演示页（纯前端内存模拟）
├── rules/AGENTS.md             # 全局协作纪律（不干扰普通单会话）
├── skills/team-manager/        # /team-manager 最高管理员协议技能
├── sidecars/bridge/            # 内置直聊桥接 Sidecar 清单与相对路径启动器
├── server/
│   ├── team_store.py           # SQLite 存储、三层岗位模板、设置、需求池、Transcript/Swarm 解析
│   ├── agent_team_mcp.py       # 零依赖 Stdio JSON-RPC 2.0 MCP Server + MCP App
│   ├── manager_bridge.py       # 多项目直聊桥接守护进程
│   ├── team_hook.py            # 生命周期 Hook 审计脚本
│   └── install_local.py        # 跨平台本地全局插件安装脚本
├── ui/
│   ├── app.html                # AI 团队控制台前端（支持深/浅宿主主题自适应）
│   └── vendor/ext-apps.min.js  # @modelcontextprotocol/ext-apps 运行时
└── tests/
    └── test_agent_team.py      # 单元 + 桥接 + MCP Stdio 全链路测试套件
```

## 运行测试

```bash
python3 -B -m unittest discover -v -s tests
```

## License

[MIT](./LICENSE)
