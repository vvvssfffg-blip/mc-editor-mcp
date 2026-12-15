# MC Editor MCP (`mc-editor-mcp` + `MC_MCP_Bridge`)

面向本地**网易《我的世界》中国版编辑器（MCStudio / `MC_Editor.exe`）**的高性能 Rust MCP 服务端与编辑器原生插件桥接框架。

架构设计参考自 `UE_MCP_Bridge`（Unreal Engine MCP Bridge），原生适配网易 `MC_Editor.exe`（Sunshine + Python 3.6 + PyQt5 + 嵌入式基岩版引擎 RPC）与 ModSDK 开发提审规范，让 AI 客户端（Antigravity / Cursor / Claude / WorkBuddy 等）能够实时操作编辑器、截屏看图、热重载、查日志、跨包体检与一键打包提审。

---

## 支持与打赏

如果这个开源项目帮你在网易 MC 模组开发中省下了大量时间，欢迎点个 **Star** ⭐，也欢迎随心请作者喝杯咖啡，支持项目持续维护与更新！

<details>
<summary><b>☕ 点击展开打赏收款码（微信 / 支付宝）</b></summary>
<br />
<div align="center">
  <table>
    <tr>
      <td align="center">
        <img src="assets/donate_wechat.png" width="180" alt="微信赞赏码" /><br />
        <b>微信支付</b>
      </td>
      <td align="center">
        <img src="assets/donate_alipay.png" width="180" alt="支付宝收款码" /><br />
        <b>支付宝</b>
      </td>
    </tr>
  </table>
</div>
</details>

---

## 一、架构设计

```text
AI 客户端 (Antigravity / Cursor / Claude / WorkBuddy)
        │  MCP (JSON-RPC 2.0 over stdio)
        ▼
mc-editor-mcp (Rust 原生单文件 MCP 服务端: mc-editor-mcp.exe)
  ├── 离线/混合工作区层（编辑器未开也能用，静态 CRT 零运行库依赖，冷启动 ~12ms）
  │     ├── MCStudio 作品自动发现（跨 C:~Z: 自动探测 MCStudioDownload\work\...\Cpp\{AddOn,Map}）
  │     ├── 安全包文件读写与局部补丁（防路径穿越 + 原生 Win32 Junction / 8.3 短路径保护）
  │     ├── ModSDK 规范审查（rustpython-parser AST + 内嵌官方 456 项模块白名单 / 粒子纯 ASCII / .lang / Manifest / Molang / 跨维度 / 联机）
  │     ├── 版本号严格递增（同步 manifest 与工作区/运行态 world_*_packs.json，防错误码 42）
  │     ├── 一键打提审规范 zip（_上传用_vX.Y.Z.zip + 完整回读 CRC 校验）
  │     ├── 服务端持久化检查点与 Diff（重启编辑器不丢失，支持 dry_run 恢复）
  │     ├── 纯 Rust 小端 Bedrock level.dat NBT 解析 + 跨包引用链体检 + 高速全文检索
  │     └── 多源日志检索与 Traceback 解析（原生 Win32 进程枚举 + UTF-8/GB18030 流式读取）
  │
  └── 实时编辑器桥接客户端 (原生 TCP HTTP/1.1 POST /rpc + RFC 6455 WebSocket v13 GET /ws)
        │  127.0.0.1:<port> + Authorization: Bearer <token>（自动发现 ~/.mc-editor-mcp/bridge/instances.json）
        ▼
MC_MCP_Bridge（官方 ExtPlugin 扩展插件，因 MC_Editor.exe 内嵌 CPython 3.6 保留 Python 3.6 + PyQt5）
安装目录: <MCX64Editor>\ExtPlugins\MC_MCP_Bridge\
自动加载: %LOCALAPPDATA%\Netease\MCEditor\app.json -> "ExtPlugins": ["MC_MCP_Bridge"]
  ├── 安全层：仅绑定 127.0.0.1、拒绝任何带 Origin 的浏览器请求、每端口独立 256-bit 会话令牌
  ├── 主线程调度：Qt QueuedConnection + QTimer 兜底 + 防重入保护，所有编辑器操作安全派发至 GUI 主线程
  ├── HandlerRegistry + 批处理：batch_execute 支持 SUndoStack 单次撤销宏分组、防递归与数量上限
  └── 全子编辑器直控：MC 场景/镜头/实体/指令、Genesis 地形建筑、Uluru 界面、Preset 预设、
      Spark 特效/模型/材质、DX11 视口/主窗口截屏、通用 SunshineSDK RPC 代理、只读反射、受控 Python
```

