#!/usr/bin/env python3
"""Package the standalone Rust mc-editor-mcp binary + MC_MCP_Bridge plugin for Windows x64."""
from __future__ import annotations

import datetime
import hashlib
import pathlib
import zipfile

REPO = pathlib.Path(__file__).resolve().parent
DIST_DIR = REPO / "dist"
VERSION = "0.2.1"
ROOT_NAME = "mc-editor-mcp-rust-win64"
ZIP_PATH = DIST_DIR / f"{ROOT_NAME}-v{VERSION}.zip"

BAT_INSTALL = (
    "@echo off\r\n"
    "chcp 65001 >nul\r\n"
    "echo ============================================\r\n"
    "echo  MC_MCP_Bridge Editor Plugin Installer\r\n"
    "echo ============================================\r\n"
    'powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_plugin.ps1" %*\r\n'
    "echo.\r\n"
    "pause\r\n"
)

PS_GEN_CFG = r"""$ErrorActionPreference = 'Stop'
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$ExePath = Join-Path $Here 'mc-editor-mcp.exe'
$WorkRoot = ''
$EditorDir = ''
foreach ($letter in [char[]]([int][char]'C'..[int][char]'Z')) {
    if (-not $WorkRoot -and (Test-Path "${letter}:\MCStudioDownload\work")) {
        $WorkRoot = "${letter}:\MCStudioDownload\work"
    }
    if (-not $EditorDir -and (Test-Path "${letter}:\MCStudioDownload\MCX64Editor\MC_Editor.exe")) {
        $EditorDir = "${letter}:\MCStudioDownload\MCX64Editor"
    }
}
$envObj = [ordered]@{}
if ($WorkRoot) { $envObj['MCSTUDIO_WORK_ROOT'] = $WorkRoot }
if ($EditorDir) { $envObj['MCSTUDIO_EDITOR_DIR'] = $EditorDir }

$entry = [ordered]@{
    command = $ExePath
    args = @()
}
if ($envObj.Count -gt 0) {
    $entry['env'] = $envObj
}
$cfg = [ordered]@{
    mcpServers = [ordered]@{
        'mc-editor-mcp' = $entry
    }
}
$json = ($cfg | ConvertTo-Json -Depth 10) + "`n"
$outFile = Join-Path $Here 'mcp_config.generated.json'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($outFile, $json, $utf8NoBom)
Write-Host '================ Copy into your MCP config (Antigravity / Cursor / Claude) ================' -ForegroundColor Cyan
Write-Host $json
Write-Host "[OK] Saved to: $outFile" -ForegroundColor Green
"""

BAT_GEN_CFG = (
    "@echo off\r\n"
    "chcp 65001 >nul\r\n"
    'powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0generate_mcp_config.ps1"\r\n'
    "echo.\r\n"
    "pause\r\n"
)

GUIDE_MD = """# MC Editor MCP (Rust 原生独立版 v0.2.1) — 跨电脑部署指南

本压缩包为 **Windows x64 独立免环境版**：
- **`mc-editor-mcp.exe`** 为静态链接 CRT 的原生 Rust 单文件，**不需要**在目标电脑安装 Rust、Python 或 VC++ 运行库；
- 已内嵌网易官方 **456 项 ModSDK 模块白名单**，并支持跨盘符（`C:`~`Z:`）自动探测 `MCStudioDownload\\work` 与 `MCStudioDownload\\MCX64Editor`；
- 编辑器内插件 `editor_plugin/MC_MCP_Bridge` 运行在 `MC_Editor.exe` 自带的 Python 3.6 + PyQt5 环境中，纯 PowerShell 安装脚本同样**无需安装外部 Python**。

---

## 快速三步部署（在目标电脑上操作）

### 第 1 步：解压到任意固定目录
将本压缩包完整解压到一个不会随意移动的目录（建议路径简洁），例如：
`D:\\Tools\\mc-editor-mcp-rust-win64\\`

### 第 2 步：安装编辑器插件（二选一）
- **方式 A（推荐）**：直接双击目录内的 **`一键安装编辑器插件.bat`**；
- **方式 B（命令行，可手动指定编辑器路径）**：
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\\install_plugin.ps1
  # 如果你的 MCX64Editor 不在默认 X:\\MCStudioDownload\\MCX64Editor 下：
  powershell -ExecutionPolicy Bypass -File .\\install_plugin.ps1 -EditorDir "你的路径\\MCX64Editor"
  ```
- 安装完成后，重启 `MC_Editor.exe`（通过 MCStudio 打开任意作品），状态栏出现 `MCP Bridge :19877` 即表示插件已生效。
- 如需卸载插件：
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\\install_plugin.ps1 -Uninstall
  ```

### 第 3 步：配置 AI 客户端的 MCP（Antigravity / Cursor / Claude / WorkBuddy）
直接双击 **`一键生成MCP配置.bat`**，会自动识别当前解压路径和本机 `MCStudioDownload` 盘符，并生成 `mcp_config.generated.json`。

将其中的 `mc-editor-mcp` 节点粘贴到 AI 客户端的 `mcp_config.json` 中，例如：
```json
{
  "mcpServers": {
    "mc-editor-mcp": {
      "command": "D:\\\\Tools\\\\mc-editor-mcp-rust-win64\\\\mc-editor-mcp.exe",
      "args": []
    }
  }
}
```
> 若你的作品或编辑器位于非标准目录，可在同级增加 `"env"` 字段手动覆盖：
> `"MCSTUDIO_WORK_ROOT"`、`"MCSTUDIO_EDITOR_DIR"`、`"MCSTUDIO_GAME_CONFIG_ROOT"`。

保存后在 AI 客户端的 MCP 面板中点击刷新（Refresh）即可使用全部 **41 个工具** 与 **3 个只读资源**。

---

## 目录清单

- `mc-editor-mcp.exe`：Rust 原生单文件 MCP 服务端（静态 CRT，内嵌官方 456 项白名单）
- `editor_plugin/MC_MCP_Bridge/`：网易编辑器 `ExtPlugins` 桥接插件源码（9 个 `.py`，含独立模型审计模块 `model_auditor.py`）
- `install_plugin.ps1` / `一键安装编辑器插件.bat`：纯 PowerShell 零依赖安装与卸载脚本
- `generate_mcp_config.ps1` / `一键生成MCP配置.bat`：自动探测本机路径并生成 MCP JSON 配置
- `rust/`：完整 Rust 源码（不含 `target/`，如需自行二次开发可在 `rust/` 下执行 `cargo build --release`）

## 安全说明

- 桥接服务仅监听本机回环 `127.0.0.1`（默认端口 `19877`，多开自动顺延），拒绝所有带 `Origin` 头的网页跨站请求，使用每端口独立 256-bit 会话令牌鉴权；
- `editor_execute_python` 默认关闭，仅在启动 `MC_Editor.exe` 前显式设置环境变量 `MC_EDITOR_MCP_ALLOW_PYTHON=1` 时开启；
- 内置 Windows 目录联接（Junction）与 8.3 短路径前置拦截，防止误删 `MinecraftPE_Netease\\minecraftWorlds` 测试软链映射的源码。
"""


