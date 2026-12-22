# Voice Cockpit — OpenCode 工作区联动规范（脱敏模板）

当前工作区右侧（40%）运行着轻量 Web 预览工作区：`http://127.0.0.1:8787`。

## 重要：使用 query 参数调用，避开 PowerShell 5.1 JSON 引号问题

## 1. 瞬间浏览任意本机目录（不要手写临时 HTML 网页）
```powershell
curl.exe -s -X POST "http://127.0.0.1:8787/api/push-url?url=http://127.0.0.1:8787/browse?dir=C:/"
```

## 2. 直接原地预览任意绝对路径图片 / HTML / 音视频（严禁拷到 tmp 再删除）
```powershell
curl.exe -s -X POST "http://127.0.0.1:8787/api/push-url?url=http://127.0.0.1:8787/view-abs?path=<ABS_PATH_TO_FILE>"
```

## 3. 推送工作区内文件到右侧预览区
```powershell
curl.exe -s -X POST "http://127.0.0.1:8787/api/push-file?path=README.md"
```

## 4. 推送任意本地网页到右侧 iframe 预览区
```powershell
curl.exe -s -X POST "http://127.0.0.1:8787/api/push-url?url=http://127.0.0.1:18080"
```

## 集群安全约束
- `5070`（SSH 别名 `5070`，5GbE `10.77.0.1/30`）：若 `/` 为外接 USB 系统盘，严禁存放模型、引擎与缓存；统一放内置 NVMe（如 `/mnt/nvme4/` 或 `/mnt/nvme3/`）。
- `3060`（SSH 别名 `3060`，5GbE `10.77.0.2/30`）：切换媒体栈与推理时复用 `gpu-guard.py`。
- 只读查询可直接执行；写/删/停服务必须先向用户确认。
