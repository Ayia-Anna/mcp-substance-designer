# Substance 3D Designer MCP 详细架构与工程设计文档

> **版本** v1.3 · 设计草案，Phase 1 已有实现，当前 14 个工具及验证范围见 [README](README.md)。后续阶段为规划。  
> **核查基线** Windows / Designer 15.1.3（Steam 2025，PySide6）随附绑定、模板和资源。另核对 11.3.3（Steam 2021，PySide2）部分绑定，仅用于旧版兼容性测试。未运行 GUI 集成测试，其他版本与平台待验证。  
> **协议基线** MCP 2025-11-25，优先实现 `stdio`，后续支持 `Streamable HTTP`。  
> **优先验收客户端** Codex 和 Google Antigravity。其他兼容目标包括 Cursor、Claude Desktop 和 Claude Code。

客户端接入可直接跳到 [Codex](#113-codex)、[Antigravity](#114-antigravity) 或[双客户端验收](#123-双客户端验收)。

---

## 目录

1. [项目概述与设计目标](#1-项目概述与设计目标)
2. [社区现有方案调研与对比](#2-社区现有方案调研与对比)
3. [总体系统架构](#3-总体系统架构)
4. [进程间通信协议设计 (IPC / JSON-RPC)](#4-进程间通信协议设计-ipc--json-rpc)
5. [Substance Designer 内部插件设计 (Thin Plugin)](#5-substance-designer-内部插件设计-thin-plugin)
6. [MCP Server 端核心模块设计 (Thick Server)](#6-mcp-server-端核心模块设计-thick-server)
7. [MCP 原语完整规范：Tools / Resources / Prompts](#7-mcp-原语完整规范tools--resources--prompts)
8. [端到端 AI 工作流与时序图](#8-端到端-ai-工作流与时序图)
9. [Substance Designer API 技术深坑与避坑指南](#9-substance-designer-api-技术深坑与避坑指南)
10. [可选扩展：Headless 无头模式 (SAT 集成)](#10-可选扩展headless-无头模式-sat-集成)
11. [工程目录结构、配置与部署方案](#11-工程目录结构配置与部署方案)
12. [安全模型与测试验证体系](#12-安全模型与测试验证体系)
13. [分阶段实施路线图 (Roadmap)](#13-分阶段实施路线图-roadmap)

---

## 1. 项目概述与设计目标

### 1.1 背景与核心痛点

为 **Adobe Substance 3D Designer** 构建高质量的 MCP（Model Context Protocol）服务，远比封装常规 REST API 或普通 CRUD 工具复杂，主要面临以下六大工程与领域痛点：

1. **主线程约束**。本项目将所有 Designer 对象访问和 Qt UI 操作限定在主线程，后台线程只交换普通数据。
2. **原子节点与库实例**。节点数量随版本和资源目录变化。库中的显示名、图标识符和包文件名可能各不相同，甚至多个包共用图标识符。建图前必须解析资源并核对引脚。
3. **“盲画”问题（缺乏视觉与数值反馈）**：程序化材质高度依赖视觉迭代。若 AI 只能写节点却看不到节点输出的纹理形态、灰度分布、接缝情况及 3D 渲染效果，生成的材质质量极不稳定。
4. **高频工具调用导致的延迟与 Token 爆炸**：一个中等复杂度的 PBR 材质通常包含 30~80 个节点、上百条连线和数百个参数。若全部依赖单节点原子工具调用，需要上百轮 LLM 往返，且极易中途出错留下“半成品脏图”。
5. **图布局混乱与可维护性差**：通过 API 新建的节点可能发生重叠。如果不做 DAG 自动拓扑布局、Frame 分组与 Comment 注释，AI 生成的节点图会叠成一团，美术人员无法二次编辑。
6. **版本碎片化与复杂类型系统**：跨版本需兼容 `PySide2` 和 `PySide6`；同时 `sd` API 的属性类型（`SDValue*`、`$outputsize` 的 log2 编码、`SDPropertyInheritanceMethod`、颜色梯度/曲线关键帧、Output `SDUsage`）语义隐晦，直接暴露给 LLM 极易出错。

### 1.2 核心设计原则

- **薄插件、厚服务（Thin Plugin, Thick Server）**：Designer 内部插件只做轻量的网络监听、主线程调度和 `sd` API 执行；所有 MCP 协议处理、节点目录检索、DAG 布局算法、图像像素分析、Prompt/文档管理全部放在外部独立 MCP Server 进程中。升级 MCP 工具无需重启 Designer。
- **可撤销编辑与失败恢复**。用 `SDHistoryUtils.UndoGroup` 组织可追踪的编辑，失败时显式补偿并核验结果。保存、发布和任意脚本均不保证可撤销。
- **基于 Schema 的节点检索**：启动或首次连接时自动扫描 Designer 内置资源库与用户自定义库，构建结构化节点 Schema 索引（节点路径、分类、输入输出引脚 ID、数据类型、默认值、范围）。
- **视觉 + 量化双闭环**：不仅把节点纹理和 2D/3D 视口以 MCP `ImageContent` 返回给多模态 LLM，还在 Server 端通过 NumPy/Pillow 提供灰度直方图、动态范围、接缝连续性、法线合法性等定量指标。
- **声明式批量构建优先，原子微调兜底**：提供 JSON DSL 批量建图工具，一轮调用即可搭建完整子图并自动排版；同时保留细粒度调参/改线工具用于精细迭代。

---

## 2. 社区现有方案调研与对比

下表基于各项目 README，仅比较公开描述的结构，未对其性能和功能覆盖做实测。

| 项目 | 公开设计 | 对本项目的启发 |
| --- | --- | --- |
| [matthieuhuguet/substance-designer-mcp](https://github.com/matthieuhuguet/substance-designer-mcp) | 每条命令新建本地 TCP 连接，使用四字节大端长度前缀 | 长连接方案需另测断线、半帧和重连 |
| [catalin-enache/substance-designer-mcp](https://github.com/catalin-enache/substance-designer-mcp) | 外部服务、主线程脚本桥、按需提供 `get_guide` 与离线处理 | 让客户端按需获取指南，隔离图像分析 |
| [yamahigashi/dcc-mcp-substancedesigner](https://github.com/yamahigashi/dcc-mcp-substancedesigner) | 使用 `dcc-mcp-core`，区分客户端网关和诊断后端 | 明确客户端接口与内部桥的边界 |
| [cavi-ai/substance-mcp](https://github.com/cavi-ai/substance-mcp) | 各应用独立运行本地服务，共享资产工作区 | 限定文件访问范围并定义跨应用交付路径 |

本设计优先验证双进程通信、资源定位、可恢复的批量编辑与视觉反馈。

---

## 3. 总体系统架构

### 3.1 分层架构图

```mermaid
flowchart TB
    subgraph ClientTier["1. AI 客户端层 (MCP Host)"]
        Agent["Codex / Google Antigravity<br/>其他 MCP 兼容客户端"]
    end

    subgraph ServerTier["2. MCP Server 层 (独立 Python 进程 · Thick Server)"]
        Transport["MCP Transport<br/>stdio / Streamable HTTP"]
        Router["FastMCP 工具集与权限过滤<br/>Tools / Resources / Prompts"]
        Catalog["节点库语义索引器<br/>(Atomic + Builtin .sbs + User Lib)"]
        DSL["声明式批量构建 & DAG 自动布局引擎"]
        Vision["视觉与图像量化分析器<br/>(Pillow / NumPy: 直方图/接缝/法线质检)"]
        Guides["knowledge/ 共享指南<br/>Resources / Codex 与 Antigravity Skills"]
        RPCClient["JSON-RPC 2.0 Client<br/>(连接池 / 心跳 / 自动重连)"]
    end

    subgraph PluginTier["3. Substance Designer 插件层 (DCC 内嵌 · Thin Plugin)"]
        DockUI["Qt 插件管理面板<br/>(状态灯 / 端口 / 权限开关 / 日志)"]
        SockThread["后台 TCP Socket 线程<br/>(QThread / threading)"]
        Bridge["Qt 跨线程调度桥<br/>Signal/Slot (Qt.QueuedConnection) + Future"]
        Guard["实例与操作记录<br/>主线程复核修订和权限"]
        Executor["主线程命令执行器<br/>(SDHistoryUtils.UndoGroup + SDValue 转换)"]
        Files["私有临时目录<br/>预览 PNG / 数据 NPY"]
        SDAPI["Substance Designer 原生环境<br/>sd.api / Qt 2D & 3D Viewports"]
    end

    subgraph HeadlessTier["4. 可选无头批处理层 (SAT Backend)"]
        SAT["sbscooker / sbsrender / pysbs<br/>(CI/CD 批量烘焙与无 GUI 编译)"]
    end

    Agent <-->|"MCP Protocol<br/>(JSON-RPC + ImageContent)"| Transport
    Transport --> Router
    Router --> Catalog
    Router --> DSL
    Router --> Vision
    Router --> Guides
    Router --> RPCClient
    Router -.->|"离线批量渲染"| SAT

    RPCClient <-->|"Local TCP 127.0.0.1:9877<br/>Length-Prefixed JSON-RPC 2.0"| SockThread
    SockThread -->|"emit(method, params, ticket)<br/>Qt.QueuedConnection"| Bridge
    Bridge --> Guard --> Executor
    Executor --> Files --> Vision
    Executor <--> SDAPI
    DockUI -.->|"监控与控制"| SockThread
```

### 3.2 为什么选择“双进程解耦架构”？

| 评估维度 | 方案 A：双进程解耦（外部 MCP Server + 内部薄插件）【推荐】 | 方案 B：单进程嵌入式（MCP Server 直接跑在 Designer 内） |
| :--- | :--- | :--- |
| **MCP 协议兼容性** | Codex 和 Antigravity 各自启动 stdio 子进程，或连接共享 HTTP 服务 | 嵌入式服务若要接入 stdio 客户端，通常需要额外桥接进程 |
| **Python 依赖隔离** | MCP Server 运行在独立 `uv` 虚拟环境中，自由使用 `mcp`、`pydantic`、`numpy`、`pillow`、`scipy`，不污染 Designer 内置 Python | 需向 Designer 私有 Python 注入第三方包，极易与 Qt/内置包冲突且跨版本易坏 |
| **热更新与开发效率** | 修改工具 Schema、排版算法、Prompt、分析逻辑仅需重启 MCP Server，**无需重启 Designer** | 每次改代码都需重新加载插件甚至重启笨重的 Designer |
| **UI 流畅度与崩溃隔离** | 统计和检索可外移，宿主仍需计算和保存纹理 | 图像/序列化处理占用主线程或 GIL，易导致视口卡顿 |
| **故障恢复** | Designer 重启后 MCP Server 自动重连；断线后先核对在途操作 | 严重异常可能直接带崩 Designer 进程 |

> **结论**：采用 **方案 A（外部 Thick MCP Server + 内部 Thin Plugin）** 作为主架构；MCP Server 自身支持通过 CLI 参数 `--transport stdio`（默认）或 `--transport streamable-http` 启动，兼顾所有客户端形态。

---

## 4. 进程间通信协议设计 (IPC / JSON-RPC)

### 4.1 传输与帧定界（Framing）

MCP Server 与 Designer 插件之间通过本地回环地址 `127.0.0.1` 的 TCP 长连接通信（默认端口 `9877`，支持环境变量 `SD_MCP_PORT` 覆盖及多实例端口注册文件 `~/.sd_mcp/instances.json`）。

采用 **4 字节大端无符号整数长度前缀 + UTF-8 JSON-RPC 2.0 载荷**（Length-Prefixed Framing），避免大体积 Graph JSON 或多行 Python 脚本被 TCP 拆包/粘包截断：

```text
+---------------------------+----------------------------------------+
|  Payload Length (4 bytes) |  UTF-8 Encoded JSON-RPC 2.0 Payload    |
|  uint32 big-endian (>I)   |  (e.g. {"jsonrpc":"2.0", "id":...})    |
+---------------------------+----------------------------------------+
```

长度只计算 UTF-8 载荷字节。循环读满帧头和正文，按连接串行写完整帧。分配前拒绝零长度或超过 32 MiB 的帧，遇到半帧 EOF、读取超时或非法长度立即断开。限制连接数、排队数、嵌套深度和每批节点数。图快照超限时分页，图像经受控临时目录传递。

**连接与写入约定**

1. 插件每次启动分配新的 `instance_id`，在仅当前用户可读写的目录中原子登记端口与实例信息。多实例未指定目标时禁止写入。首帧 `bridge.hello` 校验私有协议版本、目标实例和必需的随机会话凭据。凭据通过受保护的本地渠道提供，禁止通过 MCP 工具、日志或发现列表返回。认证前不接受业务请求。
2. `sd_list_instances` 枚举可连接实例。只有一个可用实例时 Server 可在接收请求时解析并固定目标。多实例时，调用方逐次传 `instance_id`，缺失时返回候选实例，不写入，也不修改其他会话的默认目标。插件签发会话内唯一的 `package_id`、`graph_id`，节点 ID 限定在图内。另存、关闭重开或重连后重新核对目标。
3. JSON-RPC 的 `id` 仅匹配请求和响应。插件按实例、调用方和操作 ID 保存参数摘要及执行状态，同键不同参数拒绝，同一操作只执行一次。通过内部 `operation.status` 查询排队、运行、成功、失败或取消。缓存限时限量，运行中记录不得淘汰。掉线、重启或记录过期后结果未知时重新读图核对，禁止自动重放写请求。

**调用方如何恢复写操作**

- 调用方在提交前生成并保留唯一的 `operation_id`。超时或断线后，用原 `instance_id` 和 `operation_id` 调用 `sd_get_operation_status`，由 Server 转发到 `operation.status`，无需再提供图句柄。插件在入队前登记操作，状态查询读取线程安全的记录，避免排在阻塞的 GUI 操作后面。
- 返回 `queued`、`running`、`succeeded`、`failed`、`cancelled` 或 `unknown`。结束时附带变更摘要、新修订或恢复结果。重连时须重新认证同一调用方，不能仅凭操作 ID 读取他人的记录。原实例消失、无法验证归属或记录过期时不得推断执行失败。

**修订检查与人工编辑**

- MCP 只公开一个不透明的 `revision`。修改已有图时提交 `expected_revision`，成功后使用新值。包级操作使用包摘要中的修订，覆盖包的资源清单及受影响图。首次创建独立包无需旧修订。图摘要与修订取自同一次主线程读取。
- Phase 1 默认 `conflict_policy="strict"`。读取摘要和执行写入前，都在主线程按固定顺序收集节点 ID、定义或资源、完整连线端点、坐标、非默认输入和继承方式。按类型规范化后生成内容摘要，附带会话与目标身份。不能只靠插件写入计数、文件回调或 `SDPackage.isModified()` 判定人工编辑。
- 对本次写入涉及的默认值、注解、资源或函数图等额外状态，在读取时保存可比较的快照，写前复核。快照缺失或对象无法可靠读取时拒绝相关写入，返回未覆盖范围，不能假定未变。检查和变更在同一主线程任务内完成，禁止在两者之间让出事件循环。
- Phase 2 先测大图，再决定是否启用内部拓扑、参数、布局和资源分项摘要。仅当可证明差异局限于布局且本次操作不读写布局时才接受 `ignore_layout`。对外仍传一个令牌。能力未启用时显式拒绝该策略。

### 4.2 协议报文示例

**请求（MCP Server -> Designer Plugin）**：
```json
{
  "jsonrpc": "2.0",
  "id": "req_8f91a2c0",
  "method": "graph.build_batch",
  "params": {
    "graph_id": "g_42",
    "operation_id": "op_91",
    "expected_revision": "r7",
    "timeout_ms": 30000,
    "undo_label": "MCP: Add Blend",
    "nodes": [{"ref": "n_blend", "type": "sbs::compositing::blend", "position": [0, 0]}],
    "connections": [],
    "dry_run": false,
    "auto_layout": false
  }
}
```

**成功响应（Designer Plugin -> MCP Server）**：
```json
{
  "jsonrpc": "2.0",
  "id": "req_8f91a2c0",
  "result": {
    "created_nodes": {"n_blend": "1234567890"},
    "revision": "r8",
    "warnings": [],
    "elapsed_ms": 42
  }
}
```

**另一笔连线请求的预检错误**：
```json
{
  "jsonrpc": "2.0",
  "id": "req_8f91a2c1",
  "error": {
    "code": -32004,
    "message": "Pin type mismatch: cannot connect Color output 'unique_filter_output' to Grayscale input 'input1'",
    "data": {
      "error_type": "PIN_TYPE_MISMATCH",
      "source_node": "n_albedo",
      "target_node": "n_height_blend",
      "suggestion": "Inspect both pins and select a compatible conversion.",
      "recovery": "not_started",
      "rolled_back": false
    }
  }
}
```

### 4.3 标准化错误码体系

| 错误码 | 标识 | 含义与 Agent 处理建议 |
| :--- | :--- | :--- |
| `-32001` | `NO_ACTIVE_GRAPH` | 当前无打开或指定的图；Agent 应先调用 `sd_list_packages` 或 `sd_create_graph` |
| `-32002` | `NODE_DEFINITION_NOT_FOUND` | 节点 ID 或库资源路径无效；Agent 应调用 `sd_search_nodes` 查证 |
| `-32003` | `PROPERTY_NOT_FOUND` | 参数或引脚 ID 不存在；Agent 应调用 `sd_inspect_node_schema` 获取准确 ID |
| `-32004` | `PIN_TYPE_MISMATCH` | Color/Grayscale 或数据类型不匹配；根据 `suggestion` 插入转换节点 |
| `-32005` | `TYPE_CONVERSION_ERROR` | 参数值类型与 `SDValue` 不兼容；检查向量维度或枚举范围 |
| `-32006` | `COMPUTE_FAILED` | 计算已明确失败，检查图和分辨率 |
| `-32007` | `MAIN_THREAD_TIMEOUT` | 确认尚未开始且已取消，检查模态窗口和队列 |
| `-32008` | `PERMISSION_DENIED` | 未授权或越过工作区边界 |
| `-32009` | `STALE_TARGET` | 目标实例、图或修订不匹配，重新读取摘要 |
| `-32010` | `OUTCOME_UNKNOWN` | 返回操作 ID，先查状态，禁止盲重试 |
| `-32011` | `RECOVERY_INCOMPLETE` | 补偿不完整，列出残留修改并暂停写入 |
| `-32012` | `BUSY` | 队列满、主线程重入或模态状态下拒绝新操作 |
| `-32013` | `INSTANCE_REQUIRED` | 用 `sd_list_instances` 选择目标，再显式传入实例 ID |
| `-32014` | `UNSUPPORTED_CAPABILITY` | 查询 `sd_get_status`，检查当前能力、权限和未验证项 |
| `-32015` | `PREVIEW_UNAVAILABLE` | 返回目标引脚、尝试过的求值路径和失败原因 |
| `-32016` | `FUNCTION_ONLY` | 禁止直接读写属性值，检查函数图或改用 `sd_edit_function_graph` |
| `-32017` | `OPERATION_ID_CONFLICT` | 同一操作 ID 对应不同请求，先查询旧操作并核对意图 |

---

## 5. Substance Designer 内部插件设计 (Thin Plugin)

### 5.1 插件包目录规范与安装路径

Substance 3D Designer 要求每个插件位于独立目录中，包含 `pluginInfo.json` 与同名的入口模块：

```text
sd_mcp_bridge/
├── pluginInfo.json          # 插件元数据（name 必须与入口模块/包名一致）
└── sd_mcp_bridge/           # Python 包（或 sd_mcp_bridge.py）
    ├── __init__.py          # 暴露 initializeSDPlugin() / uninitializeSDPlugin()
    ├── qt_compat.py         # PySide2 与 PySide6 统一兼容层
    ├── rpc_server.py        # 后台 TCP Socket 服务线程与帧编解码
    ├── main_dispatcher.py   # Qt Signal/Slot QueuedConnection 主线程调度器
    ├── sd_value_codec.py    # JSON <-> SDValue* / SDUsage / Inheritance 双向编解码器
    ├── handlers/            # 按模块拆分的 sd API 原语处理器
    │   ├── workspace.py     # Package / Graph 管理
    │   ├── nodes.py         # 节点创建(原子/实例)、删除、连线、设参
    │   ├── batch.py         # 批量建图、UndoGroup 分组、Frame/Comment
    │   ├── catalog.py       # 扫描 DefaultResourcesDir 与用户库资源元数据
    │   ├── preview.py       # compute()、SDTexture.save()、2D/3D 视口截图
    │   ├── export.py        # 贴图导出与 SDSBSARExporter
    │   └── python_exec.py   # 可选高权限 Python 执行器
    └── ui_panel.py          # Designer 内置 Dock 面板与菜单项
```

**`pluginInfo.json` 示例**：
```json
{
  "metadata_format_version": "1",
  "name": "sd_mcp_bridge",
  "version": "1.0.0",
  "author": "SubstanceDesignerMCP",
  "min_designer_version": "15.1.3",
  "platform": "any"
}
```

**插件发现与安装**

按 [Adobe 插件搜索路径](https://experienceleague.adobe.com/en/docs/substance-3d-designer/using/scripting/plugin-search-paths)，在 Edit → Preferences → Projects → 目标项目文件 → Python 添加包含插件的目录，或在启动前设置 `SBS_DESIGNER_PYTHON_PATH`。先在插件管理器验证加载和卸载，再启用自动加载。区分开发目录和[分发包结构](https://experienceleague.adobe.com/en/docs/substance-3d-designer/using/scripting/packaging-plugins)，发布前按实测结果设置最低版本。

### 5.2 PySide2 / PySide6 跨版本兼容层 (`qt_compat.py`)

15.1.3 的 `qtforpythonuimgrwrapper.py` 导入 PySide6。按宿主已加载的 Qt 绑定选择分支，禁止向宿主注入另一套 Qt。以下示例假定环境只提供一套绑定。

```python
try:
    from PySide6 import QtCore, QtGui, QtWidgets
    from PySide6.QtGui import QAction
    PYSIDE_VERSION = 6
except ImportError:
    from PySide2 import QtCore, QtGui, QtWidgets
    from PySide2.QtWidgets import QAction
    PYSIDE_VERSION = 2

QUEUED_CONNECTION = QtCore.Qt.ConnectionType.QueuedConnection if PYSIDE_VERSION == 6 else QtCore.Qt.QueuedConnection
```

### 5.3 核心线程模型：后台 Socket + Qt 主线程同步调度

这是整个插件最关键的稳定性基石。绝不能在 Socket 线程中直接调用 `sd.getContext()`，也不能使用低效的轮询。标准工程范式是 **`Signal/Slot (QueuedConnection)` + `concurrent.futures.Future`**：

```python
from concurrent.futures import Future, TimeoutError as FutureTimeout
from time import monotonic
from .qt_compat import QtCore, QUEUED_CONNECTION


class MainThreadDispatcher(QtCore.QObject):
    """驻留在 Designer 主线程中的命令调度器。"""
    _dispatch_signal = QtCore.Signal(str, dict, object)  # (method, params, ticket)

    def __init__(self, handler_registry: dict, parent=None):
        super().__init__(parent)
        self._registry = handler_registry
        # 强制使用 QueuedConnection，确保槽函数在 Qt 主事件循环中安全执行
        self._dispatch_signal.connect(self._execute_on_main_thread, QUEUED_CONNECTION)

    def invoke_sync(self, method: str, params: dict, timeout_sec: float = 30.0):
        """供后台 Socket 线程调用：投递任务到主线程并阻塞等待结果。"""
        future = Future()
        deadline = monotonic() + timeout_sec
        self._dispatch_signal.emit(method, params, (future, deadline))
        try:
            return future.result(timeout=timeout_sec)
        except FutureTimeout:
            if future.done():
                return future.result()  # 区分 handler 本身抛出的 TimeoutError
            if future.cancel():
                raise TimeoutError("MAIN_THREAD_TIMEOUT: cancelled before start")
            if future.done():
                return future.result()
            raise TimeoutError("OUTCOME_UNKNOWN: check operation.status")

    @QtCore.Slot(str, dict, object)
    def _execute_on_main_thread(self, method: str, params: dict, ticket):
        future, deadline = ticket
        if not future.set_running_or_notify_cancel():
            return
        try:
            if monotonic() >= deadline:
                raise TimeoutError("MAIN_THREAD_TIMEOUT: expired before start")
            handler = self._registry.get(method)
            if handler is None:
                raise KeyError(f"Unknown RPC method: {method}")
            result = handler(params)
            future.set_result(result)
        except Exception as exc:
            future.set_exception(exc)
```

**调度与卸载规则**（参见 [Python Future 状态转换](https://docs.python.org/3/library/concurrent.futures.html#concurrent.futures.Future.set_running_or_notify_cancel)）：
1. 初始化时在 GUI 线程创建并持有调度器。以上仅示意 Future 的竞争处理，生产版在调用 handler 前还需检查卸载标记、模态状态、目标修订及写入重入锁。嵌套事件循环可能在上一次编辑完成前分发下一条消息。
2. 禁止主线程等待自身。超时或 MCP 取消时仅取消未开始的工作，已运行的原生调用无法通过 Future 强制终止。操作状态由插件独立维护，完成后即使连接已断也要登记结果。
3. 卸载时先停止接收，取消待执行任务，等待运行中的操作安全结束后再释放 UI 和信号。主线程不得阻塞等待依赖自身的工作线程。

### 5.4 历史分组与失败恢复 (`UndoGroup`)

常规图编辑在最外层统一使用 `SDHistoryUtils.UndoGroup`：

```python
from sd.api.sdhistoryutils import SDHistoryUtils

def run_in_undo_group(label: str, fn):
    """将多步节点操作合并为一个历史组，补偿由调用方负责。"""
    with SDHistoryUtils.UndoGroup(label):
        return fn()
```

[Adobe 撤销文档](https://experienceleague.adobe.com/en/docs/substance-3d-designer/using/scripting/undo-and-redo)说明了历史分组。本机 15.1.3 的 `sd/api/sdhistoryutils.py` 在 `__exit__` 中无条件调用 `commitTransaction()`，异常也会结束并提交分组。上面的包装器仅合并历史。

1. **预检**。先检查资源、别名、引脚、类型、环路、数量及修订。首版批量接口只允许新增节点、随批次创建的标注及连接到空闲输入，拒绝覆盖既有连接和不可恢复的删除。
2. **补偿**。变更前保存受影响的属性、继承方式、旧连接和布局，逐步登记新对象。在分组内部捕获失败，按依赖逆序撤销本次操作，保留原始异常和补偿错误。禁止盲目触发全局 Undo。
3. **核验**。退出分组后比较受影响状态。未写入返回 `not_started`，确认已恢复才返回 `recovery: restored, rolled_back: true`。其余返回 `partial` 或 `unknown` 和待核查对象。磁盘写入另行处理。

### 5.5 插件内置 UI 面板

通过 `app.getQtForPythonUIMgr()` 在 Designer 顶部菜单增加 `MCP Bridge` 菜单及可停靠面板（`newDockWidget(identifier, title)`），提供：
- 服务运行状态指示灯（绿=已连接 MCP Client / 黄=监听待连 / 红=已停止）
- 端口设置与一键重启服务按钮
- 安全开关：`[x] 允许执行任意 Python 代码 (sd_execute_python)`（面板默认勾选，每次执行仍须批准）
- 只读请求日志列表（显示时间、调用的方法名、耗时、状态），方便美术师实时看到 AI 正在做什么。

---

## 6. MCP Server 端核心模块设计 (Thick Server)

### 6.1 模块一：节点库自动扫描与语义索引器 (Node Catalog Engine)

Substance Designer 中节点分为两类，API 创建方式完全不同：
1. **原子节点（Atomic Nodes）**：使用 `graph.newNode("sbs::compositing::blend")` 创建。
2. **库实例节点（Library Instance Nodes）**。先复用已加载包，必要时再加载，调用 `pkg.findResourceFromUrl(graph_url)` 获取目标资源，最后调用 `graph.newInstanceNode(resource)`。后两步都可能返回空值，必须检查。

**索引器设计**：
- **首次建库**。优先在外部进程限量解析允许目录中的 XML `.sbs`。15.1.3 样本中，图 ID 取自 `graph/identifier/@v`，标签和分类位于 `attributes`，输入和输出分别为 `paraminputs/paraminput`、`graphOutputs/graphoutput`。保留大小写，默认过滤 `hideInLibrary=1`。无法解析的包记录原因，编译包、动态属性和缺失元数据按需交给插件自省。
- **资源身份**。项目定义 `library://<库别名>/<相对包路径>#<图ID>`，各段做 URI 编码，解析后限制在注册目录内。运行时再解析为 Designer 资源 URL。旧包 `tile_generator.sbs` 和新包 `pattern_tile_generator.sbs` 都有 `tile_generator`，禁止仅按图名选取。
- **缓存**。按宿主版本、根目录、索引格式和文件指纹增量更新，清除已删除条目。写入前核对实际 Schema，冲突时刷新并要求重新规划。
- **语义搜索能力**：支持按名称、分类（`Generators/Noises`、`Generators/Patterns`、`Filters/Blending`、`Filters/Effects`、`Filters/Adjustments`、`Filters/Normal Map`）、用途标签（如搜索 `"brick"`、`"voronoi"`、`"edge wear"`、`"height to normal"`）检索，并返回精确的 `type_uri`、`kind` (`atomic` / `library`) 以及主要引脚摘要。
- **按需 Schema 自省**：当 LLM 选定某节点准备调参时，调用 `sd_inspect_node_schema` 返回该节点的完整输入引脚（可连线 vs 参数）、类型、枚举值映射、默认范围、输出引脚与色彩类型（Color/Grayscale），减少参数名错误。

### 6.2 模块二：SDValue 类型系统自动转换桥 (`sd_value_codec`)

屏蔽 `sd.api.sdvalue*` 繁琐的 C++ 封装类型，允许 LLM 直接传入符合直觉的 JSON 值：

| JSON 表示 | 目标 `SDType` | 转换后 `sd.api` 对象 | 特殊规则与注意事项 |
| :--- | :--- | :--- | :--- |
| `true` / `false` | `bool` | `SDValueBool.sNew(v)` | 自动兼容 0/1 |
| `42` | `int` | `SDValueInt.sNew(v)` | 支持枚举标签字符串自动反查对应 int，禁止硬编码跨版本序号 |
| `0.75` | `float` | `SDValueFloat.sNew(v)` | 自动将 int 转为 float |
| `[1, 2]` | `float2` / `int2` | `SDValueFloat2` / `SDValueInt2` | 校验长度与元素类型，`$outputsize` 另用显式模式 |
| `[0.8, 0.2, 0.1, 1.0]` | `ColorRGBA` | `SDValueColorRGBA.sNew(ColorRGBA(*v))` | 若传入 3 元组 `[r, g, b]` 自动补 `alpha=1.0`；支持 `#RRGGBB` Hex 字符串自动归一化到 `[0, 1]` |
| `"baseColor"` | `SDUsage` | `SDValueArray` of `SDValueUsage` | 按模板解析组件和色彩管理，见第 9.5 节 |
| `[{"pos": 0.0, "color": [0,0,0,1]}, ...]` | Gradient Key Array | `SDValueArray` of `SDValueStruct` | 封装 `sbs::compositing::gradient` 极难手写的 `gradientrgba` / `gradientgrayscale` 结构体数组 |
| `{"mode": "absolute", "value": [1024, 1024]}` | Inheritance + Value | `setInputPropertyInheritanceMethodFromId` + `setInputPropertyValueFromId` | 统一处理 `RelativeToParent` / `RelativeToInput` / `Absolute` 三种继承模式 |

### 6.3 模块三：声明式批量图构建引擎 (Declarative Graph DSL)

**预检与提交**。批量接口默认 `dry_run: true`。先解析当前图和 DSL，校验资源、类型、引脚、重复别名、环路、替换风险与分辨率预算。返回 `valid`、`revision`、预计增量、拟插入的转换、冲突、警告和未验证项。预检不得加载新用户包、创建节点、计算纹理、写盘或增加历史。无法只读确认的依赖必须列出，阻断性错误未解决时不得提交。

提交时复用同一计划，设 `dry_run: false`，附上预检返回的修订与新的操作 ID。Server 重新校验计划，插件在主线程复核修订及权限后执行第 5.4 节流程。预检不锁定图。

下例搭建瓷砖图案的灰度侵蚀链。资源路径、属性及引脚来自 15.1.3 的 XML。示例假设已注册 `builtin`，且已取得目标图句柄和修订号。视觉结果和运行时可用性仍须实测。

```json
{
  "instance_id": "designer_a",
  "graph_id": "g_42",
  "expected_revision": "r7",
  "dry_run": true,
  "undo_label": "Build Tile Height",
  "auto_layout": true,
  "frame": {"title": "01 - Tile Height"},
  "nodes": [
    {
      "ref": "tiles",
      "type": "library://builtin/pattern_tile_generator.sbs#tile_generator",
      "params": {"x_amount": 6, "y_amount": 12}
    },
    {
      "ref": "noise",
      "type": "library://builtin/noise_perlin_noise_v2.sbs#perlin_noise",
      "params": {"scale": 16}
    },
    {
      "ref": "erode",
      "type": "library://builtin/slope_blur.sbs#slope_blur_grayscale_2",
      "params": {"Samples": 16, "Intensity": 0.15}
    }
  ],
  "connections": [
    {"from": "tiles.output", "to": "erode.Source"},
    {"from": "noise.output", "to": "erode.Effect"}
  ]
}
```

**引擎优势**：
- **局部引用 (`ref`) + 现有节点 ID 混用**：支持将新子图无缝连接到图中已有节点（如 `"from": "existing:1049203.output"`）。
- **智能引脚缺省解析**：如果源节点只有一个输出引脚，省略 `.output` 也能自动解析；遇到 Color -> Grayscale 失配时，支持配置 `auto_convert_channels: true` 自动插入 `grayscaleconversion` 节点并给出 warning。
- **增量式图构建**：AI 可以按模块分批构建（Height -> Normal/AO -> BaseColor -> Roughness -> Outputs），每建完一个模块就做一次视觉自检。

### 6.4 模块四：DAG 自动拓扑排版引擎 (Auto-Layout)

有匹配的 Graph View 时，插件通过 `getGraphNodeBBox(graphViewID, node)` 读取左上角及宽高，传给 Server。15.1.3 的 `sd/ui/graphgrid.py` 一级网格为 96，二级为 32。网格只决定对齐，节点尺寸另算。无视图或节点尚未创建时，依据类型与引脚数估算尺寸，标记结果为估算。

**布局算法流程（简化 Sugiyama 分层 DAG 算法）**：
1. **构图与环检测**：发现环时拒绝执行并返回环路，禁止擅自删边。收集目标节点集合及其有向边（忽略孤立节点，单独排在下方区域）。
2. **层级分配 (Layer Assignment)**：使用最长路径法（Longest Path Layering）计算每个节点的列号 `layer`，再将终端 Output 对齐至最大层号。
3. **交叉最小化 (Crossing Reduction)**：采用 Barycenter（重心法）迭代 3~5 轮对每层节点进行 Y 轴排序，大幅减少连线交叉。
4. **坐标分配与防碰撞**。以 260、220 作为初始横纵间距，结合每列最大宽度和实测高度扩展间距。吸附网格后再次检查包围盒，避让未选中的节点。
5. **Frame 包裹计算**：若节点属于某 `SDGraphObjectFrame`，自动计算包围盒（`min_x - pad`, `min_y - pad_top`, `width + 2*pad`, `height + pad_top + pad`）并更新 Frame 位置与尺寸，避免 Frame 之间重叠。

### 6.5 模块五：视觉闭环与图像定量分析 (Vision & Analytics)

AI 仅靠看图有时难以察觉细微的数值问题（例如高度图动态范围全挤在 `[0.0, 0.12]`、Roughness 过亮或出现四方连续接缝）。因此我们提供**视觉 + 量化双轨反馈**：

1. **单节点纹理预览 (`sd_preview_node`)**：
   - 先核算分辨率和显存预算。主线程调用 `graph.compute()`，核对指定输出的 `SDValueTexture.get()` 是否可用且对应当前修订。15.1.3 的绑定只承诺图输出已更新，孤立节点与中间节点的行为须实测。
   - 直读失败或无法确认新鲜度时，仅在可隔离的副本中把目标引脚接到临时 Output，计算后读取纹理，最终销毁副本。禁止改动原图、用户历史或已有输出。
   - 无法隔离、通道不匹配或仍无纹理时返回 `PREVIEW_UNAVAILABLE`。成功时记录求值方式。缩放返回图只减少传输开销。
   - MCP Server 读取 PNG，将其作为 `ImageContent` 返回，同时附带 `TextContent` 量化报告。
2. **2D / 3D 视口截图 (`sd_capture_viewport`)**：
   - 通过 `getQtForPythonUIMgr().getMainWindow()` 查找 2D View / 3D View / Graph View Widget；
   - 仅抓取已授权控件，失败时按第 9.7 节回退。
3. **离线像素定量分析 (`sd_analyze_texture`)**。报告注明原始尺寸、采样尺寸、位深、色彩空间及通道含义。
   - **统计**。分通道报告范围、均值、标准差、分位数与端点占比。遮罩含大量 0 或 1 可能完全正常。
   - **接缝**。按轴比较跨边界差分和内部相邻像素差分的分布，结合平铺预览复核。首尾像素无需完全相等。
   - **法线**。按数据纹理读取，RGB 从 [0,1] 解码至 [-1,1]，记录 Y 轴约定，在归一化之前检查长度。仅对原始浮点数据检查 NaN/Inf，量化后的 PNG 无法证明源数据有限。
   - **Roughness PBR 物理合理性提示**：提醒材质类别对应的典型 Roughness 范围（例如湿滑砖面 vs 干燥混凝土）。

#### 6.5.1 纹理文件交接协议

| 用途 | 插件输出 | Server 处理 |
| --- | --- | --- |
| 视觉预览 | PNG，记录显示转换 | 缩放到请求尺寸，再编码为 MCP 图像。基于 PNG 的统计标为近似 |
| 数据质检（首选） | 原始样本的 [NPY v1.0](https://numpy.org/doc/stable/reference/generated/numpy.lib.format.html)，不做显示转换 | 验证头和大小后以 `numpy.load(..., allow_pickle=False)` 读取，单独处理归一化和非有限值 |
| 数据质检（可选） | `SDTexture.save(path, outputColorSpace="")` 输出 EXR | 空字符串表示不做颜色变换。只在写入端、解码器及 16F/32F 精度往返通过验证后启用 |

1. 插件只在主线程、纹理有效期间读取 `getPixelFormat()`、尺寸、`getPixelBufferAddress()` 和 `getRowPitch()`。校验非空指针、受支持格式、行长及总字节预算。第 y 行按基址加 y 乘有符号行距读取，行距可能为负。只复制有效像素，去掉行填充。不得向后台线程或 RPC 传递原生指针。
2. 后台线程可用标准库 `struct` 按 NPY 规范写入已复制的连续数据，插件无需 NumPy。统一 C 顺序、形状 `(H,W,C)`、小端数值，示例为 LUM16 对应 `<u2`、RGBA16F 对应 `<f2`、RGBA32F 对应 `<f4`。保留通道顺序和源精度。格式未知或无法保持所需精度时返回能力错误，禁止静默改用 PNG。
3. 文件写入请求专属目录，完成后原子改名。RPC 仅返回相对文件名、请求 ID、图修订、形状、类型、通道、色彩空间及字节数。Server 校验目录归属、文件头和预算，读取完成后在 `finally` 中关闭并删除。断线或崩溃遗留文件由插件按有效期清理，跳过在用文件。

---

## 7. MCP 原语完整规范：Tools / Resources / Prompts

下表列出 **37 个核心工具和 1 个可选脚本工具**，代表完整规划。表内只列业务参数。所有实例相关工具接受 `instance_id`，修改既有对象时必须指定目标句柄。写操作携带 `operation_id`，对已有图或包附加第 4.1 节的 `expected_revision`。查询和预检无需新操作 ID。

**MCP 与内部 RPC 的边界**

- 按 [MCP 生命周期](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)完成 `initialize`、版本及能力协商、`notifications/initialized`。只声明实际提供的 tools、resources、prompts，客户端不支持资源时仍可使用查询工具。
- 遵循[传输规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)。外部 stdio 每行一条 UTF-8 消息，内部四字节前缀仅用于插件 TCP。HTTP 端点为 `/mcp`，由 SDK 处理 POST、GET、协议版本头与会话生命周期。
- 按[工具规范](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)提供 `inputSchema`。声明 `outputSchema` 时校验 `structuredContent`，另附文本供旧客户端使用。未知工具等协议错误使用 JSON-RPC error。业务失败返回 `isError: true`，在内容中保留内部错误标识、操作 ID、恢复状态和建议。

**工具集与动态发现**

| 工具集 | 默认分组 |
| --- | --- |
| `inspect` | 实例、状态、操作记录、选区、包和图查询、目录搜索及 Schema |
| `authoring` | 包与图创建、打开、导入、目录刷新、节点编辑、排版及 PBR 输出 |
| `vision` | 计算、纹理预览、视口与分析 |
| `publishing` | 保存、位图导出和 SBSAR 发布 |
| `advanced` | 图级设置、预设、参数暴露、函数图及历史操作 |
| `developer` | 仅含 `sd_execute_python`，默认不注册 |

服务按已实现功能、宿主能力、会话权限和工具集过滤，客户端再应用白名单。离线仍保留状态、实例和操作查询入口。开放写入时保留查询修订与恢复操作所需的工具。能力或授权变化后，若已声明 `tools.listChanged: true`，向受影响会话发送 `notifications/tools/list_changed`，客户端重新调用 `tools/list`。不支持刷新时提示重新连接或重启服务。撤权立即生效，每次执行均重新鉴权，缓存的旧工具名不能绕过权限。

### 7.1 Tools 工具清单

#### 域 1：会话与工程管理 (Workspace & Packages)
| 工具名 | 说明 | 核心参数 | 返回内容 | 底层 `sd` API |
| :--- | :--- | :--- | :--- | :--- |
| `sd_list_instances` | 发现可连接的 Designer 实例 | 无 | 实例 ID、版本、可用状态，不返回凭据 | 本地注册表与认证探测 |
| `sd_get_status` | 一次获取连接、版本、活动目标、权限及能力 | `include_capabilities: bool = True` | `instance_id`、Designer 和 Qt 版本、活动包与图、`capabilities` | 绑定探测与已验证能力记录 |
| `sd_get_operation_status` | 查原实例上的操作，不重放 | `instance_id`, `operation_id` | 状态、变更摘要、修订或恢复信息 | `operation.status` |
| `sd_list_packages` | 列出当前已打开的所有 `.sbs` 包及其内部图列表 | `include_system: bool = False` | 包 ID、包修订、路径、未保存标记、Graph IDs | `SDPackageMgr.getUserPackages()` |
| `sd_create_package` | 创建新的空 `.sbs` 包并可选创建初始材质图 | `graph_name?`, `template?: "empty" \| "pbr_metallic_roughness"` | `package_id`, `package_path?`, `graph_id?`, `revision?` | `pkgMgr.newUserPackage()`, `SDSBSCompGraph.sNew()` |
| `sd_open_package` | 打开磁盘上的 `.sbs` 文件 | `file_path: str` | 打开后的 Package 与 Graph 列表 | `pkgMgr.loadUserPackage()` |
| `sd_save_package` | 保存、另存或保存副本 | `package_id`, `mode: "save" \| "save_as" \| "copy"`, `file_path?` | 路径、当前包句柄与修订 | 依次对应 `savePackage`、`savePackageAs`、`saveCopyOfPackageAs` |
| `sd_import_resource` | 导入位图或 SVG | `package_id`, `file_path`, `kind`, `embed_method` | 资源 URL、依赖方式和新修订 | `SDResourceBitmap` 或 `SDResourceSVG.sNewFromFile(parent, path, embedMethod)` |

新包首次保存用 `save_as`，另存和复制必须提供新路径，复制后原包仍是编辑目标。导入方式按宿主支持映射到 `Linked`、`CopiedAndLinked` 或 `BinaryEmbedded`，检查源和副本路径及 SVG 外部引用。能力值取 `supported`、`unsupported` 或 `unverified`，分别报告打开编辑器、定位节点、读取包围盒、读取选区、隔离求值、像素格式、预设和发布能力。存在方法但行为未经验证时保留 `unverified`，权限另列。

#### 域 2：图检查与计算 (Graph Inspection & Compute)
| 工具名 | 说明 | 核心参数 | 返回内容 | 底层 `sd` API |
| :--- | :--- | :--- | :--- | :--- |
| `sd_create_graph` | 在指定包中创建新 Compositing Graph | `name: str`, `template?: "empty" \| "pbr_metallic_roughness"`, `output_size?: int = 1024` | `graph_id`, `revision`, 初始节点列表 | `SDSBSCompGraph.sNew()` |
| `sd_open_graph` | 在编辑器打开目标图，可选定位节点 | `graph_id`, `focus_node_id?` | 实际视图、定位结果、3D 绑定状态 | `openResourceInEditor`, `focusGraphNode` |
| `sd_get_selection` | 读取当前图选区和可选 Explorer 选区 | `graph_id?`, `explorer_id?` | 图 ID、修订、`selected_node_ids`、标注句柄、资源摘要 | `getCurrentGraphSelectedNodes()`, `getCurrentGraphSelectedObjects()`, `getExplorerSelection(explorerID)` |
| `sd_get_graph_summary` | 获取当前图的轻量拓扑摘要（防 Token 爆炸） | `graph_id?`, `include_selection?: bool` | 修订号、节点 ID/类型/标签/坐标、连线列表、Frames、Outputs、暴露参数摘要和可选选区 | `graph.getNodes()`, `getGraphObjects()` |
| `sd_get_node_detail` | 查询单个或若干节点的全部参数值、继承模式与引脚状态 | `node_ids: list[str]`, `only_non_default: bool = True` | 完整输入/输出属性字典 | `node.getProperties(SDPropertyCategory.*)` |
| `sd_compute_graph` | 同步计算图输出，不保证刷新视口 | `graph_id?`, `max_preview_size?: int = 1024` | 计算耗时、警告信息 | `SDSBSCompGraph.compute()` |
| `sd_set_graph_properties` | 设置父级尺寸、图类型、基础属性、元数据或生成缩略图 | `default_parent_size?`, `graph_type?`, `properties?`, `metadata?`, `generate_thumbnail?` | 回读结果、修订及生成状态 | `setDefaultParentSize`, `setGraphType`, `SDSBSGraphThumbnailGenerator` |
| `sd_manage_presets` | 列出、创建或删除暴露输入的预设 | `action: "list" \| "create" \| "delete"`, `label?`, `inputs?` | 标签、输入值与修订 | `getPresets`, `newPreset`, `addInput`, `deletePreset` |

- 查询选区时核对活动图。无选中对象返回空列表，无视图或图不符时明确报告，禁止把空选区解释为全图。编辑时传回已确认的节点 ID，选择改变不能重新定向已有计划。
- 打开图后等目标 Graph View 可用再定位。旧版缺少接口时返回手动打开提示。打开编辑器不保证 3D View 已切换，提示检查打开图时在 3D 视图显示输出的偏好设置。无法确认绑定时标记 `unverified`，改用带图 ID 的联系表。
- 图级 `$outputsize`、`$format` 和 label、category、author 按宿主 Schema 校验。缩略图创建后异步检查 `isFinished()` 与 `getLastError()`，不得在主线程忙等。预设写入前校验输入 ID 和类型，拒绝重名覆盖。

#### 域 3：节点库检索与 Schema 自省 (Node Catalog — 参数校验)
| 工具名 | 说明 | 核心参数 | 返回内容 | 实现位置 |
| :--- | :--- | :--- | :--- | :--- |
| `sd_search_nodes` | 按关键词、类别或用途检索原子节点与系统/用户库节点 | `query: str`, `category?`, `limit: int = 15` | 匹配节点的 `type_uri`, 标签、分类、简介、核心引脚 | MCP Server 索引引擎 |
| `sd_inspect_node_schema` | 获取某节点类型的完整引脚、参数类型、默认值、范围与枚举项 | `type_uri: str` | 结构化 JSON Schema | 索引缓存 / 插件临时自省 |
| `sd_refresh_node_catalog` | 重新扫描 Designer 系统库与用户自定义 `.sbs` 目录 | `extra_dirs?: list[str]` | 索引节点总数与新增数量 | MCP Server XML 扫描器 |

#### 域 4：节点、连线与参数原子操作 (Fine-grained Graph Editing)
| 工具名 | 说明 | 核心参数 | 返回内容 | 底层 `sd` API |
| :--- | :--- | :--- | :--- | :--- |
| `sd_create_node` | 创建单个原子节点或库实例节点 | `type_uri: str`, `position?: [float, float]`, `params?: dict` | `node_id`, 可用引脚摘要 | `graph.newNode()` / `newInstanceNode()` |
| `sd_delete_nodes` | 批量删除节点（自动断开相关连线） | `node_ids: list[str]` | 已删除节点计数 | `graph.deleteNode()` |
| `sd_connect_nodes` | 批量创建或替换节点连线 | `connections: list[{from_node, from_pin?, to_node, to_pin}]`, `replace?: bool = False`, `auto_convert_channels?: bool = False` | 成功连线列表、自动插入的转换节点 | `node.newPropertyConnectionFromId()` |
| `sd_disconnect_nodes` | 默认只断开精确匹配的边 | `mode: "single" \| "all" = "single"`，端点见下文 | 断开数量与端点 | `getPropertyConnections` + `SDConnection.disconnect()` |
| `sd_set_node_parameters` | 批量写输入、继承方式及注解 | `updates: list[{node_id, params?, inheritance?, annotations?}]` | 回读值和警告 | `setInputPropertyValueFromId`, `setInputPropertyInheritanceMethodFromId`, `setAnnotationPropertyValueFromId` |

- `single` 要求 `from_node, from_pin, to_node, to_pin`。从连接快照比对两端节点和属性，恰好匹配一条才调用该连接的 `disconnect()`。只有显式 `all` 且指定 `node_id, pin_id, direction` 时才调用 `deletePropertyConnections(prop)` 清空引脚。替换已连接输入也必须按单边处理并保留原边用于恢复。
- 按 `SDPropertyCategory` 分派。Output 的 identifier、label、group、usages 按 Annotation 查找。读取详情、生成修订和写值前均检查 `isFunctionOnly()`，为真时禁止直接取值和赋值。常量写入也不能静默覆盖已有函数图。

#### 域 5：声明式批量构建、排版与历史管理 (Batch & Organization)
| 工具名 | 说明 | 核心参数 | 返回内容 | 实现位置 |
| :--- | :--- | :--- | :--- | :--- |
| `sd_build_graph_batch` | **核心主力工具**：单个历史组内批量创建节点、设参、连线、建 Frame/Comment 并自动排版 | `dry_run: bool = True`, `nodes`, `connections`, `frame?`, `comments?`, `auto_layout: bool = True`, `undo_label?` | 预检报告或提交后的 `ref -> node_id` 映射与修订、警告列表 | Server DSL 校验 + Plugin `UndoGroup` |
| `sd_auto_layout_graph` | 对全图或指定子图执行 DAG 拓扑自动排版并调整 Frame 包围盒 | `node_ids?: list[str]`, `spacing_x?: float = 260`, `spacing_y?: float = 220` | 更新的节点与 Frame 数量 | Server 布局计算 + Plugin `setPosition()` |
| `sd_manage_annotations` | 创建、更新或删除 Frame 与 Comment | `action: "create_frame" \| "create_comment" \| "update" \| "delete"`, `annotation_id?`, `parent_node_id?`, `title?`, `text?`, `color?` | 会话级 `annotation_id` | `SDGraphObjectFrame`, `SDGraphObjectComment` |
| `sd_undo_redo` | 执行原生撤销或重做 | `action: "undo" \| "redo"`, `steps: int = 1` | 执行状态 | 仅实测支持时开放，须确认目标历史项并经用户同意 |

15.1.3 的图形标注没有可依赖的稳定原生 ID。插件生成限定到实例、图与会话的标识并维护对象映射。更新或删除前核实对象仍在原图中，重开、撤销重做或对象身份不明确时使句柄失效，返回 `STALE_TARGET` 并要求刷新摘要。禁止以数组下标或标题定位。自由注释用 `SDGraphObjectComment.sNew(graph)`，节点附属注释用 `sNewAsChild(node)`。

#### 域 6：PBR 输出、暴露参数与高级图能力 (Outputs, Parameters & Functions)
| 工具名 | 说明 | 核心参数 | 返回内容 | 底层 `sd` API |
| :--- | :--- | :--- | :--- | :--- |
| `sd_setup_pbr_outputs` | 一键规范化/创建标准 PBR 输出节点并设置正确的 `SDUsage` 与色彩空间 | `workflow: "metallic_roughness" \| "specular_glossiness"`, `channels: list[str]`, `normal_format?: "opengl" \| "directx"` | 各通道 Output 节点 ID 映射 | `sbs::compositing::output`, `SDUsage` |
| `sd_expose_parameter` | 将节点参数暴露为 Graph 外部可调输入参数（供 `.sbsar` 在引擎/Painter 中使用） | `node_id: str`, `param_id: str`, `expose_id: str`, `label: str`, `group?: str`, `min?`, `max?`, `default?` | Graph Input Property ID | `graph.newProperty()`, `newPropertyGraph()`, `SDSBSFunctionGraph` |
| `sd_edit_function_graph` | 针对节点参数或 Pixel Processor 构建简单函数图表达式（支持四则/lerp/get_float 等 AST 自动转为 `SDSBSFunctionGraph`） | `node_id: str`, `param_id: str`, `expression_ast: dict` | 函数图节点摘要 | `node.newPropertyGraph()`, `SDSBSFunctionGraph` |

暴露参数时以 `graph.newProperty(id, type, SDPropertyCategory.Input)` 建立输入，按属性定义调用 `setPropertyAnnotationValueFromId` 写标签、分组、范围、步长等。创建 `node.newPropertyGraph(prop, "SDSBSFunctionGraph")` 后，用匹配类型的 `sbs::function::get_*` 读取暴露输入。两种工具都要将最终表达式节点设为输出，即 `func_graph.setOutputNode(result_node, True)`。改动输入后验证实际输出随之变化，不能只检查节点存在。

#### 域 7：视觉闭环与量化质检 (Visual Feedback & QA)
| 工具名 | 说明 | 核心参数 | 返回内容 | 实现位置 |
| :--- | :--- | :--- | :--- | :--- |
| `sd_preview_node` | 按第 6.5 节求值指定引脚，返回多模态图片与基础统计 | `node_id: str`, `output_pin?: str`, `preview_size?: int = 512`, `include_stats?: bool = True` | `ImageContent (PNG)` + `TextContent (统计摘要)` | Plugin `SDTexture.save()` + Server Pillow/NumPy |
| `sd_preview_contact_sheet` | 将多张通道（如 BaseColor/Normal/Roughness/Height）拼成 2x2 带标签联系表一次返回 | `node_ids: list[str]`, `tile_size?: int = 384` | 单张 `ImageContent` 拼图（极大节省多模态成本） | Plugin 导出 + Server Pillow 拼图 |
| `sd_capture_viewport` | 截取 Designer 的 3D 视口、2D 视口或节点图窗口 | `target: "3d_view" \| "2d_view" \| "graph_view" \| "main_window"`, `max_width?: int = 1024` | `ImageContent (PNG)` | Qt `getQtForPythonUIMgr()` + `grab()` |
| `sd_analyze_texture` | 检查直方图、裁剪率、接缝、法线和单通道开口遮罩。双轴平铺的开口检查使用 `opening_tiled` | `node_id: str`, `output_pin?`, `checks: list["histogram" \| "tiling" \| "normal" \| "pbr_range" \| "opening" \| "opening_tiled"]` | 数据来源、精度、结构化质检报告与改进建议 | Plugin 导出 + Server NumPy 分析 |

#### 域 8：导出与发布 (Export & Publish)
| 工具名 | 说明 | 核心参数 | 返回内容 | 底层 `sd` API |
| :--- | :--- | :--- | :--- | :--- |
| `sd_export_bitmaps` | 导出当前图的全部或指定输出通道为位图文件 | `output_dir: str`, `format: "png" \| "tga" \| "exr" \| "tif"`, `resolution?: int = 2048`, `bit_depth?: int` | 导出文件路径列表与耗时 | `graph.compute()`, `exportSDGraphOutputs()` / `SDTexture.save()` |
| `sd_publish_sbsar` | 编译指定包 | `package_id`, `output_path`, `compression_mode?`, `expose_output_size?`, `expose_random_seed?`, `expose_pixel_size?`, `icon_enabled?` | 路径、大小、选项及暴露参数清单 | `SDSBSARExporter.sNew()` |

发布前按请求设置 `setExposeOutputSize`、`setExposeRandomSeed`、`setExposePixelSize`、`setIconEnabled` 和 `setCompressionMode`。压缩模式 auto、best、none 对应 `SDCompressionMode.Auto`、`Best`、`NoCompression`。调用 `exportPackageToSBSAR(package, outPath)` 后校验产物与暴露参数。

#### 域 9：逃生舱（受控高级能力）
| 工具名 | 说明 | 核心参数 | 返回内容 | 安全约束 |
| :--- | :--- | :--- | :--- | :--- |
| `sd_execute_python` | 在 Designer 主线程执行自定义 Python 代码（用于处理尚未封装的极冷门 API，如自定义 FX-Map/Model Graph） | `code: str`, `wrap_undo: bool = True`, `undo_label?: str` | `stdout`, `return_value`, `traceback?` | **服务端默认关闭，面板默认勾选**；仅限本机 stdio，插件面板逐次批准；记录审计日志 |

---

### 7.2 MCP Resources 设计（动态上下文与指南）

通过 MCP Resources 按需向 Agent 提供背景知识和领域指南，避免在系统提示词里塞入几万 Token：

- `sd://workspace/status` — 当前打开的 Package、Graph 列表及活动图基本信息
- `sd://graph/active/summary` — 当前活动图的紧凑拓扑 JSON
- `sd://catalog/atomic-nodes` — 全部 `sbs::compositing::*` 原子节点及其引脚速查表
- `sd://catalog/categories` — 节点库分类树及每类高频推荐节点
- `sd://guides/pbr-best-practices` — Substance Designer PBR 程序化材质建模范式（宏观形状 -> 中观结构 -> 微观高频细节；Height 驱动 Normal/AO/Curvature/Roughness/BaseColor 的黄金链路）
- `sd://guides/api-conventions` — `$outputsize` log2 规范、Grayscale/Color 转换规则、常见库节点引脚命名惯例

### 7.3 MCP Prompts 设计（一键专家工作流）

- `create_pbr_material(material_description, style, target_engine)`: 引导 Agent 按照“参考分解 -> 规划模块 -> Height 优先 -> 视觉自检 -> Normal/AO/Albedo/Roughness -> 3D 复核 -> 暴露参数”标准管线制作材质。
- `audit_and_fix_material()`: 引导 Agent 读取当前图摘要，对全部 PBR 输出运行 `sd_analyze_texture` 和 `sd_preview_contact_sheet`，诊断接缝、过曝、Roughness 失真、法线强度异常并给出修复方案。
- `expose_sbsar_controls(target_parameters)`: 自动识别图中关键控制参数（如砖块数量、磨损强度、苔藓覆盖率、色相偏移）并规范化分组暴露。

---

## 8. 端到端 AI 工作流与时序图

以用户指令 **“帮我做一个带青苔和边缘风化的旧红砖墙 PBR 材质，暴露青苔覆盖率和风化强度，最后导出 2K PNG 和 .sbsar”** 为例： 图中省略重复的目标句柄和操作 ID。每次修改均使用最新修订，后续批次复用相同预检步骤。

```mermaid
sequenceDiagram
    autonumber
    participant User as 用户
    participant Agent as AI Agent (MCP Client)
    participant Server as MCP Server (Thick)
    participant Plugin as Designer Plugin (Thin)
    participant SD as Substance Designer (Main Thread)

    User->>Agent: "制作带青苔的风化旧红砖 PBR 材质并导出"
    Agent->>Server: sd_list_instances() 并选定目标
    Agent->>Server: sd_get_status(instance_id)
    Server-->>Agent: 版本、能力与权限
    Agent->>Server: Read Resource: sd://guides/pbr-best-practices
    Server-->>Agent: 返回 PBR 构建最佳实践

    Agent->>Server: sd_create_package(graph_name="old_mossy_brick", template="pbr_metallic_roughness")
    Server->>Plugin: RPC workspace.create_package
    Plugin->>SD: Qt.QueuedConnection -> newUserPackage + SDSBSCompGraph
    SD-->>Plugin: graph_id + PBR Output IDs
    Plugin-->>Server: OK
    Server-->>Agent: 包与标准 PBR 输出节点已就绪

    Agent->>Server: sd_search_nodes(query="tile generator")
    Server-->>Agent: 返回候选 URI 和引脚摘要
    Agent->>Server: sd_inspect_node_schema(type_uri=选定资源)
    Server-->>Agent: 参数和引脚详情，其他节点逐个核对

    Note over Agent,SD: 阶段一：批量搭建 Height 高度图模块
    Agent->>Server: sd_get_graph_summary(graph_id)
    Server-->>Agent: 当前修订 r7
    Agent->>Server: sd_build_graph_batch(dry_run=true, expected_revision=r7)
    Server-->>Agent: 预计增量、引脚校验、预算和修订 r7
    Agent->>Server: sd_build_graph_batch(dry_run=false, expected_revision=r7, operation_id=op_92)
    Server->>Server: DSL 校验 + DAG 拓扑坐标计算
    Server->>Plugin: RPC graph.build_batch
    Plugin->>SD: 主线程复核修订，匹配后在 UndoGroup 内编辑
    alt 操作完成
        SD-->>Plugin: 节点映射与新修订
        Plugin-->>Server: succeeded
    else 等待超时且已开始执行
        Server-->>Agent: OUTCOME_UNKNOWN 和 op_92
        Agent->>Server: sd_get_operation_status(instance_id, op_92)
        Server->>Plugin: operation.status
        Plugin-->>Server: 状态及可用的结果
        Server-->>Agent: 非成功时暂停后续编辑，禁止盲重试
    end
    Note over Agent,SD: 以下只展示确认成功的路径
    Server-->>Agent: Height 模块节点映射与新修订

    Note over Agent,SD: 阶段二：视觉 + 量化双闭环质检
    Agent->>Server: sd_preview_node(height_final_id, include_stats=true)
    Server->>Plugin: RPC preview.export_node_texture
    Plugin->>SD: 直读或隔离副本求值
    Plugin-->>Server: 私有目录中预览 PNG 的描述信息
    Server-->>Agent: PNG 与预览统计
    Agent->>Server: sd_analyze_texture(height_final_id, checks=[histogram, tiling])
    Server->>Plugin: 请求原精度纹理
    Plugin-->>Server: NPY 文件描述与图修订
    Server->>Server: 验证精度与修订，分析后清理文件
    Server-->>Agent: 动态范围、接缝指标与数据来源

    Note over Agent,SD: 阶段三：搭建 Normal / AO / BaseColor / Roughness / 青苔混合
    Agent->>Server: sd_build_graph_batch(dry_run=false, Normal/AO + 砖块色彩 + 青苔遮罩 + 连接到 PBR Outputs)
    Server->>Plugin: RPC graph.build_batch
    Plugin->>SD: UndoGroup 批量构建并排版
    Plugin-->>Server: 节点 ID 和新修订号
    Server-->>Agent: 返回更新后的图摘要
    Agent->>Server: sd_preview_contact_sheet([basecolor, normal, roughness, height])
    Server-->>Agent: 2x2 多通道联系表 ImageContent
    Agent->>Server: sd_open_graph(graph_id)
    Server-->>Agent: 编辑器和 3D 绑定状态
    Agent->>Server: 绑定确认后 sd_capture_viewport(target="3d_view")
    Server-->>Agent: 已确认的视口图或标明原因的联系表
    Agent->>Server: sd_set_node_parameters(微调青苔 Roughness 与法线强度)

    Note over Agent,SD: 阶段四：暴露参数与导出发布
    Agent->>Server: sd_expose_parameter(node_id, param_id, expose_id, label) 分两次调用
    Agent->>Server: sd_list_packages() 取得当前包修订
    Agent->>Server: sd_save_package(package_id, mode="save_as", file_path="materials/old_mossy_brick.sbs")
    Server-->>Agent: 保存结果和重新核对的目标句柄
    Agent->>Server: sd_export_bitmaps(output_dir="textures", resolution=2048, format="png")
    Agent->>Server: sd_publish_sbsar(package_id, output_path="materials/old_mossy_brick.sbsar")
    Agent-->>User: 汇报完成结果、参数说明与导出文件路径
```

---

## 9. Substance Designer API 技术深坑与避坑指南

在实际工程落地中，以下 9 个 Substance Designer 专属陷阱必须通过架构层代码彻底解决：

### 9.1 主线程安全与模态弹窗阻塞
- 后台访问宿主对象可能不安全。模态对话框可能延迟事件，也可能启动嵌套事件循环造成重入。
- 按第 5.3 节区分排队超时和已开始的操作。后者不得直接告知调用方操作失败或可以安全重试。

### 9.2 原子节点 vs 库实例节点的加载与包管理
- **坑**：很多库节点（如 `tile_sampler.sbs`、`flood_fill.sbs`）不在当前包内，每次 `loadUserPackage()` 如果不缓存或随意 `unloadUserPackage()`，会导致资源引用失效或 Explorer 左侧栏塞满几十个只读系统包。
- **解法**。先检查 `getPackages()` 和用户包路径，再按需加载并创建实例。15.1.3 的 `updatePackages=False` 控制是否更新包，不能保证对 Explorer 隐藏。避免重载用户已修改的包，仅释放由插件独占且已无引用的资源。

### 9.3 Color 与 Grayscale 通道不匹配
- **坑**：将 `Uniform Color (Color)` 直接连到 `Blend` 的 `Opacity (Grayscale)` 或 `Levels (Grayscale)`，API 可能不报错但图内出现红色虚线错误导致下游全黑。
- **解法**：在 `Node Catalog` 中记录每个引脚的期望色彩类型（`Color` / `Grayscale` / `Any`）；`sd_connect_nodes` 与 `sd_build_graph_batch` 预先校验通道一致性，不匹配时返回明确错误或按参数自动插入 `sbs::compositing::grayscaleconversion` / `sbs::compositing::gradient`。

### 9.4 `$outputsize` 的 log2 编码与继承模式
- 绝对尺寸使用 log2，如 1024×1024 对应 `int2(10, 10)`。相对模式使用指数偏移，偏移 -1 表示对应轴减半。
- DSL 强制声明模式。绝对值逐轴校验为正整数且是 2 的幂后再转换，禁止截断。相对模式结合父图或输入推算最终尺寸，无法解析时拒绝超预算风险操作。默认每轴上限 4096 属于项目策略。
- 节点使用 `setInputPropertyInheritanceMethodFromId`，合成图使用 `setPropertyInheritanceMethod(property, method)`。写后回读继承方式和尺寸。

### 9.5 Output 节点的 `SDUsage` 与色彩空间
- **坑**：仅把 Output 节点 Identifier 改成 `baseColor` 并不能让 3D 视口正确识别它为 Base Color 贴图；必须写入 `usages` 注解属性（`SDValueArray` of `SDValueUsage`）。
- 15.1.3 自带的 `resources/templates/01_01_pbr_metallic_roughness.sbs` 中，baseColor、normal、roughness、metallic、height、ambientOcclusion 的 usage 均使用 `RGBA` 组件。组件布局与灰度数据类型是两个概念。
- 按目标模板读取 `SDUsage.sNew(name, components, colorSpace)` 所需字段，回读验证。单独处理项目色彩管理与导出转换。Base Color 按目标工作流编码，法线和标量贴图避免显示用伽马转换。法线 Y 方向须用实际贴图验证。

### 9.6 `Gradient Map` 与 `Curve` 等复杂结构体参数
- **坑**：`sbs::compositing::gradient` 的色标数组与 `sbs::compositing::curve` 的贝塞尔控制点在 `sd.api` 中是嵌套的 `SDValueArray` + `SDValueStruct`，手写极易出错。
- **解法**：在 `sd_value_codec.py` 中提供专用的高层 Schema 转换器，LLM 只需传入 `[{"pos": 0.0, "color": "#3a2618"}, {"pos": 1.0, "color": "#8c4a32"}]` 即可生成完整合法的渐变色标。

### 9.7 3D View 硬件渲染截图黑屏问题
- **坑**：3D View 底层采用 OpenGL/Direct3D/Vulkan 渲染窗口，不同显卡驱动下 `QWidget.grab()` 可能抓出纯黑图。
- **解法**：实现三级截图回退机制：
  1. 优先尝试 `QOpenGLWidget.grabFramebuffer()`（如果目标控件是 OpenGLWidget）或 `widget.grab()`；
  2. 纯黑可能是合法材质。禁用桌面抓取。sd_render_viewport 仅读取现有 3D 帧缓冲，失败时不回退到窗口或通道拼图。sd_get_3d_view_state 只读探测面板和 Qt 元数据，不调用动作、不抢焦点。
  3. 若仍失败（例如窗口被最小化），自动调用 `sd_preview_contact_sheet` 返回多通道拼图并在返回文本中告知原因。

### 9.8 预览计算性能保护
- **坑**：若用户当前把图父级分辨率设为 4K/8K，AI 每微调一步参数就 `compute()` 一次会导致几秒甚至十几秒卡顿。
- 优先在隔离副本低分辨率计算。无法隔离时保留用户图设置，超预算就拒绝。导出检查实际尺寸、格式和位深。15.1.3 的 `sd.tools.export.exportSDGraphOutputs` 只接收图、目录与扩展名，不能单靠它保证分辨率和位深。

### 9.9 避免向 `stdout` 打印任何日志（`stdio` 传输铁律）
- **坑**：MCP `stdio` 模式下，Server 进程中任何 `print()` 或第三方库向 `stdout` 输出的警告都会破坏 JSON-RPC 流导致客户端断开。
- **解法**：MCP Server 启动入口第一时间将所有 `logging` Handler 重定向至 `sys.stderr`，并在代码规范中禁止使用 `print()`。

---

## 10. 可选扩展：Headless 无头模式 (SAT 集成)

对于无 GUI 的服务器环境、自动化材质资产管线（CI/CD）或大批量变体渲染，可在 MCP Server 层无缝接入 **Adobe Substance Automation Toolkit (SAT)**：

- **`sbscooker`**：将 `.sbs` 离线编译为 `.sbsar`（无需打开 Designer GUI）。
- **`sbsrender`**：根据不同 `randomseed` 与暴露参数组合，批量高速渲染数百张 PBR 贴图变体。
- **`pysbs`**：纯无头生成或批处理修改 `.sbs` XML 文档。

在架构中作为独立的 `SATBackend` 插件模块存在：当 Designer GUI 未启动但用户仅请求批量渲染/编译已有 `.sbs` / `.sbsar` 文件时，Server 在确认工具可用、版本兼容、许可和工作区权限后使用 SAT。仅处理已保存文件，明确标注后端和输入版本，无法访问 GUI 未保存的图。

---

## 11. 工程目录结构、配置与部署方案

### 11.1 推荐 Monorepo 目录结构

```text
SubstanceDesignerMCP/
├── pyproject.toml                       # 根配置（uv workspace）
├── README.md                            # 快速上手指南
├── DESIGN.md                            # 本文档
├── knowledge/                           # Designer API、节点、PBR、配方与故障排查的唯一维护源
├── integrations/
│   ├── codex/skills/                    # Codex Skill 入口与生成的参考资料
│   ├── antigravity/                     # Plugin 清单、mcp_config.json、skills/、rules/
│   └── generic-mcp/                     # 通用客户端示例
├── packages/
│   ├── sd-mcp-server/                   # 外部 MCP Server（独立 Python 3.10+）
│   │   ├── pyproject.toml               # 依赖: mcp（内置 FastMCP）, pydantic, pillow, numpy
│   │   └── src/sd_mcp_server/
│   │       ├── __init__.py
│   │       ├── cli.py                   # CLI 入口（支持 --transport stdio / streamable-http）
│   │       ├── server.py                # FastMCP 实例装配（Tools / Resources / Prompts）
│   │       ├── rpc_client.py            # TCP JSON-RPC 客户端（重连/心跳/多实例发现）
│   │       ├── catalog/                 # 节点库 XML 扫描器、缓存与语义搜索引擎
│   │       ├── dsl/                     # 声明式批量构建编译器与通道校验器
│   │       ├── layout/                  # DAG 自动拓扑排版引擎（Sugiyama）
│   │       ├── vision/                  # 联系表拼图、直方图/接缝/法线量化分析器
│   │       ├── guides/                  # 从 knowledge/ 生成的只读资源
│   │       └── tools/                   # 按域拆分的 MCP Tool 注册模块
│   │
│   └── sd-mcp-plugin/                   # Designer 内部薄插件（零外部第三方依赖！）
│       └── sd_mcp_bridge/
│           ├── pluginInfo.json
│           └── sd_mcp_bridge/
│               ├── __init__.py          # initializeSDPlugin / uninitializeSDPlugin
│               ├── qt_compat.py         # PySide2 / PySide6 兼容层
│               ├── rpc_server.py        # 后台 TCP Socket Server
│               ├── main_dispatcher.py   # Qt.QueuedConnection 主线程派发器
│               ├── sd_value_codec.py    # JSON <-> SDValue 类型转换器
│               ├── operations.py          # 按调用方隔离的操作记录
│               ├── revisions.py           # 主线程状态采集与修订比较
│               ├── texture_io.py          # 像素复制与私有文件交接
│               ├── handlers/            # 各模块 sd.api 执行器
│               └── ui_panel.py          # Designer Dock 状态与安全控制面板
│
├── scripts/
│   ├── install_plugin.py                # 跨平台一键安装/软链插件到 Designer plugins 目录
│   └── build_release.py                 # 打包 .sdplugin 与 wheel
│
└── tests/
    ├── unit/                            # Layout、Catalog XML 解析、DSL 编译、Vision 分析单测
    ├── mock_rpc/                        # 使用 Mock Designer RPC 验证全套 MCP Tools
    └── integration/                     # 真机 Substance Designer 端到端集成测试
```

> **零依赖原则（Plugin 侧）**：`sd-mcp-plugin` 必须**只使用 Python 标准库 + Designer 内置 `sd` + `PySide2/6`**，确保用户拷贝文件夹即可即插即用，无需向 Designer 内部 `pip install` 任何第三方包。

### 11.2 本地接入前提

两端使用同一个 MCP Server 实现，注册名统一为 `substance_designer`。以下示例假设 Windows 工作区已完成安装并生成 `.venv/Scripts/sd-mcp-server.exe`。在仓库根目录运行 `uv sync --locked --all-extras` 生成入口。实际部署时替换为本机绝对路径，已有配置只合并对应条目。桌面应用的工作目录和 PATH 可能与终端不同。

| 连接 | 由谁启动 | 客户端填写什么 |
| --- | --- | --- |
| stdio（首选） | 每个客户端各启动一个 Server 子进程 | 可执行文件和参数 |
| Streamable HTTP（后续） | 运维或用户预先启动共享 Server | MCP 端点 `http://127.0.0.1:8765/mcp` 和独立认证配置，明文回环兼容性待测 |
| 插件 IPC | Designer 加载插件后监听 | 仅 Server 连接 `127.0.0.1:9877`，此端口不接受 MCP 请求 |

本地示例要求 Server 与 Designer 处在同一台机器且能访问相同的回环网络和用户凭据。若客户端运行在 WSL、容器、SSH 或云端，先确认启动 Server 的位置。不要把插件端口改绑公网地址来解决连接问题。

### 11.3 Codex

按 [OpenAI MCP 配置指南](https://developers.openai.com/codex/mcp/)，用户级配置默认在 `~/.codex/config.toml`，受信任项目可使用 `.codex/config.toml`。使用桌面设置界面时，在 MCP servers 中添加 STDIO 服务，保存后重启服务。界面与文件配置选一种，避免重复注册。

```toml
[mcp_servers.substance_designer]
command = "E:/Github/SubstanceDesignerMCP/.venv/Scripts/sd-mcp-server.exe"
args = ["--transport", "stdio", "--host", "127.0.0.1", "--port", "9877"]
startup_timeout_sec = 20
tool_timeout_sec = 60
enabled_tools = ["sd_list_instances", "sd_get_status", "sd_get_operation_status", "sd_get_selection", "sd_list_packages", "sd_get_graph_summary"]

[mcp_servers.substance_designer.env]
SD_MCP_PREVIEW_SIZE = "512"
SD_MCP_LOG_LEVEL = "INFO"
```

用 `codex mcp list` 检查注册结果，`codex mcp get substance_designer` 核对命令与参数。进入 Codex CLI 后用 `/mcp` 查看会话中的服务，再实际调用 `sd_get_status` 验证插件连接。只在列表中看到服务名无法证明 Designer 在线。

### 11.4 Antigravity

按 [Google Antigravity MCP 指南](https://antigravity.google/docs/mcp/)，全局文件为 `~/.gemini/config/mcp_config.json`。IDE 和 CLI 可使用项目内的 `.agents/mcp_config.json`。工作区须受信任，全局与项目不要重复定义同名服务。

- **IDE** 在 Agent 侧栏选择 ⋯ → MCP Servers → Manage MCP Servers → View raw config。
- **App** 在 Plugins → Installed → MCP Servers 复制配置路径。若当前布局隐藏此项，切换到 Software Engineering 布局。修改后通过服务菜单 Restart。
- **CLI** 用 `agy mcp list` 查看配置，进入会话后打开 `/mcp` 重新加载并检查连接和工具列表。

```json
{
  "mcpServers": {
    "substance_designer": {
      "command": "E:/Github/SubstanceDesignerMCP/.venv/Scripts/sd-mcp-server.exe",
      "args": ["--transport", "stdio", "--host", "127.0.0.1", "--port", "9877"],
      "timeoutSeconds": 60,
      "enabledTools": ["sd_list_instances", "sd_get_status", "sd_get_operation_status", "sd_get_selection", "sd_list_packages", "sd_get_graph_summary"],
      "env": {
        "SD_MCP_PREVIEW_SIZE": "512",
        "SD_MCP_LOG_LEVEL": "INFO"
      }
    }
  }
}
```

Antigravity 的 `timeoutSeconds` 同时用于连接、列出工具与单次调用。工具可延迟加载，因此说明里应写清每个工具的用途、输入和副作用。首次建索引放到握手之后，避免发现工具时阻塞。

**可选的客户端分发包**。由 `knowledge/` 同步生成 Codex Skills、[Antigravity Plugin](https://antigravity.google/docs/plugins/) 的 skills、rules 和通用 MCP Resources，记录源版本并在 CI 检查内容漂移。Skill 负责引导选区检查、材质建图、质检和失败恢复，规则不授予工具权限。插件内附 MCP 配置与手工配置二选一。缺少 Skills 或 Resources 入口时，仍可通过常规工具完成任务。

### 11.5 从查询到建图

1. **只读检查**。两端先开放示例中的六项工具。可输入“列出 Designer 实例，确认目标后查看版本、能力和活动包。读取当前图摘要与选区，列出选中节点和输出通道。不要改变图或保存文件。”若有多个候选且无法确定目标，先停止写入。
2. **试建材质**。追加 `sd_create_package`、`sd_search_nodes`、`sd_inspect_node_schema`、`sd_build_graph_batch`、`sd_preview_node`。重载后输入“新建测试包和空图。核实 Tile Generator 与 Perlin Noise 的灰度版本，各连接到一个独立 Output。先预检，确认无阻断问题后再提交。分别读取预览和统计，不改原包，不保存工程。”此流程依赖 Phase 2。另测孤立节点时按第 6.5 节记录回退结果。
3. **保存和发布**。按任务单独开放 `sd_save_package`、`sd_export_bitmaps` 或 `sd_publish_sbsar`。核对实例、包、目标路径及覆盖策略。客户端白名单仅控制工具可见性，插件仍须执行第 12.1 节的权限检查。
4. **切换 HTTP**。Phase 4 启用认证后，删除 stdio 的 command、args 和 env。Codex 使用 `url` 与 `bearer_token_env_var`，Antigravity 使用 `serverUrl` 或 `url`，二选一并配置认证。远程部署要求 HTTPS，明文回环 HTTP 需逐版本验证，未通过时沿用本地 stdio。保留各自白名单。禁止把令牌提交到项目文件或复用插件凭据。

### 11.6 两个客户端同时连接

stdio 模式下两个 Server 进程各有自己的内存和锁。由插件统一管理写入队列、操作记录和图修订。HTTP 模式同样按调用方隔离目标句柄与临时文件。不要只凭当前活动窗口决定写入目标。

例如 Codex 和 Antigravity 均读到修订 r7。Codex 成功修改后修订变成 r8。Antigravity 提交基于 r7 的计划时，插件在主线程写入前返回 `STALE_TARGET`。Antigravity 重新读取摘要，保留用户及 Codex 的变更，再生成新计划。若前一请求超时，用 `sd_get_operation_status` 查原操作，按第 4.1 节恢复。

---

## 12. 安全模型与测试验证体系

### 12.1 安全防护策略

1. 插件和 HTTP 服务只监听回环地址。插件强制执行第 4.1 节认证。HTTP 独立认证，校验 Origin，存在且不合法时返回 403。会话 ID 不充当凭据。
2. 任意 Python 具有宿主进程权限，能绕过工具层限制。默认不注册，仅限本机受信会话，由插件面板逐次确认代码，HTTP 禁用。审计记录摘要、耗时和结果，默认不存源码、令牌、完整路径或堆栈。
3. 插件和 Server 都要检查读写根目录。打开、索引、保存、导出和 SAT 路径解析后检查符号链接、目录联接与越界，默认拒绝覆盖。预览只接受本次操作创建的私有临时文件，限制字节和解码像素，完成或异常后清理。
4. 图注释、资源描述和用户包内容仅作数据。限制 XML 文件大小、深度和解析时间，拒绝 DTD 和外部实体。SAT 使用参数数组并限制子进程时间，禁止拼接 shell 命令。
5. 将计算预算、排队截止时间与响应超时分开。记录排队时长、主线程耗时、导出大小和恢复结果。超时不会释放运行中原生计算占用的显存。

### 12.2 三层测试体系

1. **Layer 1 — 纯离线单元测试（CI 每次提交自动跑）**：
   - `Catalog` XML 解析测试（使用脱敏样板 `.sbs` 验证引脚与默认值提取）；
   - `DSL` 编译器测试（循环连线检测、Color/Grayscale 失配检测、自动插入转换节点）；
   - `Layout` DAG 布局测试（验证任意节点间无重叠包围盒、层级单调递增）；
   - `Vision` 图像分析测试（合成纯黑、过曝、有接缝、异常法线测试图验证检测准确率）。
   - 验证 NPY 形状、大小端、跨行填充、正负行距和 NaN/Inf。将输出与已知样本逐值对比，拒绝对象数组、伪造尺寸和截断文件。
2. **Layer 2 — Mock RPC 协议测试**：
   - 启动模拟 TCP JSON-RPC 服务端，验证 FastMCP 工具 Schema、帧编解码、断线重连、超时错误处理与 `ImageContent` 格式合法性。
3. **Layer 3 — 真机 Designer 端到端回归测试**：
   - 覆盖重复操作、人工改图、弹窗重入、执行中断线和插件卸载。每一步注入失败后比对图差异，验证失败补偿不会撤销用户上一步编辑。
   - 协议回归覆盖半帧、粘帧、超限帧、认证失败、错误 Origin、stdio 日志污染、工具错误映射和路径越界。
   - 分版本记录宿主、Qt、平台和通过的能力。先验证 15.1.3，再覆盖旧版。新建包 → 批量编辑 → 手动撤销和重做 → 预览 → 暴露参数 → 保存并重开 → 导出 PNG 和发布 SBSAR，检查实际文件和可调参数。

**真机回归重点**

- 以 15.1.3 为主。11.3.3 用独立测试构建验证 PySide2 加载和缺失 API 的降级，不降低正式包最低版本。记录实际能力，不以年份推断。
- 将同一高度输出连接五条边，精确断开其中一条，其他四条必须保留。再测清空模式。验证注解读写、旧句柄失效、函数专用属性拒绝常量及函数图输出生效。
- 预检前后比较原图、磁盘和历史。预检后手动删节点、改线、改值或移动节点，严格提交须拒绝过期计划。分别用 10、100、500 节点样本记录修订采集和写前复核的主线程 p50、p95 与最坏耗时，达成性能目标并验证冲突覆盖后再考虑放宽布局冲突。
- 对比直连 Output、孤立节点和隔离失败三种预览路径，核实原图、历史、临时文件清理和数据位深。验证保存副本不改变编辑目标、重新打开后资源可解析、预设输入与 SBSAR 发布选项生效。

### 12.3 双客户端验收

分别记录 Codex 和 Antigravity 的版本、使用界面、传输方式及结果。以下是待执行用例。

| 场景 | 通过标准 |
| --- | --- |
| 插件离线后再启动 | 客户端可以发现工具，`sd_get_status` 区分 Server 可用与插件离线，重连后报告真实实例 |
| 最小白名单 | 两端均只开放六项查询工具，能选择实例、查询选区、修订及操作状态，查询不改变历史 |
| 工具与图像兼容性 | 无资源或提示词入口时，使用工具完成查询。预览同时返回 PNG 和文本统计，无法读取图片时明确说明，不能声称已目视检查 |
| 并发与人工操作 | 交换两个客户端的读写顺序，再手工切换活动图，验证旧修订被拒绝且无误写 |
| 超时与重连 | 分别模拟排队超时和执行中断线，核验取消状态或最终结果，图内无重复节点 |
| 升级与工具发现 | 启用后验证工具列表变更通知或重连回退。撤权后即使客户端缓存旧工具也必须拒绝执行。白名单外工具不可见 |

---

## 13. 分阶段实施路线图 (Roadmap)

### Phase 1 — MVP 最小可行闭环（预计 1~2 周）
- [ ] 提供 Codex TOML 与 Antigravity JSON 示例，在两端分别完成 stdio 工具发现、只读查询和离线恢复测试。
- [ ] 完成 `sd-mcp-plugin` 基础框架：`pluginInfo.json`、`qt_compat.py`、TCP Framing Server、`MainThreadDispatcher`（`QueuedConnection` + `Future`）。
- [ ] 完成 `sd-mcp-server` 基础框架：FastMCP (`stdio`)、IPC 认证、目标校验和断线状态查询。
- [ ] 实现两端示例的六项只读工具，`sd_get_status` 默认返回能力矩阵。支持实例发现、显式目标、选区和断线后查询操作。
- [ ] 实现严格修订检查、`sd_create_package`、`sd_create_node`、`sd_connect_nodes`、`sd_disconnect_nodes`、`sd_set_node_parameters`、`sd_compute_graph`、`sd_save_package`。先覆盖空白测试包，无法可靠检查的写入直接拒绝。
- [ ] 打通 `sd_preview_node`（节点纹理导出 + `ImageContent` 返回），验证视觉闭环。
- [ ] 提供 `install_plugin.py` 一键安装脚本。

### Phase 2 — 生产力跃升（预计 2~3 周）
- [ ] 两端分别执行第 11.5 节试建流程，再执行第 11.6 节双客户端冲突测试。
- [ ] 实现 XML 索引与 `sd_search_nodes`、`sd_inspect_node_schema`、`sd_refresh_node_catalog`。
- [ ] 补齐 `sd_open_package`、`sd_create_graph`、`sd_open_graph`、`sd_get_node_detail`、`sd_delete_nodes` 和 `sd_set_graph_properties`。
- [ ] 实现完整 `sd_value_codec`（支持 `$outputsize` log2 自动转换、Hex 颜色、枚举名映射、Gradient/Curve 结构体）。
- [ ] 实现 `sd_build_graph_batch` 的只读 `dry_run`、提交复核、补偿及恢复验证。测量大图开销后评估分层修订与 `ignore_layout`。
- [ ] 实现 `sd_auto_layout_graph` 和 `sd_manage_annotations`，验证图形标注句柄失效及实测包围盒防碰撞。
- [ ] 实现 `sd_setup_pbr_outputs`、`sd_preview_contact_sheet`、`sd_analyze_texture`（直方图/接缝/法线质检）。 覆盖隔离求值及 NPY 高精度交接。
- [ ] 从共享知识库生成 MCP Resources、Prompts 和两端 Skills，支持按工具集启用与动态刷新。

### Phase 3 — 高级材质与完整交付（预计 2~3 周）
- [ ] 实现 `sd_capture_viewport`（2D/3D 视口截图及黑屏自动回退策略）。
- [ ] 实现 `sd_expose_parameter` 与 `sd_edit_function_graph`（支持参数暴露与基础函数图/Pixel Processor 表达式生成）。
- [ ] 实现 `sd_export_bitmaps` 与 `sd_publish_sbsar`。 验证 EXR 精度、SBSAR 选项及保存模式。
- [ ] 实现 `sd_import_resource`、`sd_manage_presets`、缩略图生成，按宿主能力验证 `sd_undo_redo`。
- [ ] 完善 Designer 内置 Qt Dock 管理面板（连接状态灯、端口配置、Python 执行权限开关、实时日志）。可选工具 `sd_execute_python` 仅在逐次授权与立即撤权测试通过后开放。

### Phase 4 — 生态扩展与企业级特性（长期）
- [ ] 验证共享 Streamable HTTP 服务、认证、明文回环兼容性及多实例并发隔离，发布可选 Antigravity Plugin。
- [ ] 接入 Substance Automation Toolkit (`sbscooker` / `sbsrender`) 实现无头批渲染模式。
- [ ] 沉淀社区常用材质子图 Recipe 模板库（砖石、木纹、金属磨损、织物、地形等），供 Agent 按需复用。