def main() -> None:
    exe_path = REPO / "rust" / "target" / "release" / "mc-editor-mcp.exe"
    if not exe_path.is_file():
        raise FileNotFoundError(f"Release binary missing: {exe_path}")

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    now_tuple = datetime.datetime.now().timetuple()[:6]

    def add_file(zf: zipfile.ZipFile, src: pathlib.Path, rel_posix: str) -> None:
        zf.write(src, arcname=f"{ROOT_NAME}/{rel_posix}")

    def add_text(zf: zipfile.ZipFile, rel_posix: str, text: str) -> None:
        zi = zipfile.ZipInfo(f"{ROOT_NAME}/{rel_posix}", date_time=now_tuple)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(zi, text.encode("utf-8"))

    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        # 1. Standalone Release binary
        add_file(zf, exe_path, "mc-editor-mcp.exe")
        # 2. Editor plugin (.py only, zero cache junk)
        for py in sorted((REPO / "editor_plugin" / "MC_MCP_Bridge").glob("*.py")):
            add_file(zf, py, f"editor_plugin/MC_MCP_Bridge/{py.name}")
        # 3. Install & config helpers + guide + license
        add_file(zf, REPO / "install_plugin.ps1", "install_plugin.ps1")
        if (REPO / "LICENSE").is_file():
            add_file(zf, REPO / "LICENSE", "LICENSE")
        add_text(zf, "一键安装编辑器插件.bat", BAT_INSTALL)
        add_text(zf, "generate_mcp_config.ps1", PS_GEN_CFG)
        add_text(zf, "一键生成MCP配置.bat", BAT_GEN_CFG)
        add_text(zf, "使用说明.md", GUIDE_MD)
        # 4. Clean Rust source (no target/)
        for rel in [
            "rust/Cargo.toml",
            "rust/Cargo.lock",
            "rust/.cargo/config.toml",
            "rust/assets/python-module-whitelist.json",
        ]:
            p = REPO / rel
            if p.is_file():
                add_file(zf, p, rel)
        for rs in sorted((REPO / "rust" / "src").glob("*.rs")):
            add_file(zf, rs, f"rust/src/{rs.name}")

    # Integrity verification
    with zipfile.ZipFile(ZIP_PATH, "r") as zf:
        bad = zf.testzip()
        assert bad is None, f"Corrupt zip entry: {bad}"
        names = zf.namelist()
        assert all("\\" not in n for n in names), "Backslash found in zip entry!"
        assert not any(
            "__pycache__" in n or n.endswith(".pyc") or "/target/" in n for n in names
        ), "Junk file found in zip!"

    sha256 = hashlib.sha256(ZIP_PATH.read_bytes()).hexdigest()
    print(f"ZIP: {ZIP_PATH}")
    print(f"Size: {ZIP_PATH.stat().st_size / (1024 * 1024):.2f} MB ({ZIP_PATH.stat().st_size} bytes)")
    print(f"SHA256: {sha256}")
    print(f"Entries ({len(names)}):")
    for n in names:
        print(f"  - {n}")


if __name__ == "__main__":
    main()
