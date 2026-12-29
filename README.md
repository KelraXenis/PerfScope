# PerfScope

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Android](https://img.shields.io/badge/Android-10%20~%2017-3DDC84?logo=android&logoColor=white)
![Zero Root](https://img.shields.io/badge/Root-Optional%20(Zero--Root)-22C55E)
![License](https://img.shields.io/badge/License-MIT-blue)

**PerfScope** 是一款本地免 Root / Root 通用的 **Android 实时帧率性能监测与 60fps 低延迟投屏控屏** 工具，提供独立 Windows 桌面客户端与跨平台 Web 控制台两种形态。支持手机、平板与多屏机型（含副屏隔离）即插即用，专为游戏稳帧测评、日常 App 掉帧诊断、温控烤机、无线真功耗续航分析及电脑端高效控屏打造。

---

## 核心特性

### 1. 纳秒级帧率与流畅度监测（免 Root）
- 兼容 **Android 10 ~ 17**（支持 Android 17 `RequestedLayerState{...#id}` 图层格式与 Android 14 BLAST BufferQueue 优选），自动屏蔽副屏与虚拟屏干扰。
- 实时计算 **FPS、Frametime、1% Low / 0.1% Low、稳帧方差、Jank / BigJank**（支持 PerfDog 标准与高刷 `2×VSync` 严格模式）。
- 基于 `dumpsys gfxinfo framestats` 实时拆解 **24 列渲染管线耗时**（Input / Anim / UI / Sync / Draw / GPU），快速定位卡顿根因。

### 2. 无线真功耗、能效比与硬件遥测
- 免 Root 通过 `batteryproperties` 直读 1 µA 电流与电压；支持 **USB 一键切换 Wi-Fi 无线 ADB**（自动扫描 `wlan*` 接口），拔线测量真实整机放电功耗、**FPS/W 能效比**与等效续航。
- 自动识别 CPU 核簇频率拓扑、GPU 型号与负载、多路温区（附 `thermalservice` HAL 兜底）及应用内存（PSS / RSS / Graphics），自动标记温控降频拐点。

### 3. 60fps 低延迟投屏与熟手控屏
- 内置 20 KB 设备端免 Root Java Agent（`MediaCodec` 60fps 硬编 + WebCodecs 硬件解码 + 毫秒级跟手触控 + UTF-8 中文输入）。
- 按设备原生分辨率动态生成清晰度挡位；支持**停靠侧边栏、独立浮窗（横竖屏自动旋转）、等比放缩与熟手沉浸模式**。
- 支持 **QQ 常驻回车发送** 与 **微信回车发送开关**，以及设备拔线/断开后自动清空仪表盘并关闭投屏窗口。

### 4. 历史复盘、A/B 横评与启动压测
- SQLite 本地留档、多图联动十字准星、拖拽框选局部区间统计、一键打标+现场截图。
- 两场测试曲线叠合 A/B 横评、冷/热启动 N 轮自动化压测、一键导出 **UTF-8 BOM CSV** 与**离线单文件 HTML 报告**。

---

## 系统架构与操作结构树

### 总体数据流

```mermaid
flowchart LR
    UI["Web 控制台 / Windows 桌面端 (WebView2)"] <-->|"HTTP API (8765) + WS (8766)"| Core["Python 后端 (server/main.py)"]
    Core --> ADB["ADB 管理器 (adb_manager.py)"]
    Core --> Tel["遥测引擎 (telemetry_engine.py)"]
    Core --> Mir["投屏服务 (screen_mirror.py)"]
    Core --> DB["SQLite 留档与导出 (storage.py)"]
    ADB <-->|"USB / Wi-Fi ADB"| Dev["Android 设备 (Display #0 主屏)"]
    Mir <-->|"TCP 转发 H.264 + 触控指令"| Agent["设备端 20KB Java Agent (perfscope-agent.dex)"]
    Agent <--> Dev
```

### 业务操作结构树

```text
PerfScope 控制台
├── 1. 设备连接与生命周期（adb_manager.py / main.py）
│   ├── 启动扫描 ──▶ 检测已连接的 USB / 无线 ADB 设备 ──▶ 自动选中首个在线设备
│   ├── 机型画像探测 ──▶ 读取主屏分辨率 / 刷新率 / CPU 核簇 / GPU / 温区 / 电池容量
│   │   └── 多屏机型隔离 ──▶ 锁定 Display #0，过滤副屏与虚拟屏
│   ├── USB 转无线 ADB ──▶ 自动读取 wlan* IP ──▶ 开启 tcpip:5555 ──▶ 连接无线设备（拔线测真功耗）
│   └── 断连看门狗（1.5s 轮询 + 投屏 Socket EOF 即时感知）
│       ├── 安全归档进行中的录制会话（防数据丢失）
│       ├── 停止投屏流并广播 device_disconnected / mirror_disconnected
│       └── 前端自动清空实时仪表盘并关闭停靠 / 浮窗 / 沉浸投屏窗口
│
├── 2. 实时性能监测与录制（telemetry_engine.py / app.js / charts.js）
│   ├── 选择测试场景（游戏稳帧 / 日常管线诊断 / 温控降频 / 无线真功耗 / 自由监测）
│   ├── 1Hz 遥测采集闭环
│   │   ├── 帧率管线：SurfaceFlinger 纳秒时间戳 ──▶ FPS / 1% Low / Jank / BigJank
│   │   ├── 渲染拆解：gfxinfo 24 列 framestats ──▶ Input / Anim / UI / Sync / Draw / GPU
│   │   ├── 功耗能效：batteryproperties 1µA 电流 × 电压 ──▶ 整机功耗(W) / FPS/W / 累计 mAh & Wh
│   │   └── 硬件状态：CPU 各核簇频率 + GPU 负载 + 5 路温区 + 应用内存（PSS / RSS / Graphics）
│   ├── 实时交互操作
│   │   ├── 开始 / 停止录制 ──▶ 自动写入 data/perfscope.db
│   │   └── 一键打标 + 现场截图 ──▶ 绑定时间轴事件节点
│   └── 曲线渲染：多图同步高 DPI Canvas（支持缩放切换实时重绘）
│
├── 3. 60fps 低延迟投屏与熟手控屏（screen_mirror.py / mirror.js / agent/Main.java）
│   ├── 启动投屏
│   │   ├── 按设备原生分辨率动态生成清晰度挡位（原生 / 高清 / 均衡 / 流畅）
│   │   ├── 推送并启动设备端 20KB Java Agent（MediaCodec 60fps 硬编 + 触控注入）
│   │   └── 前端 WebCodecs 硬件解码渲染（不支持时自动降级兼容模式）
│   ├── 视图模式切换
│   │   ├── 停靠侧边栏：边看实时帧率曲线边操作手机
│   │   ├── 独立浮窗：自由拖动，手机横竖屏切换时自动旋转窗口
│   │   ├── 等比放缩模式：拖拽边角自由缩放窗口大小
│   │   └── 熟手沉浸模式：画面铺满浮窗，仅保留极窄顶条（拖移 / 停靠 / 断开关闭 / 退出沉浸）
│   └── 全模式统一输入与右手鼠标手势状态机
│       ├── 触控交互：左键点击与跟手拖拽 / 滚轮上下翻页
│       ├── 系统导航：右键单击=返回 / 右键双击=回桌面 / 右键长按(0.5s)=多任务
│       ├── 组合快捷键（右键修饰态，零触控穿透）：按住右键 + 左键单击=截屏 / + 左键双击=锁屏
│       │   └── 截屏落盘策略（可配置）：保存到设备 / 保存到电脑 / 双端同时保存
│       └── 文字输入（底栏输入框 / 沉浸模式鼠标中键二级浮窗）
│           ├── Enter 发送 / Shift+Enter 换行（UTF-8 中文直输）
│           └── 聊天回车适配：QQ 常驻发送键始终生效；微信受「微信回车发送」开关控制
│
├── 4. 历史复盘、A/B 横评与报告导出（storage.py / app.js）
│   ├── 历史复盘：按会话回看全量指标 ──▶ 多图联动十字准星 ──▶ 拖拽框选局部区间重算均值/Low 帧
│   ├── A/B 横评：任选两场历史测试 ──▶ 曲线叠合对比 + 核心指标差值表
│   └── 一键导出：UTF-8 BOM CSV（Excel 直接打开不乱码） / 离线单文件 SVG HTML 报告
│
└── 5. 启动耗时压测（launch_benchmark.py）
    └── 选择目标应用与轮次（冷启动 / 热启动） ──▶ 自动循环执行 am start -W ──▶ 输出每轮明细与均值/极值统计
```

---

## 快速开始

### 方式一：Windows 独立桌面客户端（推荐，免装 Python / SDK）
1. 前往 [GitHub Releases](../../releases) 下载 `PerfScope-Desktop-v1.2.0.zip` 并解压。
2. 手机开启「USB 调试」并通过数据线连接电脑（或配置无线 ADB）。
3. 双击 `PerfScope.exe` 启动（内置 Per-Monitor V2 HiDPI 适配与便携 `adb.exe`，无需任何额外环境）。

### 方式二：便携网页控制台
1. 下载 `PerfScope-Web-v1.2.0.zip` 并解压（已内置便携 `platform-tools/adb.exe`）。
2. 确保本机已安装 Python 3.10+，双击 `start_perfscope.bat`（首次运行自动安装 `websockets`）。
3. 浏览器自动打开 `http://127.0.0.1:8765`。

### 方式三：从源码运行（Windows / macOS / Linux）

```bash
git clone https://github.com/KelraXenis/PerfScope.git
cd PerfScope
pip install -r requirements.txt
python -m server.main --port 8765 --ws-port 8766
```

> 如本机 `adb` 不在 `PATH` 中，可通过环境变量指定路径：`PERFSCOPE_ADB=/path/to/adb` 或设置 `ANDROID_HOME`。

---

## 投屏控屏手势与快捷键（全模式生效）

| 操作 | 功能 |
|---|---|
| 左键点击 / 拖拽 | 实时跟手点击与滑动 |
| 鼠标滚轮 | 上下滑动翻页 |
| 右键单击 | 返回（Back） |
| 右键双击 | 回桌面（Home） |
| 右键长按（约 0.5s，不按左键） | 多任务管理器（Recents） |
| **按住右键 + 左键单击** | **一键截屏**（支持后台配置保存到设备 / 电脑 / 双端） |
| **按住右键 + 左键双击** | **一键锁屏 / 电源键** |
| 鼠标中键（沉浸模式） | 呼出 / 收起二级文字输入浮窗 |
| `Enter` / `Shift + Enter` | 发送文字到手机（含 QQ/微信回车发送适配） / 换行 |

---

## 从源码自行打包

### 打包便携网页版 & Windows 桌面客户端
需要 Python 3.10+ 与可用的 `adb.exe`（位于 `PATH`、`ANDROID_HOME` 或 `PERFSCOPE_ADB`）：

```bash
# 同时构建 Web 便携 zip 和 Windows 桌面端 zip（使用独立 .build_venv，不污染全局环境）
python build_packages.py

# 或单独构建其中之一
python build_packages.py --web-only
python build_packages.py --desktop-only
```

产物输出在 `dist/` 目录：
- `dist/PerfScope-Web-v1.2.0.zip`
- `dist/PerfScope-Desktop-v1.2.0.zip`

### 重新编译设备端 Agent (`agent/perfscope-agent.dex`)
仓库已附带预编译好的 20 KB `agent/perfscope-agent.dex`，日常使用无需重编。如需修改 `agent/src/com/perfscope/agent/Main.java`，在配置好 JDK 17+ (`JAVA_HOME`) 与 Android SDK (`ANDROID_HOME`) 后执行：

```bash
python agent/build_agent.py
```

### 运行单元测试

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

---

## 目录结构

```text
PerfScope/
├── agent/                  # 设备端免 Root 60fps 投屏与触控 Java Agent 源码及预编译 DEX
├── assets/                 # 桌面客户端应用图标与 Windows Per-Monitor V2 HiDPI Manifest
├── server/                 # Python 后端（ADB 管理、遥测引擎、投屏流转发、SQLite 留档、启动压测）
├── web/                    # 零 CDN 离线 Web 控制台前端（Canvas 曲线、WebCodecs 投屏与手势）
├── tests/                  # 单元测试（多屏解析、帧率/Jank、H.264 解析、断连清理、存储导出）
├── desktop_app.py          # Windows Edge WebView2 独立桌面客户端入口
├── build_packages.py       # Web 便携包与桌面客户端一键打包脚本
├── start_perfscope.bat     # Windows 一键启动脚本
└── .github/workflows/      # GitHub Actions CI 自动单测 & Tag 自动发布 Release 流水线
```

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