### Rust 原生版 vs Python 原版实测性能（Windows x64）

| 场景 | Python 3.12 | Rust 原生单文件 | 提升 |
|---|---:|---:|---:|
| 冷启动 + MCP 握手 + `tools/list`（41 工具） | `1199 ms` | **`12.2 ms`** | **~98x** |
| `editor_status`（进程枚举 + 插件/桥接状态） | `714 ms` | **`8.0 ms`** | **~89x** |
| `studio_search_project(scope="vanilla")` | `631 ms` | **`161.9 ms`** | **~3.9x** |

---

## 二、快速安装与接入

### 方式 A：直接下载预编译独立版（推荐，无需装 Rust / Python）

1. 前往本仓库 **[Releases](https://github.com/vvvssfffg-blip/mc-editor-mcp/releases)** 页面下载 `mc-editor-mcp-rust-win64-v*.zip` 并解压到固定目录（例如 `D:\Tools\mc-editor-mcp-rust-win64\`）。
2. 双击 **`一键安装编辑器插件.bat`**（或手动执行 `powershell -ExecutionPolicy Bypass -File .\install_plugin.ps1`），重启 `MC_Editor.exe` 后状态栏出现 `MCP Bridge :19877` 即生效。
3. 双击 **`一键生成MCP配置.bat`**，将生成的 JSON 节点粘贴到你的 AI 客户端 MCP 配置文件中并刷新即可。

### 方式 B：从源码编译（开发者）

#### 1. 安装编辑器插件（纯 PowerShell，免 Python 依赖，自动探测 `MCX64Editor`）

```powershell
# 自动扫描 C:~Z:\MCStudioDownload\MCX64Editor 并安装（也可通过 -EditorDir 手动指定）
powershell -ExecutionPolicy Bypass -File .\install_plugin.ps1

# 如需卸载
powershell -ExecutionPolicy Bypass -File .\install_plugin.ps1 -Uninstall
```

> 插件采用网易官方支持的 `ExtPlugins\MC_MCP_Bridge\` + `PluginProperty.py` + `app.json`（`MCController.loadLastPlugins()`）机制加载，**不修改任何官方文件或二进制程序**。

#### 2. 编译 Rust 原生 MCP 服务端并配置 AI 客户端

```powershell
# 编译静态 CRT Release 原生单二进制（产物: rust\target\release\mc-editor-mcp.exe）
Set-Location .\rust
cargo build --release
```

在 AI 客户端（Antigravity / Cursor / Claude / WorkBuddy 等）的 `mcp_config.json` 中添加（仓库亦保留 Python 实现 `start_mcp.py` 作为对照/回退）：

```json
{
  "mcpServers": {
    "mc-editor-mcp": {
      "command": "D:\\Tools\\mc-editor-mcp\\rust\\target\\release\\mc-editor-mcp.exe",
      "args": []
    }
  }
}
```

> 若你的作品目录或编辑器位于非标准路径，可在同级添加 `"env"` 字段显式覆盖：`MCSTUDIO_WORK_ROOT`、`MCSTUDIO_EDITOR_DIR`、`MCSTUDIO_GAME_CONFIG_ROOT`。

建议与 `modsdk-mcp-server` 配合使用：
- **`modsdk-mcp-server`**：查 ModSDK API/事件文档、生成标准组件 JSON、做官方自动化代码审查；
- **`mc-editor-mcp`**：实时操控本地 `MC_Editor.exe`、管理本地作品、截屏看图、建 UI、做检查点/Diff、跨包体检与打包提审。

---

## 三、核心工具一览（41 个 MCP 工具 + 3 个 MCP Resources）

### A. 实时编辑器控制（需打开 `MC_Editor.exe`）
| 工具 | 功能 |
|---|---|
| `editor_status` | 查看 MCStudio / MC_Editor / ModPC 进程、插件安装状态、活跃桥接实例与当前项目 |
| `editor_capabilities` | 查询桥接能力与所有已注册动作及参数 Schema |
| `editor_switch_sub_editor` | 切换子编辑器（地图 Genesis / 关卡 MC / 界面 Uluru / 预设 Preset / 特效 Spark / 逻辑 Galaxy / 预览 RNGL） |
| `editor_list_windows` | 列出当前打开的 Qt 窗口、标签页及已加载 Sunshine 插件（默认 `visible_only=True` 过滤隐藏菜单） |
| `editor_save_project` | 保存当前编辑器工程/地图（可选同步保存 Uluru 界面工程） |
| `editor_reload_resources` | 热重载编辑器内嵌游戏资源（`addon` / `map` / `parts` / `models`） |
| `editor_undo_redo` | 查看或执行撤销/重做（`qt` / `preset` / `genesis` / `auto`） |
| `editor_capture_screenshot` | 截取 3D 视口或主窗口 PNG 截图（主窗口支持防遮挡 Qt grab，支持 `focus_first`、DX11 抓屏与返回路径/Base64） |
| `editor_focus_window` | 强力前置并激活网易编辑器主窗口（最小化时自动还原） |
| `editor_start_playtest` | 一键启动编辑器实机试玩 / Debug C++ Game 会话（`debug_cpp` / `start_game` / `offline` / `game_mode`） |
| `editor_audit_models` | 离线/联机审计工程内全部 `.geo.json`、`.entity.json` 与 `attachables/*.json`（同向共面 Z-fighting、骨架去重指纹、Box-UV/Per-Face UV/`poly_mesh`、穿地与贴图尺寸校验） |
| `editor_hot_reload_entities` | 热重载修改后的实体几何、贴图与 Addon 定义（可选重载地图） |
| `editor_camera` | 移动镜头到坐标或实体、切换维度、调整 FOV/飞行速度/视角 |
| `editor_run_command` | 在编辑器内嵌游戏世界中执行任意 Minecraft 指令（斜杠指令自动路由 `RunCommand`，支持 `EngineRunCmd`） |
| `editor_world_and_entities` | 查询世界与方块信息、生成/批量网格召唤（`batch_summon`）/删除/选中实体、控制 AI、切换编辑模式、修改游戏规则 |
| `editor_genesis_terrain` | 操控地图编辑器（选区、填充、替换、复制/粘贴、偏移、堆叠、统计方块、工具设置、撤销/重做） |
| `editor_ui_control` | 操控界面编辑器 Uluru（读取实时控件树、新建/切换/删除画布、选中控件、刷新 JSON/层级、预览分辨率） |
| `editor_preset_control` | 操控预设编辑器（列出预设、加载、复制、删除、修改属性、保存实例、撤销/重做） |
| `editor_spark_vfx` | 操控特效/模型编辑器 Spark（刷新模型/贴图/骨骼/特效、调试镜头、预览武器） |
| `editor_call_rpc` | 通用 SunshineSDK RPC 调用（支持 HTTP 与 WebSocket，直调任意子编辑器 RPC 接口） |
| `editor_inspect_api` | 只读反射检查运行中编辑器的 Plugin / Controller / RPC 对象方法与签名（支持 `plugin` 别名与 `filter` 关键字过滤） |
| `editor_batch_execute` | 原子批处理多个编辑器动作，自动套用单次 `SUndoStack` 撤销宏 |
| `editor_execute_python` | 在编辑器主线程执行 Python 3.6（**默认关闭**，需设置 `MC_EDITOR_MCP_ALLOW_PYTHON=1`） |

### B. 工作区、校验、检查点、打包与日志（离线/实时均可用）
| 工具 | 功能 |
|---|---|
| `studio_list_projects` | 自动扫描本地 MCStudio AddOn / Map 作品列表 |
| `studio_get_project` | 查看作品目录结构、Manifest 版本、资产统计与世界包绑定 |
| `studio_launch_editor` | 启动本地 `MC_Editor.exe` 打开指定作品（防多开检测，支持 `replace_existing=true` 保存并切换作品） |
| `studio_list_pack_files` | 列出行为包/资源包文件（自动过滤缓存垃圾） |
| `studio_read_pack_file` / `studio_write_pack_file` | 安全读写包内文件（路径穿越拦截、Junction 保护、写入前自动校验 Py2.7/JSON/粒子纯 ASCII/`.lang`） |
| `studio_create_ui_screen` | 按 ModSDK 规范创建 `ui/<name>.json` 并自动注册到 `_ui_defs.json` |
| `studio_validate_project` | 全量网易提审与 ModSDK 规范体检（Py2.7、456 项白名单、跨端导入、纯 ASCII 粒子、`.lang`、版本同步、错误码 24 目录结构预检、Molang、跨维度与联机提示） |
| `studio_bump_version` | 严格递增双子包 `manifest.json`（含 `header`、`modules` 与内部 `dependencies`）并同步工作区与运行态 `world_*_packs.json` |
| `studio_package_upload_zip` | 生成标准 `_上传用_vX.Y.Z.zip`（含显式目录条目防错误码 24、结构预检告警与完整回读校验） |
| `studio_checkpoint` | 服务端持久化检查点：`create` / `list` / `diff`（含 unified diff）/ `restore`（默认 `dry_run=True`） |
| `studio_read_logs` | 读取最新日志：`sunshine`、`sunshine_game`、`editor_engine`、`mcstudio`、`modpc_error`、`edit_log` |
| `studio_patch_pack_file` | 局部精准补丁编辑（保留 CRLF、非重叠并行替换、`dry_run` Diff 预检 + 写前 ModSDK 校验） |
| `studio_analyze_project` | 跨包资产引用链体检：实体/挂件↔几何/贴图/动画/渲染控制器、图集、UI 循环继承、`modMain.py` 注册类 |
| `studio_search_project` | 工程包内、官方 `MCX64Editor/Res` 及原版 `vanilla` 资源/行为包（`scope="vanilla"`）的文件名与全文检索 |
| `studio_inspect_level_dat` | 原生基岩版小端 `level.dat` NBT 解析（世界名、出生点、种子、模式、实验项、规则） |
| `studio_playtest_config` | 查看 ModPC `.cppconfig` 测试会话，或安全读写 `work.mcscfg` 测试规则与协同组件 |
| `studio_parse_errors` | 自动抽取日志中的结构化 Python Traceback（文件/行号/异常）与去重后的 JSON/Molang/引擎报错 |

### C. 只读 MCP Resources
- `mc-editor://status`：进程、插件安装与桥接状态
- `mc-editor://projects`：本地 MCStudio 作品列表
- `mc-editor://logs/{source}`：指定日志源的结构化报错摘要

---

## 四、安全默认值

- **仅监听本机回环**：`127.0.0.1`（默认端口 `19877`，多开自动顺延 `19878..19910`）。
- **防跨站请求**：拒绝任何带 `Origin` 头的请求（HTTP 403）。
- **每端口独立会话令牌**：随机 256-bit 令牌写入 `%USERPROFILE%\.mc-editor-mcp\bridge\<port>.token`，采用常量时间比对校验 `Authorization: Bearer <token>`。
- **默认禁止任意 Python 执行**：`editor_execute_python` 需在启动 `MC_Editor.exe` 前显式设置 `MC_EDITOR_MCP_ALLOW_PYTHON=1` 方可启用。
- **Junction 与路径保护**：拒绝越界写文件，并在路径规范化前利用原生 Win32 API 拦截对 `MinecraftPE_Netease\minecraftWorlds\*` 目录联接的破坏性写入。

---

## 五、运行测试与打包发布

```powershell
# 1. Rust 单元测试
Set-Location .\rust
cargo test

# 2. Python 桥接 + Rust 二进制端到端联调测试（含 41 工具参数一致性 + HTTP/WS 协议）
Set-Location ..
.\.venv\Scripts\python.exe -m pytest -v

# 3. 一键打包 Windows x64 独立分发压缩包（产物在 dist\ 目录）
.\.venv\Scripts\python.exe .\package_rust_release.py
```

---

## 六、开源协议与免责声明

- 本项目基于 **[MIT License](LICENSE)** 开源。
- **免责声明**：本项目为独立社区开发者构建的辅助工具，与网易（NetEase）、Mojang Studios 或 Microsoft 无任何官方关联。插件仅通过官方公开支持的 `ExtPlugins` 扩展机制加载，不包含亦不修改任何官方程序文件或受版权保护资产。
